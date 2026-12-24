#!/usr/bin/env bash
set -euo pipefail
root=$(git rev-parse --show-toplevel)
image=sha256:4b7bdc95ad94dc4dda2ee82d32443d5c36515717f1fe043096f880ee321cbffc
docker run --rm --pull never --network none --read-only --tmpfs /tmp:rw,mode=1777 \
  --cap-drop ALL --user 10002:10002 \
  -v "$root/docs/evidence/adr-0133/judgment-guard/probe.py:/probe.py:ro" \
  -v "$root/plugins/dsh-byq/runtime/byq-judgment-tool-guard.js:/opt/byq/runtime/byq-judgment-tool-guard.js:ro" \
  --entrypoint /opt/byq-venv/bin/python "$image" -u /probe.py
