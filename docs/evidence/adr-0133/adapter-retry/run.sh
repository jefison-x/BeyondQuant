#!/usr/bin/env bash
# Disposable volumes only. Never use a host session directory.
set -euo pipefail
dir="$PWD/docs/evidence/adr-0133"
probe="$dir/adapter-retry"
new=${CANDIDATE_IMAGE:-sha256:cb71a55e860e3d76d2a2672a3e66b456c7b3457ccaa98ec86ed36d8b186e9692}
if [[ ${1:-} == --release ]]; then
  new=${ACP_RELEASE_IMAGE:?}
  [[ $new =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
fi
tmp=$(mktemp -d "$dir/.a3.XXXXXXXX")
volumes=()
containers=()
volume() { vol=$(docker volume create); volumes+=("$vol"); }
cleanup(){
  for c in "${containers[@]}"; do docker rm -fv "$c" >/dev/null 2>&1 || true; done
  for v in "${volumes[@]}"; do docker volume rm "$v" >/dev/null; done
  for f in compat_init.py runtime.py server.py dsh_acp.py; do
    if [[ -f "$tmp/$f" ]]; then unlink "$tmp/$f"; fi
  done
  rmdir "$tmp"
}
trap cleanup EXIT
base=/var/lib/byq/dsh-sessions
socket=/run/byq-acp-product-runner
token=$(openssl rand -hex 32)
proof=$(openssl rand -hex 32)
signing=$(openssl rand -hex 32)
discovery=$(openssl rand -hex 32)
volume; newvol=$vol
volume; traces=$vol
docker run --pull never --rm --network none --user 0:0 -v "$traces:/traces" --entrypoint chown "$new" 10002:10002 /traces
volume; api_socket=$vol
pg=$(docker run -d --pull never --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test \
  sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf)
containers+=("$pg")
for i in {1..50}; do docker exec "$pg" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null && break; sleep 0.5; done
api=$(docker run -d --pull never --network "container:$pg" --user 0:0 -v "$api_socket:/api" \
  -e BYQ_MCP_BACKEND_PROOF_TOKEN="$proof" -e PYTHONPATH=/app \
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
workspace=$(docker exec "$api" python -c "from tests.workspace_helpers import trusted_agent_context; print(trusted_agent_context('slot-owner')['x-byq-workspace-id'])")
[[ $workspace =~ ^[a-zA-Z0-9_-]+$ ]]
runner_args=()
if [[ ${1:-} == --release ]]; then
  adapter_args=(-e RELEASE_CHECK=1)
  set -- default-invalid missing-usage calls tool-limit
else
  python3 -B "$probe/prepare.py" "$tmp"
  runner_args=(-v "$tmp/server.py:/opt/byq/acp_product_runner/server.py:ro")
  adapter_args=(-v "$PWD/services/runtime-adapter/app:/app/app:ro"
    -v "$PWD/packages:/app/packages:ro" -v "$tmp/dsh_acp.py:/app/app/compat/dsh_acp.py:ro"
    -v "$tmp/compat_init.py:/app/app/compat/__init__.py:ro"
    -v "$tmp/server.py:/opt/byq/acp_product_runner/server.py:ro"
    -v "$tmp/runtime.py:/app/app/runtime.py:ro")
fi
root="$base/dsh-v0.3.0-rc.4-acp"
secret=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')
if [[ $# == 0 ]]; then set -- recover exhaust missing-usage calls tool-limit; fi
for case in "$@"; do
volume; ctl=$vol
shared=(-v "$ctl:$socket" -v "$newvol:$root/$workspace")
runner=$(docker run -d --pull never --network none --security-opt no-new-privileges --user 0:0 \
  -e BYQ_ACP_ROLE=product -e BYQ_ACP_PRODUCT_WORKSPACE_ID="$workspace" \
  -e BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET="$secret" \
  "${runner_args[@]}" "${shared[@]}" "$new")
containers+=("$runner")
for i in {1..50}; do docker exec "$runner" test -f "$socket/ready" && break; sleep 0.2; done
docker exec "$runner" test -f "$socket/ready" || { docker logs "$runner"; exit 1; }
  docker exec "$api" python -c 'from app.user_auth import UserAuthStore
import sys
users = UserAuthStore()
uid = next(x["user_id"] for x in users.list_users(actor_role="admin")["users"] if x["username"]=="slot-owner")
revision = users.get_agent_execution_options(uid)["revision"]
options = {"calls":{"max_provider_calls":1},"tool-limit":{"max_tool_calls":1}}.get(sys.argv[1],{})
users.update_agent_execution_options(uid, dict(schema_version="agent-execution-options.v1",expected_revision=revision,options=options))
users.close()' "$case"
  docker run --pull never --rm --network "container:$runner" --user 10002:10002 --group-add 10006 \
    --security-opt no-new-privileges --cap-drop ALL --read-only --tmpfs /tmp:rw,mode=1777 \
    -e PYTHONPATH=/app:/ -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_DSH_PROCESS_OWNERSHIP=root-turn \
    -e A3_WORKSPACE="$workspace" -e DSH_SESSION_ROOT="$root" -e BYQ_DSH_COMPATIBILITY_RELEASE=dsh-v0.3.0-rc.4-acp \
    -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" -e BYQ_CREDENTIAL_RESOLVER_TOKEN="$proof" \
    -e BYQ_DSH_ACP_PROCESS_TRANSPORT=product-slot-v1 -e BYQ_ACP_PRODUCT_SLOT_A3="$secret" \
    -e BYQ_ACP_PRODUCT_SLOT_BINDINGS="{\"$workspace\":{\"socket_path\":\"$socket/control.sock\",\"control_secret_env\":\"BYQ_ACP_PRODUCT_SLOT_A3\"}}" \
    -e BYQ_MCP_URL=http://127.0.0.1:18775/mcp/v1 -e BYQ_MCP_ACP_DISCOVERY_TOKEN="$discovery" \
    -e BYQ_MCP_ACP_SIGNING_KEY="$signing" "${shared[@]}" "${adapter_args[@]}" -v "$traces:/traces" -e BYQ_WORKFLOW_TRACE_ROOT=/traces -v "$probe:/probe:ro" -v "$api_socket:/api:ro" \
    --entrypoint /opt/byq-venv/bin/python "$new" -u /probe/probe.py "$case" "$runner" || {
       docker logs --tail 12 "$runner"; docker logs --tail 15 "$api"; exit 1;
    }
  docker stop -t 3 "$runner" >/dev/null
done
