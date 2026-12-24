#!/usr/bin/env bash
# Run only on the read-only GitHub job, before any registry login.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
here=$(dirname "$(realpath "$0")")
work=$(mktemp -d "$RUNNER_TEMP/byq-scanner.XXXXXXXX")
cd "$work"
curl --fail --silent --show-error --location --retry 3 \
  https://codeload.github.com/anchore/syft/tar.gz/refs/tags/v1.58.0 -o source.tgz
echo '6c1029eee0ec6cc1f038b0114ede1d849a379b2127e41fd459577e643f1986b0  source.tgz' | sha256sum --check
tar xzf source.tgz
cd syft-1.58.0
target=syft/internal/fileresolver/container_image_squash.go
echo "677932a37b2f9488eb61f9c2a931d1b7fade52132901451c76f2a93951a4c538  $target" | sha256sum --check
# Upstream v1.58.0, Apache-2.0. Keep this local change isolated to the
# squashed image lookup until upstream has a literal-directory fast path.
sed -i '/^import ($/a\	"path"\n	"sort"\n	"strings"' "$target"
sed -i 's/results, err := r.img.SquashedSearchContext.SearchByGlob(pattern, filetree.FollowBasenameLinks)/results, err := r.byqGlob(pattern)/' "$target"
grep -q 'results, err := r.byqGlob(pattern)' "$target"
cat "$here/direct-children.go.inc" >> "$target"
export CGO_ENABLED=0 GOTOOLCHAIN=go1.26.8
go build -mod=readonly -trimpath -tags containers_image_openpgp,exclude_graphdriver_btrfs \
  -ldflags '-s -w -X main.version=1.58.0+byq.1' -o "$RUNNER_TEMP/syft" ./cmd/syft
go mod verify
cd "$work"
mkdir fixture
for pkg in first second; do
  dir="fixture/opt/dsh-runtime/node_modules/.pnpm/$pkg/node_modules/$pkg/esm"
  mkdir -p "$dir"
  printf '{"name":"byq-%s","version":"1.0.0"}\n' "$pkg" > "$dir/package.json"
  ln -s ".pnpm/$pkg/node_modules/$pkg" "fixture/opt/dsh-runtime/node_modules/$pkg"
done
cp /usr/share/common-licenses/Apache-2.0 fixture/opt/dsh-runtime/node_modules/first/esm/LICENSE
ln -s LICENSE fixture/opt/dsh-runtime/node_modules/first/esm/A.txt
cp /usr/share/common-licenses/GPL-3 fixture/opt/dsh-runtime/node_modules/second/COPYING
ln -s ../COPYING fixture/opt/dsh-runtime/node_modules/second/esm/LICENSE
tar -C fixture -cf - . | docker import - byq-license-parity:tested
export SYFT_CHECK_FOR_APP_UPDATE=false
"$RUNNER_TEMP/official/syft" docker:byq-license-parity:tested -o syft-json=stock.json
"$RUNNER_TEMP/syft" docker:byq-license-parity:tested -o syft-json=local.json
python3 "$here/parity.py" stock.json local.json
echo "digest=$(sha256sum "$RUNNER_TEMP/syft" | cut -d ' ' -f1)" >> "$GITHUB_OUTPUT"
