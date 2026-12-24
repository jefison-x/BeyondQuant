#!/usr/bin/env bash
# Run from repository root. Only disposable, offline loopback containers.
set -euo pipefail
dir="$PWD/docs/evidence/adr-0133"
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
mcp=sha256:d519a5d1f3eac5dc6401473594ea9b9337890dc09847dc3488bdb6d4d7df0bf7
containers=()
cleanup() {
  for id in "${containers[@]}"; do docker rm -fv "$id" >/dev/null; done
}
trap cleanup EXIT
start() {
  id=$(docker run --pull never -d "$@")
  containers=("$id" "${containers[@]}")
}
start --network none --tmpfs /var/lib/postgresql/data:rw,size=1536m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg"
db=$id
for i in {1..40}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null; then break; fi
  sleep 1
done
common=(--network "container:$db" -e BYQ_MCP_BACKEND_PROOF_TOKEN=isolated-proof-token-2026-research-only)
app=("${common[@]}" -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test
  -e BYQ_GATEWAY_SERVICE_TOKEN="$(openssl rand -hex 32)" -v "$dir/adapter:/probe:ro" -e PYTHONPATH=/app:/probe -v "$PWD/workers:/app/workers:ro"
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only
  -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/services/backend/tests:/app/tests:ro"
  -v "$PWD/packages/contracts:/app/packages/contracts:ro")
if [[ ${1:-} == regression ]]; then
  docker run --pull never --rm "${app[@]}" "$backend" python -m pytest -q -p no:cacheprovider \
    tests/test_runtime_authority_rotation.py tests/test_acp_domain_call_proof.py tests/test_a3_pending_authority.py
  exit
fi
src=(-v "$PWD/services/mcp/src:/app/src:ro")
compile='npm run build && exec node dist/src/server.js'
start "${common[@]}" -e BYQ_MCP_TOKEN=isolated-legacy-token-2026-research-only \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 -e BYQ_MCP_ACP_DISCOVERY_TOKEN=isolated-discovery-token-2026-research-only \
  -e BYQ_MCP_ACP_SIGNING_KEY=isolated-signing-key-2026-research-only \
  "${src[@]}" -v "$PWD/services/mcp/tests:/app/tests:ro" \
  -v "$PWD/services/mcp/package.json:/app/package.json:ro" -v "$PWD/services/mcp/tsconfig.json:/app/tsconfig.json:ro" \
  --tmpfs /app/dist:rw,mode=1777 --entrypoint sh "$mcp" -ec "$compile"
server=$id
if [[ ${1:-} == adapter ]]; then
  source "$dir/adapter/start.sh"
  exit
else
  start "${app[@]}" "$backend" uvicorn app.main:app --host 127.0.0.1 --port 8000
fi
api=$id
if [[ ${1:-} == component ]]; then
  docker exec "$server" sh -ec 'for i in $(seq 1 60); do if test -f dist/src/server.js; then sleep 3; exec npm run test:component; fi; sleep 1; done; exit 1'
  exit
fi
docker exec -i "$api" python - < "$dir/business_probe.py" || {
  docker logs --tail 15 "$server"
  docker logs --tail 15 "$api"
  exit 1
}
