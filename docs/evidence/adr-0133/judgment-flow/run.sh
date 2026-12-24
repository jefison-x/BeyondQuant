#!/usr/bin/env bash
set -euo pipefail
probe="$PWD/docs/evidence/adr-0133"
new=${CANDIDATE_IMAGE:-sha256:52e4fa9985679c2cff68e04b09c84e02c39d76df021dea5347d0ef95d46dc301}
net=$(docker network create --internal "byq-judgment-$(openssl rand -hex 8)")
volumes=()
containers=()
volume() { vol=$(docker volume create); volumes+=("$vol"); }
cleanup(){
  for c in "${containers[@]}"; do docker rm -fv "$c" >/dev/null 2>&1 || true; done
  for v in "${volumes[@]}"; do docker volume rm "$v" >/dev/null; done
  docker network rm "$net" >/dev/null
}
trap cleanup EXIT
token=$(openssl rand -hex 32)
proof=$(openssl rand -hex 32)
signing=$(openssl rand -hex 32)
service=$(openssl rand -hex 32)
secret=$(openssl rand -base64 32 | tr '+/' '-_')
volume; ctl=$vol
volume; state=$vol
docker run --rm --pull never --network none --user 0:0 -v "$state:/state" --entrypoint chown "$new" 10002:10002 /state
volume; testctl=$vol
volume; api_socket=$vol
pg=$(docker run -d --pull never --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test \
  sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf)
containers+=("$pg")
for i in {1..50}; do docker exec "$pg" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null && break; sleep 0.5; done
api=$(docker run -d --pull never --network "container:$pg" --user 0:0 -v "$testctl:/control" -v "$api_socket:/api" \
  -e BYQ_GATEWAY_SERVICE_TOKEN="$(openssl rand -hex 32)" -e BYQ_MCP_ACP_JUDGMENT_PROOF_TOKEN="$proof" -e PYTHONPATH=/app \
  -v "$probe:/probe:ro" -v "$PWD/workers:/app/workers:ro" \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" -v "$PWD/services/backend/app:/app/app:ro" \
  -v "$PWD/services/backend/tests:/app/tests:ro" -v "$PWD/packages:/app/packages:ro" \
  --entrypoint python sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0 \
  -c 'from app import main
import uvicorn
uvicorn.run(main.app, uds="/api/backend.sock", access_log=True)')
containers+=("$api")
for i in {1..80}; do docker exec "$api" test -S /api/backend.sock && break; sleep 0.4; done
docker exec "$api" test -S /api/backend.sock || { docker logs --tail 12 "$api"; exit 1; }
mcp=$(docker run -d --pull never --network "$net" --network-alias mcp-acp-judgment \
  -v "$api_socket:/api:ro" -e BYQ_BACKEND_URL=http://127.0.0.1:8000 \
  -e BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY="$signing" -e BYQ_MCP_ACP_JUDGMENT_PROOF_TOKEN="$proof" \
  -e BYQ_MCP_ACP_JUDGMENT_SUBSET=1 -e BYQ_MCP_ACP_JUDGMENT_ADMISSION_ENABLED=1 -e BYQ_MCP_ACP_JUDGMENT_PORT=8301 \
  -v "$PWD/services/mcp/src:/app/src:ro" -v "$PWD/services/mcp/tests:/app/tests:ro" -v "$probe/a3/relay.mjs:/relay.mjs:ro" \
  -v "$PWD/services/mcp/package.json:/app/package.json:ro" -v "$PWD/services/mcp/tsconfig.json:/app/tsconfig.json:ro" \
  --tmpfs /app/dist:rw,mode=1777 --tmpfs /relay:rw,mode=1777 --entrypoint sh \
  sha256:d519a5d1f3eac5dc6401473594ea9b9337890dc09847dc3488bdb6d4d7df0bf7 \
  -ec 'npm run build && (node /relay.mjs & exec node dist/src/server.js)')
containers+=("$mcp")
runner=$(docker run -d --pull never --network "$net" --security-opt no-new-privileges --user 0:0 \
  -e BYQ_ACP_ROLE=judgment -e BYQ_ACP_JUDGMENT_RUNNER_CONTROL_SECRET="$secret" -v "$ctl:/run/byq-acp-runner" "$new")
containers+=("$runner")
for i in {1..60}; do docker exec "$mcp" test -S /relay/mcp.sock && break; sleep .3; done
docker exec "$mcp" test -S /relay/mcp.sock || { docker logs "$mcp"; exit 1; }
docker exec "$runner" test -S /run/byq-acp-runner/control.sock || { docker logs "$runner"; exit 1; }
docker exec -d "$api" python /probe/judgment-flow/control.py
adapter(){
  timeout 85 docker run --rm -i --pull never --network "$net" --user 10002:10002 --group-add 10005 \
    --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,mode=1777 \
    -v "$testctl:/control:ro" -v "$probe/judgment-flow:/probe:ro" -v "$ctl:/run/byq-acp-runner" -v "$state:/state" -v "$api_socket:/api:ro" \
    -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_BACKEND_URL=http://127.0.0.1:8000 \
    -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" -e BYQ_RUNTIME_JUDGMENT_TOKEN="$service" \
    -e BYQ_MCP_ACP_JUDGMENT_URL=http://mcp-acp-judgment:8301/mcp/v1 -e BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY="$signing" \
    -e BYQ_JUDGMENT_ACP_LIFECYCLE_ENABLED=1 -e BYQ_ACP_JUDGMENT_RUNNER_CONTROL_SECRET="$secret" \
    -e BYQ_DSH_PROVIDER=deepseek-official -e BYQ_DSH_MODEL=deepseek-flash -e DEEPSEEK_API_KEY=offline-synthetic \
    -e DSH_SESSION_ROOT=/state -e BYQ_WORKFLOW_TRACE_ROOT=/state/traces -e BYQ_DSH_ACP_PROCESS_TRANSPORT=local \
    -e BYQ_DSH_COMPATIBILITY_RELEASE=dsh-v0.3.0-rc.4-acp \
    --entrypoint /opt/byq-venv/bin/python "$new" -u /probe/driver.py "$@"
}
trap 'docker logs --tail 20 "$api"; docker logs --tail 8 "$runner"; docker logs --tail 6 "$mcp"' ERR
crash_at(){
  local code=0
  adapter "$1" || code=$?
  [[ "$code" == 72 ]] || { echo "Unexpected exit: $code"; exit 1; }
}
if [[ $# == 0 ]]; then set -- normal restart result; fi
for group in "$@"; do
  case "$group" in
    normal) adapter success cancel revoke ;;
    restart)
      crash_at crash
      secret=$(openssl rand -base64 32 | tr '+/' '-_') adapter no-proof
      crash_at after-transfer
      crash_at after-settle
      adapter recover ;;
    result) crash_at after-result; adapter recover-result ;;
    *) exit 2 ;;
  esac
done
