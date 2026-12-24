#!/usr/bin/env bash
# Run from the repository root. Uses only already present immutable local images.
set -euo pipefail
dir=docs/evidence/adr-0133/image
upstream=sha256:0bdf885463b847c1c6a28d2e81ccceb7a2e2d9529eb94a619ec439280442d8ec
base=sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684
docker image inspect "$upstream" "$base" >/dev/null
for tag in byq-qualification-rc4-upstream:local byq-qualification-rc2-base:local; do
  if docker image inspect "$tag" >/dev/null 2>&1; then
    echo "Temporary tag already exists: $tag" >&2
    exit 1
  fi
done
cleanup() {
  docker image rm byq-qualification-rc4-upstream:local byq-qualification-rc2-base:local >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker tag "$upstream" byq-qualification-rc4-upstream:local
docker tag "$base" byq-qualification-rc2-base:local
python3 "$dir/prepare.py"
# Stage only files needed by the candidate under the isolated worktree.
context=$(mktemp -d "$PWD/$dir/.context.XXXXXXXX")
cleanup_all() { rm -rf "$context"; cleanup; }
trap cleanup_all EXIT
root="$context/rootfs"
mkdir -p "$root/app/packages" "$root/opt/byq/"{runtime,profiles,qualification,acp_product_runner,acp_judgment_runner} \
  "$root/opt/dsh-runtime/bundles/dsh-byq"
cp "$dir/Dockerfile" "$context/Dockerfile"
cp -a services/runtime-adapter/app "$root/app/app"
cp docs/evidence/adr-0133/adapter/adapter_entry.py "$root/app/adapter_entry.py"
cp -a packages/contracts packages/operations "$root/app/packages/"
cp services/acp_product_runner/server.py services/acp_product_runner/install_prebind.py "$root/opt/byq/acp_product_runner/"
cp services/acp_judgment_runner/server.py "$root/opt/byq/acp_judgment_runner/"
# Product runner shares its contracts with the judgment runner in the image.
mkdir -p "$root/opt/byq/acp_product_runner/packages"
cp -a packages/contracts "$root/opt/byq/acp_product_runner/packages"
for file in package.json byq-acp-mcp-identity.js byq-continuation-budget.js byq-runtime-time-context.js \
  byq-pdf-read.js byq-pdf-extract.js; do
  cp "plugins/dsh-byq/runtime/$file" "$root/opt/byq/runtime/"
done
cp -a plugins/dsh-byq/skills "$root/opt/dsh-runtime/bundles/dsh-byq/"
cp "$dir"/generated/* "$root/opt/byq/profiles/"
cp "$dir/install.py" "$root/opt/byq/qualification/"
cp docs/evidence/adr-0133/probe-policy.mjs "$root/opt/byq/qualification/"
cp docs/evidence/adr-0133/pdf-network.mjs "$root/opt/byq/runtime/"
find "$root" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$root" -type f -name '*.pyc' -delete
tar -C "$context" -cf - Dockerfile rootfs | DOCKER_BUILDKIT=0 docker build --pull=false --network=none \
  -t byq-qualification-dsh-rc4:local -
docker image inspect --format '{{.Id}}' byq-qualification-dsh-rc4:local
