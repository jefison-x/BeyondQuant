#!/usr/bin/env bash
# Run the complete BYQ PDF suite against the installed rc4 Node/PDF.js runtime.
# The product runtime source is read-only and the isolated container has no network.
set -euo pipefail
docker run --rm --network none --pull never --user 10002:10002 --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:rw,mode=1777 \
  -v "$PWD/plugins/dsh-byq/runtime:/runtime:ro" \
  -e BYQ_DSH_RUNTIME_ROOT=/opt/dsh-runtime \
  --entrypoint sh "${ACP_RELEASE_IMAGE:?set immutable release ID}" -ec '
    mkdir /tmp/runtime
    cp /opt/byq/runtime/* /tmp/runtime/
    cp /runtime/*pdf*.test.* /runtime/byq-pdf-scan-fixture.pdf /tmp/runtime/
    cd /tmp/runtime
    node --test byq-pdf-read.test.js byq-pdf-extract.test.js byq-pdf-ocr.test.js pdf-network.test.mjs
  '
