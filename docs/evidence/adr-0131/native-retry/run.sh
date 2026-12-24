#!/usr/bin/env bash
# Disposable local volumes, real rc4 image and actual Product Adapter/Runner.
set -euo pipefail
source_root=${BYQ_SOURCE_ROOT:-$(git rev-parse --show-toplevel)}
probe_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
image=${ACP_RELEASE_IMAGE:?set ACP_RELEASE_IMAGE to the immutable rc4 image ID}
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $(docker image inspect "$image" --format '{{.Id}}') == "$image" ]]
image_source=$(docker run --pull never --rm --network none --entrypoint cat "$image" /opt/dsh-runtime/.byq-source-commit)
[[ $image_source == 22a53e17f6b4c38096bfa655da76c46f2f9887b3 ]]
temp=$(mktemp -d "$probe_dir/.run.XXXXXXXX")
volumes=()
containers=()
volume() { item=$(docker volume create); volumes+=("$item"); }
cleanup() {
  for item in "${containers[@]}"; do docker rm -fv "$item" >/dev/null 2>&1 || true; done
  for item in "${volumes[@]}"; do docker volume rm "$item" >/dev/null 2>&1 || true; done
  rmdir "$temp"
}
trap cleanup EXIT

base=/var/lib/byq/dsh-sessions
domain_image=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
postgres_image=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
volume
session_volume=$item
volume
trace_volume=$item
volume
api_socket_volume=$item
runtime_token=$(openssl rand -hex 32)
proof=$(openssl rand -hex 32)
docker run --pull never --rm --network none --user 0:0 -v "$trace_volume:/traces" \
  --entrypoint chown "$image" 10002:10002 /traces
postgres=$(docker run -d --pull never --network none \
  --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test \
  "$postgres_image")
containers+=("$postgres")
for _ in {1..50}; do
  docker exec "$postgres" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null && break
  sleep 0.5
done
api=$(docker run -d --pull never --network "container:$postgres" --user 0:0 \
  -v "$api_socket_volume:/api" -e BYQ_MCP_BACKEND_PROOF_TOKEN="$proof" \
  -e PYTHONPATH=/app \
  -v "$probe_dir:/probe:ro" -v "$source_root/workers:/app/workers:ro" \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN="$runtime_token" \
  -v "$source_root/services/backend/app:/app/app:ro" \
  -v "$source_root/services/backend/tests:/app/tests:ro" \
  -v "$source_root/packages:/app/packages:ro" \
  --entrypoint python "$domain_image" -c \
  'from app import main
import uvicorn
uvicorn.run(main.app, uds="/api/backend.sock", access_log=True)')
containers+=("$api")
for _ in {1..80}; do docker exec "$api" test -S /api/backend.sock && break; sleep 0.4; done
docker exec "$api" test -S /api/backend.sock
workspace=$(docker exec "$api" python -c \
  "from tests.workspace_helpers import trusted_agent_context; print(trusted_agent_context('slot-owner')['x-byq-workspace-id'])")
[[ $workspace =~ ^[A-Za-z0-9_-]+$ ]]

root="$base/dsh-v0.3.0-rc.4-acp"
signing=$(openssl rand -hex 32)
discovery=$(openssl rand -hex 32)
token=$runtime_token
secret=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')
scenarios=(control lost-control cancel write lost-write storage timeout legacy-key corrected-tool normal max-truncated recover prior-read round-cap exhaust non-object mixed empty missing-usage \
  truncated rate-limit server-error network-drop provider-limit max-tokens tool-limit)
if [[ $# -gt 0 ]]; then scenarios=("$@"); fi
for scenario in "${scenarios[@]}"; do
  volume
  control_volume=$item
  runner=$(docker run -d --pull never --network none --security-opt no-new-privileges \
    --user 0:0 -e BYQ_ACP_ROLE=product -e BYQ_ACP_PRODUCT_WORKSPACE_ID="$workspace" \
    -e BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET="$secret" \
    -v "$control_volume:/run/byq-acp-product-runner" \
    -v "$session_volume:$root/$workspace" "$image")
  containers+=("$runner")
  for _ in {1..50}; do
    docker exec "$runner" test -S /run/byq-acp-product-runner/control.sock && break
    sleep 0.2
  done
  docker exec "$runner" test -S /run/byq-acp-product-runner/control.sock
  docker exec "$api" python -c 'from app.user_auth import UserAuthStore
import sys
store = UserAuthStore()
user = next(row["user_id"] for row in store.list_users(actor_role="admin")["users"]
            if row["username"] == "slot-owner")
revision = store.get_agent_execution_options(user)["revision"]
options = {
  "provider-limit": {"max_provider_calls": 1},
  "max-tokens": {"max_output_tokens_per_call": 2},
  "tool-limit": {"max_tool_calls": 1},
}.get(sys.argv[1], {})
store.update_agent_execution_options(user, {
  "schema_version": "agent-execution-options.v1", "expected_revision": revision,
  "options": options,
})
store.close()' "$scenario"
  docker run --pull never --rm --network "container:$runner" --user 10002:10002 \
    --group-add 10006 --security-opt no-new-privileges --cap-drop ALL --read-only \
    --tmpfs /tmp:rw,mode=1777 -e PYTHONPATH=/app:/ \
    -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_DSH_PROCESS_OWNERSHIP=root-turn \
    -e A3_WORKSPACE="$workspace" -e DSH_SESSION_ROOT="$root" \
    -e BYQ_DSH_COMPATIBILITY_RELEASE=dsh-v0.3.0-rc.4-acp \
    -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" -e BYQ_CREDENTIAL_RESOLVER_TOKEN="$proof" \
    -e BYQ_DSH_ACP_PROCESS_TRANSPORT=product-slot-v1 -e BYQ_ACP_PRODUCT_SLOT_A3="$secret" \
    -e BYQ_ACP_PRODUCT_SLOT_BINDINGS="{\"$workspace\":{\"socket_path\":\"/run/byq-acp-product-runner/control.sock\",\"control_secret_env\":\"BYQ_ACP_PRODUCT_SLOT_A3\"}}" \
    -e BYQ_MCP_URL=http://127.0.0.1:18775/mcp/v1 \
    -e BYQ_MCP_ACP_DISCOVERY_TOKEN="$discovery" -e BYQ_MCP_ACP_SIGNING_KEY="$signing" \
    -v "$control_volume:/run/byq-acp-product-runner" -v "$session_volume:$root/$workspace" \
    -v "$trace_volume:/traces" -e BYQ_WORKFLOW_TRACE_ROOT=/traces \
    -v "$probe_dir/probe.py:/probe/probe.py:ro" \
    -v "$api_socket_volume:/api:ro" \
    --entrypoint /opt/byq-venv/bin/python "$image" -u /probe/probe.py "$scenario"
  docker stop -t 3 "$runner" >/dev/null
  docker rm -f "$runner" >/dev/null
  remaining=()
  for container in "${containers[@]}"; do
    [[ $container == "$runner" ]] || remaining+=("$container")
  done
  containers=("${remaining[@]}")
done
