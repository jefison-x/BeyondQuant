#!/usr/bin/env bash
set -euo pipefail
image=sha256:505c3a41a8084b37f8a915d5247b74be37da2728becdb1085a6bbc10d5546827
if [[ ${1:-} == --unified ]]; then
  image=sha256:601b58302205d3afd6f37022141af2a96aa36aa0e17876ac69ce6947a3aae0ed
  shift
fi
docker run --rm --network none --pull never --read-only --tmpfs /tmp:rw,mode=1777 \
  --user 10002:10002 --cap-drop ALL --security-opt no-new-privileges \
  -v "$PWD/docs/evidence/adr-0133/retry:/probe:ro" \
  -v "$PWD/services/runtime-adapter/app:/app/app:ro" -v "$PWD/packages:/app/packages:ro" \
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
  --entrypoint /opt/byq-venv/bin/python "$image" -u /probe/qualify.py "$@"
