#!/usr/bin/env bash
# Run from the repository root. All processes and storage are disposable.
set -euo pipefail
docker run --pull never --rm --network none --read-only --tmpfs /state:rw,mode=1777 --tmpfs /tmp:rw,mode=1777 \
  -v "$PWD/services/runtime-adapter/app:/adapter/app:ro" \
  -v "$PWD/services/runtime-adapter/tests:/adapter/tests:ro" \
  -v "$PWD/services/gateway/app:/gateway/app:ro" \
  -v "$PWD/packages:/repo/packages:ro" \
  -v "$PWD/docs/evidence/adr-0133/restart-approval:/probe:ro" \
  -e PYTHONPATH=/gateway:/repo -e PYTHONDONTWRITEBYTECODE=1 \
  --entrypoint python sha256:6469be59d2cbfdeecc3fde63f86c15b2f4f338269ca71600a4e1b01e2201db76 /probe/probe.py run
