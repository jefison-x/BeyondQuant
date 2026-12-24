#!/usr/bin/env bash
# Isolated paired benchmark. The host proxy owns credentials, budget and billing.
set -euo pipefail
[[ ( $# == 2 || ( $# == 3 && ( $3 == --funds || $3 == --complex || $3 == --restart-training ) ) ) && ( $1 == rc2 || $1 == rc4 ) ]] || { echo 'usage: live.sh rc2|rc4 /absolute/path/model.sock' >&2; exit 2; }
complex=${3:-}
funds=
if [[ $complex == --funds ]]; then
  [[ $1 == rc4 && $2 == "$PWD"/docs/evidence/adr-0133/a3/.funds.*/model.sock ]] || exit 2
  funds=1
  complex=
fi
version=$1
ml_direct=1
restart_training=
if [[ $complex == --restart-training ]]; then
  [[ $version == rc4 && $2 == "$PWD"/docs/evidence/adr-0133/a3/.training.*/model.sock ]] || exit 2
  restart_training=1
fi
socket=$(realpath "$2")
[[ -S $socket && $socket != *:* ]] || { echo 'Expected host proxy Unix socket' >&2; exit 2; }
socket_dir=$(dirname "$socket")
socket_name=$(basename "$socket")
[[ $socket_dir != / ]] || exit 2
# Only the dedicated relay socket may be exposed to the isolated Adapter.
[[ -z $(find "$socket_dir" -mindepth 1 -maxdepth 1 ! -samefile "$socket" -print -quit) ]] || exit 2
dir="$PWD/docs/evidence/adr-0133"
old=sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684
image=$old; family=dsh-v0.2.0-rc.2-acp
if [[ $version == rc4 ]]; then image=${ACP_RELEASE_IMAGE:?set ACP_RELEASE_IMAGE}; family=dsh-v0.3.0-rc.4-acp; fi
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
new=$image  # shared MCP fixture uses this image for disposable volume ownership
containers=(); volumes=(); net=
volume(){ vol=$(docker volume create); volumes+=("$vol"); }
cleanup(){
  for ((i=${#containers[@]}-1; i>=0; i--)); do
    docker rm -fv "${containers[i]}" >/dev/null 2>&1 || true
  done
  for v in "${volumes[@]}"; do docker volume rm "$v" >/dev/null 2>&1 || true; done
  if [[ $net ]]; then docker network rm "$net" >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT
token=$(openssl rand -hex 32); proof=$(openssl rand -hex 32); gateway_token=$(openssl rand -hex 32)
signing=$(openssl rand -hex 32); discovery=$(openssl rand -hex 32)
volume; ledger=$vol
volume; rt=$vol
volume; traces=$vol
volume; receipts=$vol
volume; api_socket=$vol
volume; data=$vol
docker run --pull never --rm --network none --user 0:0 -v "$rt:/rt" -v "$traces:/traces" -v "$data:/data" -v "$receipts:/receipts" \
  --entrypoint chown "$image" 10002:10002 /rt /traces /receipts /data
pg=$(docker run -d --pull never --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test \
  sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf)
containers+=("$pg")
for i in {1..60}; do docker exec "$pg" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break; sleep .5; done
api_extra=()
if [[ $complex ]]; then
  volume; sandbox_socket=$vol
  docker run --pull never --rm --network none --user 0:0 -v "$sandbox_socket:/bridge" \
    --entrypoint chown "$image" 10002:10002 /bridge
  api_extra=(-v "$sandbox_socket:/bridge:ro")
fi
api=$(docker run -d "${api_extra[@]}" --pull never --network "container:$pg" --user 0:0 \
  -v "$api_socket:/api" -v "$ledger:/ledger" -v "$dir:/probe:ro" \
  -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/services/backend/tests:/app/tests:ro" \
  -v "$PWD/packages:/app/packages:ro" -v "$PWD/workers:/app/workers:ro" \
  -e PYTHONPATH=/app -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_GATEWAY_SERVICE_TOKEN="$gateway_token" -e BYQ_MCP_BACKEND_PROOF_TOKEN="$proof" -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" \
  --entrypoint python sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0 \
  -c 'from app import main; import uvicorn; uvicorn.run(main.app, uds="/api/backend.sock", access_log=False)')
containers+=("$api")
for i in {1..100}; do docker exec "$api" test -S /api/backend.sock && break; sleep .5; done
docker exec "$api" test -S /api/backend.sock
docker exec "$api" python /probe/a3/live_seed.py
if [[ $funds ]]; then docker exec "$api" python /probe/a3/fund_seed.py; fi
unified=--five
source "$dir/a3/mcp.sh"
workspace=$(docker exec "$api" python -c "from tests.workspace_helpers import trusted_agent_context; print(trusted_agent_context('live-research')['x-byq-workspace-id'])")
# The actual workspace is resolved from durable identity when the Gateway opens a conversation.
socket_path=/run/byq-acp-product-runner
volume; ctl=$vol
secret=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')
runner=$(docker run -d --pull never --network none --security-opt no-new-privileges --user 0:0 \
  -e BYQ_ACP_ROLE=product -e BYQ_ACP_PRODUCT_WORKSPACE_ID="$workspace" \
  -e BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET="$secret" -v "$ctl:$socket_path" -v "$data:/var/lib/byq/dsh-sessions/$family/$workspace" "$image")
containers+=("$runner")
for i in {1..60}; do docker exec "$runner" test -f "$socket_path/ready" && break; sleep .5; done
docker exec "$runner" test -f "$socket_path/ready"

adapter=$(docker run -d --pull never --network "container:$runner" --user 10002:10002 --group-add 10006 \
  --security-opt no-new-privileges --cap-drop ALL --read-only --tmpfs /tmp:rw,mode=1777 \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 -e PYTHONPATH=/app:/ -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_DSH_PROCESS_OWNERSHIP=root-turn \
  -e BYQ_DSH_ACP_PROCESS_TRANSPORT=product-slot-v1 -e BYQ_DSH_COMPATIBILITY_RELEASE="$family" \
  -v "$receipts:/receipts" -e BYQ_APPROVAL_RECEIPT_ROOT=/receipts -e DSH_SESSION_ROOT="/var/lib/byq/dsh-sessions/$family" -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" \
  -e BYQ_MCP_URL=http://127.0.0.1:18775/mcp/v1 -e BYQ_MCP_ACP_DISCOVERY_TOKEN="$discovery" \
  -e BYQ_MCP_ACP_SIGNING_KEY="$signing" -e BYQ_CREDENTIAL_RESOLVER_TOKEN="$(openssl rand -hex 32)" \
  -e BYQ_ACP_PRODUCT_SLOT_A3="$secret" \
  -e BYQ_ACP_PRODUCT_SLOT_BINDINGS="{\"$workspace\":{\"socket_path\":\"$socket_path/control.sock\",\"control_secret_env\":\"BYQ_ACP_PRODUCT_SLOT_A3\"}}" \
  -e TRAINING_CRASH="$restart_training" -e LIVE_SOCKET="/live/$socket_name" -v "$socket_dir:/live:ro" -v "$ctl:$socket_path" \
  -v "$data:/var/lib/byq/dsh-sessions/$family/$workspace" -v "$rt:/rt" -v "$traces:/traces" \
  -e BYQ_WORKFLOW_TRACE_ROOT=/traces -v "$api_socket:/api:ro" -v "$relay:/relay:ro" -v "$dir:/probe:ro" \
  --entrypoint /opt/byq-venv/bin/python "$image" /probe/a3/live.py)
containers+=("$adapter")
for i in {1..80}; do docker exec "$adapter" test -S /rt/adapter.sock && break; sleep .5; done
docker exec "$adapter" test -S /rt/adapter.sock || { docker logs "$adapter"; exit 1; }
net="byq-live-$$"
docker network create --internal "$net" >/dev/null
gw=$(docker run -d --pull never --network "$net" --network-alias gateway --user 10002:10002 \
  -v "$PWD/services/gateway/app:/app/app:ro" -v "$PWD/packages:/app/packages:ro" \
  -e TRAINING_CRASH="$restart_training" -e DIRECT_TRAINING="${DIRECT_TRAINING:-}" -e A3_REPAIR=1 -e PYTHONPATH=/app -e BYQ_WORKFLOW_TRACE_ROOT=/traces -v "$traces:/traces" \
  -v "$rt:/rt:ro" -v "$api_socket:/api:ro" -v "$dir/a3/auto/gateway.py:/serve.py:ro" \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 -e BYQ_RUNTIME_ADAPTER_URL=http://127.0.0.1:8400 \
  -e BYQ_GATEWAY_SERVICE_TOKEN="$gateway_token" -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" --entrypoint python \
  sha256:d5dbc3f62756e7fdcc59832d26271c00ba10f8c77016ad6734f99eb827a42930 /serve.py)
containers+=("$gw")
qa=sha256:55ba9a2f96b5ee65ffd6af0b943e5c4055259f43b58317498e6484435d45172c
web=$(docker run -d --pull never --network "$net" --network-alias frontend \
  -v "$PWD/apps/frontend/src:/app/src:ro" -v "$PWD/apps/frontend/index.html:/app/index.html:ro" \
  -v "$dir/browser/vite.config.mjs:/app/probe.config.mjs:ro" --entrypoint sh "$qa" \
  -ec 'exec /app/node_modules/.bin/vite --config /app/probe.config.mjs --host 0.0.0.0 --port 5173 --strictPort')
containers+=("$web")
for i in {1..80}; do docker exec "$web" node -e "fetch('http://gateway:8100/readyz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))" >/dev/null 2>&1 && break; sleep .5; done
if [[ $complex ]]; then
  sessions=$(docker run --rm --pull never --network "container:$web" \
    -v "$dir/a3/complex-browser.mjs:/app/probe.mjs:ro" --entrypoint node "$qa" /app/probe.mjs init)
  cases=$(docker exec "$api" python /probe/a3/complex_seed.py "$sessions")
  sandbox=$(docker run -d --pull never --network none --user 10002:10002 \
    --security-opt no-new-privileges --cap-drop ALL --read-only --tmpfs /tmp:rw,mode=1777 \
    -v "$sandbox_socket:/bridge" \
    -v "$PWD/services/signal-sandbox/server.py:/opt/byq-signal-sandbox/server.py:ro" \
    -v "$PWD/services/signal-sandbox/runner.py:/opt/byq-signal-sandbox/runner.py:ro" \
    -v "$PWD/packages/contracts/bars_frame.py:/opt/byq-signal-sandbox/bars_frame.py:ro" \
    --entrypoint python sha256:eec389debe2e244af124b6f297e9b0d2b41d5d9abb819e614c0c0c9a2fc1a228 \
    -m uvicorn server:app --uds /bridge/sandbox.sock)
  containers+=("$sandbox")
  for i in {1..80}; do docker exec "$sandbox" test -S /bridge/sandbox.sock && break; sleep .5; done
  docker exec "$sandbox" test -S /bridge/sandbox.sock || { docker logs "$sandbox"; exit 1; }
  ml_worker=$(docker run -d --pull never --network "container:$pg" --user 0:0 \
    --security-opt no-new-privileges --cap-drop ALL --tmpfs /tmp:rw,mode=1777 \
    -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/packages:/app/packages:ro" \
    -v "$PWD/workers:/app/workers:ro" -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 \
    -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
    -e BYQ_ML_OBJECT_ROOT=/tmp/byq-ml-objects -e BYQ_ML_POLL_SECONDS=1 \
    --entrypoint python sha256:8719a55410092245f8e2e72f619c723af040adf341947b5f0049ac3f5138ebec \
    /app/workers/ml/worker.py)
  containers+=("$ml_worker")
  docker exec -d "$api" python /probe/a3/complex_worker.py "$cases"
  healthy=0
  for i in {1..80}; do
    if stamp=$(docker exec "$api" python /probe/a3/complex_health.py heartbeat 2>/dev/null) && \
       docker exec "$ml_worker" test -f /tmp/byq-ml-worker-ready >/dev/null 2>&1; then
      sleep 2
      if next=$(docker exec "$api" python /probe/a3/complex_health.py heartbeat 2>/dev/null) && \
         [[ $next != "$stamp" ]] && docker exec "$ml_worker" test -f /tmp/byq-ml-worker-ready; then
        healthy=1; break
      fi
    fi
    sleep .5
  done
  [[ $healthy == 1 ]] || { echo 'Complex workers did not become ready' >&2; exit 1; }
  chrome=$(docker run -d --pull never --shm-size=512m --network "container:$web" \
    -v /usr/share/fonts:/usr/share/fonts:ro -v /etc/fonts:/etc/fonts:ro \
    -v /opt/google/chrome:/opt/google/chrome:ro -v /usr/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu:ro \
    -e TRAINING_CRASH="$restart_training" -e DIRECT_TRAINING="${DIRECT_TRAINING:-}" -e ML_DIRECT_RESULT="$ml_direct" -e COMPLEX_CASES="$cases" -v "$dir/a3/complex-browser.mjs:/app/probe.mjs:ro" --entrypoint node "$qa" /app/probe.mjs run)
  containers+=("$chrome")
  if [[ $restart_training ]]; then
    for i in {1..150}; do
      docker exec "$gw" test -f /traces/cut && break
      [[ $(docker inspect -f '{{.State.Running}}' "$chrome") == true ]] || break
      sleep 1
    done
    if ! docker exec "$gw" test -f /traces/cut; then
      docker logs "$chrome"; docker logs "$gw" 2>&1 | tail -10; exit 1
    fi
    if [[ ${DIRECT_TRAINING:-} ]]; then
      docker kill "$gw" "$adapter" "$runner" >/dev/null
      docker start "$gw" >/dev/null
      echo "PASS restarted Gateway with Adapter and model runner stopped"
    else
      docker kill "$gw" "$adapter" >/dev/null
      docker start "$adapter" "$gw" >/dev/null
      echo "PASS interrupted Gateway and Adapter after durable approval claim"
    fi
  fi
  status=$(docker wait "$chrome")
  [[ $status == 0 ]] || { echo 'Complex browser failed' >&2; exit 1; }
  results=$(docker logs "$chrome" 2>&1 | sed -n 's/^COMPLEX_RESULT //p' | python3 -c 'import json,sys; print(json.dumps([json.loads(x) for x in sys.stdin]))')
  # Wait for accepted work to settle without resubmitting it.
  sleep 10
  settled=0
  for i in {1..72}; do
    active=$(docker exec "$api" python /probe/a3/complex_health.py active "$cases")
    if [[ $active == 0 ]]; then settled=1; break; fi
    sleep 5
  done
  if [[ $restart_training ]]; then
    docker logs "$adapter" 2>&1 | grep '^TRAINING_USAGE '
    docker logs "$gw" 2>&1 | grep -E 'PROMPT_ATTEMPT|AUTO_PROMPT' || true
    if [[ ${DIRECT_TRAINING:-} ]]; then
      [[ $(docker logs "$gw" 2>&1 | grep -c '^DIRECT_TRAINING_DISPATCH') == 1 ]]
      [[ $(docker inspect -f '{{.State.Running}}' "$adapter") == false ]]
      [[ $(docker inspect -f '{{.State.Running}}' "$runner") == false ]]
      docker exec "$api" python /probe/a3/direct_verify.py "$cases" "$results"
    else
      [[ $(docker logs "$gw" 2>&1 | grep -c '^AUTO_PROMPT timer') == 1 ]]
      docker exec -e TRAINING_CRASH=1 "$api" python /probe/a3/complex_verify.py "$cases" "$results"
    fi
  else
    docker exec -e ML_DIRECT_RESULT="$ml_direct" "$api" python /probe/a3/complex_verify.py "$cases" "$results"
  fi
  [[ $settled == 1 ]] || { echo 'Complex workers timed out with active work' >&2; exit 1; }
  docker exec "$ml_worker" test -f /tmp/byq-ml-worker-ready || { echo 'ML worker stopped' >&2; exit 1; }
  exit 0
fi
chrome=$(docker run -d --pull never --shm-size=512m --network "container:$web" \
  -v /usr/share/fonts:/usr/share/fonts:ro -v /etc/fonts:/etc/fonts:ro \
  -v /opt/google/chrome:/opt/google/chrome:ro -v /usr/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu:ro \
  -v "$dir/a3/live-answer.mjs:/app/live-answer.mjs:ro" \
  -e FUND_CASES="$funds" -v "$dir/a3/live-browser.mjs:/app/probe.mjs:ro" --entrypoint node "$qa" /app/probe.mjs)
containers+=("$chrome")
status=$(docker wait "$chrome")
[[ $status == 0 ]] || { echo 'Browser failed before reporting all cases' >&2; exit 1; }
results=$(docker logs "$chrome" 2>&1 | sed -n 's/^LIVE_RESULT //p' | python3 -c 'import json,sys; print(json.dumps([json.loads(x) for x in sys.stdin]))')
docker exec -e BYQ_TEST_CATALOG_GAP="${BYQ_TEST_CATALOG_GAP:-}" -e BYQ_TEST_METADATA="${BYQ_TEST_METADATA:-}" \
  "$api" python /probe/a3/live_verify.py "$results" "$funds"
