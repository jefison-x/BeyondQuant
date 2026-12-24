#!/usr/bin/env bash
# Disposable volumes only. Never use a host session directory.
set -euo pipefail
dir="$PWD/docs/evidence/adr-0133"
a4=
deny=
unified=
pending=
repair=
follow=
fixture=job
browser_mode=
offline=
net=
historical=
restart=
multi=
isolated=
real_mcp=
for arg in "$@"; do
  case "$arg" in
    --slow-root) export A3_SLOW_ROOT=1 ;;
    --deny) deny=1 ;;
    --a4-upgrade|--a4-rc2|--a4-rc4) a4=$arg; repair=1; fixture=repair; browser_mode=1; historical=1; pending=1; real_mcp=1 ;;
    --unified|--five) unified="$arg" ;;
    --follow) follow=1 ;;
    --repair) repair=1; fixture=repair; browser_mode=1; historical=1; pending=1; real_mcp=1 ;;
    --isolated|--failed-isolated) isolated="$arg"; historical=1; restart=1; pending=1; real_mcp=1 ;;
    --multi|--failed) multi="$arg"; browser_mode=1; historical=1; pending=1; real_mcp=1 ;;
    --offline) offline=leave; browser_mode=1; historical=1; pending=1; real_mcp=1 ;;
    --browser) browser_mode=1; historical=1; pending=1; real_mcp=1 ;;
    --pending) pending=1 ;;
    --mcp) real_mcp=1; pending=1 ;;
    --restart) restart=1; historical=1 ;;
    --historical) historical=1 ;;
    *) exit 2 ;;
  esac
done
[[ -z ${A3_SLOW_ROOT:-} || $a4 == --a4-upgrade ]] || exit 2
[[ -z $deny || $a4 == --a4-rc4 ]] || exit 2
[[ -z $isolated || -z $browser_mode ]] || exit 2
old=sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684
new=sha256:c09a0d0b323b295c959e9c4e878d9d425ddba2e317f22da07dea39db9a441174
if [[ $repair ]]; then
  [[ -z $restart && -z $multi ]] || exit 2
  new=sha256:505c3a41a8084b37f8a915d5247b74be37da2728becdb1085a6bbc10d5546827
fi
if [[ $follow ]]; then
  [[ $repair && -z $offline ]] || exit 2
  new=sha256:451143f118adb1981474110724c4db95a6bf41dee492a3f3c21956fba2da823e
fi
if [[ $a4 || $unified ]]; then
  [[ -z $a4 || ( -z $restart && -z $multi ) ]] || exit 2
  new=sha256:601b58302205d3afd6f37022141af2a96aa36aa0e17876ac69ce6947a3aae0ed
  if [[ $unified == --five ]]; then
    new=${ACP_RELEASE_IMAGE:?set ACP_RELEASE_IMAGE to the immutable unified image ID}
    [[ $new =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
  fi
  if [[ $a4 ]]; then
    [[ -z $offline && -z $follow ]] || exit 2
    if [[ $a4 == --a4-rc2 ]]; then new=$old; fi
  fi
fi
tmp=$(mktemp -d "$dir/.a3.XXXXXXXX")
volumes=()
containers=()
volume() { vol=$(docker volume create); volumes+=("$vol"); }
cleanup(){
  for c in "${containers[@]}"; do docker rm -fv "$c" >/dev/null 2>&1 || true; done
  for v in "${volumes[@]}"; do docker volume rm "$v" >/dev/null; done
  if [[ -f "$tmp/old.yml" ]]; then unlink "$tmp/old.yml"; fi
  if [[ $net ]]; then docker network rm "$net" >/dev/null; fi
  rmdir "$tmp"
}
trap cleanup EXIT
if [[ -z $historical ]]; then
  docker run --rm --network none --pull never --entrypoint cat "$old" /opt/byq/profiles/byq-product.patch.yml |
    sed 's@https://opencode.ai/zen/go/v1@http://127.0.0.1:18774/v1@g' > "$tmp/old.yml"
  printf '\n- id: acp\n  config:\n    provider: opencode-go-chat\n    model: deepseek-v4.1-flash\n' >> "$tmp/old.yml"
fi
base=/var/lib/byq/dsh-sessions
socket=/run/byq-acp-product-runner
token=$(openssl rand -hex 32)
proof=$(openssl rand -hex 32)
signing=$(openssl rand -hex 32)
discovery=$(openssl rand -hex 32)
volume; oldvol=$vol
volume; newvol=$vol
volume; rt=$vol
volume; traces=$vol
volume; receipts=$vol
docker run --pull never --rm --network none --user 0:0 -v "$rt:/rt" -v "$traces:/traces" -v "$receipts:/receipts" --entrypoint chown "$new" 10002:10002 /rt /traces /receipts
volume; ledger=$vol
volume; api_socket=$vol
pg=$(docker run -d --pull never --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test \
  sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf)
containers+=("$pg")
for i in {1..50}; do docker exec "$pg" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null && break; sleep 0.5; done
api_command=(-c 'from app import main
import uvicorn
import os, sys
if os.getenv("A3_SLOW_ROOT"):
    sys.path.insert(0, "/probe")
    from slow_registration import install
    install(main)
from packages.contracts.continuation_request import ALLOWED_MODEL, ALLOWED_PROVIDER
main.research_store.task_ready_model_route_resolver=lambda owner: dict(provider=ALLOWED_PROVIDER, model=ALLOWED_MODEL)
uvicorn.run(main.app, uds="/api/backend.sock", access_log=True)')
api=$(docker run -d --pull never --network "container:$pg" --user 0:0 -v "$ledger:/ledger" -v "$api_socket:/api" \
  -e A3_SLOW_ROOT="${A3_SLOW_ROOT:-}" -e BYQ_MCP_BACKEND_PROOF_TOKEN="$proof" -e PYTHONPATH=/app \
  -v "$dir/a3:/probe:ro" -v "$PWD/workers:/app/workers:ro" \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" -v "$PWD/services/backend/app:/app/app:ro" \
  -v "$PWD/services/backend/tests:/app/tests:ro" -v "$PWD/packages:/app/packages:ro" \
  --entrypoint python sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0 \
  "${api_command[@]}")
containers+=("$api")
for i in {1..80}; do docker exec "$api" test -S /api/backend.sock && break; sleep 0.4; done
docker exec "$api" test -S /api/backend.sock || { docker logs --tail 12 "$api"; exit 1; }
if [[ $pending ]]; then
  workspace=$(docker exec "$api" python /probe/"$fixture".py seed ${a4:+browser} | tail -1)
else
  workspace=$(docker exec "$api" python -c "from tests.workspace_helpers import trusted_agent_context; print(trusted_agent_context('slot-owner')['x-byq-workspace-id'])")
fi
[[ $workspace =~ ^[a-zA-Z0-9_-]+$ ]]
if [[ $real_mcp ]]; then source "$dir/a3/mcp.sh"; fi
for turn in 1 2 3; do
  if [[ $a4 && $a4 != --a4-upgrade && $turn == 1 ]]; then continue; fi
  if [[ $pending && $turn == 2 && -z $browser_mode ]]; then docker exec "$api" python /probe/job.py complete; fi
  image=$new; family=dsh-v0.3.0-rc.4-acp; data=$newvol; mounts=()
  if [[ $turn == 1 ]]; then
    image=$old; family=dsh-v0.2.0-rc.2-acp; data=$oldvol
    if [[ -z $historical ]]; then mounts=(-v "$tmp/old.yml:/opt/byq/profiles/byq-product.patch.yml:ro"); fi
  fi
  if [[ $a4 == --a4-rc2 ]]; then family=dsh-v0.2.0-rc.2-acp; fi
  root="$base/$family"
  volume; ctl=$vol
  secret=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')
  shared=(-v "$ctl:$socket" -v "$data:$root/$workspace")
  runner=$(docker run -d --pull never --network none --security-opt no-new-privileges --user 0:0 \
    -e BYQ_ACP_ROLE=product -e BYQ_ACP_PRODUCT_WORKSPACE_ID="$workspace" \
    -e BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET="$secret" "${shared[@]}" "${mounts[@]}" "$image")
  containers+=("$runner")
  for i in {1..50}; do docker exec "$runner" test -f "$socket/ready" && break; sleep 0.2; done
  docker exec "$runner" test -f "$socket/ready" || { docker logs "$runner"; exit 1; }
  docker run --pull never --rm --network none --user 0:0 -v "$ledger:/ledger" --entrypoint chown "$image" 10002:10002 /ledger
  sources=()
  if [[ $turn == 1 && -z $historical ]]; then
    sources=(-v "$PWD/services/runtime-adapter/app:/app/app:ro" -v "$PWD/packages:/app/packages:ro")
  elif [[ $turn == 2 ]]; then
    sources=(-v "$oldvol:$base/dsh-v0.2.0-rc.2-acp/$workspace:ro")
  fi
  if [[ $a4 ]]; then sources=(); fi
  if [[ $real_mcp ]]; then sources+=(-v "$relay:/relay:ro"); fi
  if [[ $turn != 1 || $historical ]]; then
    sources+=(-v "$PWD/services/gateway/app:/actual_gateway/app:ro")
  fi
  mode=(--rm)
  if [[ $browser_mode && ( $turn == 2 || $a4 == --a4-upgrade ) ]]; then mode=(-d -v "$rt:/rt"); fi
  run_adapter() {
  docker run --pull never "${mode[@]}" --network "container:$runner" --user 10002:10002 --group-add 10006 \
    --security-opt no-new-privileges --cap-drop ALL --read-only --tmpfs /tmp:rw,mode=1777 \
    -e A4_DENY="$deny" -e A4="$a4" -e A3_FOLLOW="$follow" -e A3_ISOLATED="$isolated" -e A3_SIBLING="${2:-}" -e A3_STAGE_ONLY="${1:-}" -e PYTHONPATH=/app:/ -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_DSH_PROCESS_OWNERSHIP=root-turn \
    -e BYQ_TEST_RELEASE_IMAGE="${ACP_RELEASE_IMAGE:-}" -v "$traces:/traces" -e BYQ_WORKFLOW_TRACE_ROOT=/traces -e A3_REPAIR="$repair" -e A3_BROWSER="$browser_mode" -e A3_MCP="$real_mcp" -e A3_HISTORICAL="$historical" -e A3_WORKSPACE="$workspace" -v "$receipts:/receipts" -e BYQ_APPROVAL_RECEIPT_ROOT=/receipts -e DSH_SESSION_ROOT="$root" -e BYQ_DSH_ACP_PROCESS_TRANSPORT=product-slot-v1 \
    -e BYQ_DSH_COMPATIBILITY_RELEASE="$family" -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" \
    -e BYQ_ACP_PRODUCT_SLOT_A3="$secret" -e BYQ_ACP_PRODUCT_SLOT_BINDINGS="{\"$workspace\":{\"socket_path\":\"$socket/control.sock\",\"control_secret_env\":\"BYQ_ACP_PRODUCT_SLOT_A3\"}}" \
    -e BYQ_MCP_URL=http://127.0.0.1:18775/mcp/v1 -e BYQ_MCP_ACP_DISCOVERY_TOKEN="$discovery" \
    -e BYQ_MCP_ACP_SIGNING_KEY="$signing" -e BYQ_CREDENTIAL_RESOLVER_TOKEN="$(openssl rand -hex 32)" \
    "${shared[@]}" "${sources[@]}" "${mounts[@]}" -v "$ledger:/ledger" -v "$api_socket:/api:ro" -v "$dir:/probe:ro" \
    --entrypoint /opt/byq-venv/bin/python "$image" /probe/a3/adapter.py "$turn" || { docker logs --tail 12 "$runner"; docker logs --tail 10 "$api"; if [[ $real_mcp ]]; then docker logs --tail 6 "$mcp"; fi; exit 1; }
  }
  if [[ ( $multi || $isolated ) && $turn == 1 ]]; then
    run_adapter "" "${multi:-sibling}"
    if [[ $isolated ]]; then docker exec "$api" python /probe/job.py isolate; fi
  fi
  if [[ $restart && $turn == 2 && ( -z $browser_mode || -z ${ACP_RELEASE_IMAGE:-} ) ]]; then
    mode=(--rm)
    run_adapter stage
    if [[ $browser_mode ]]; then mode=(-d -v "$rt:/rt"); fi
  fi
  if [[ $browser_mode && ( $turn == 2 || $a4 == --a4-upgrade ) ]]; then
    start_adapter(){
    adapter=$(run_adapter)
    containers+=("$adapter")
    for i in {1..45}; do
      [[ $(docker inspect -f '{{.State.Running}}' "$adapter") == true ]] || break
      docker exec "$adapter" test -S /rt/adapter.sock && break
      sleep 0.5
    done
    docker exec "$adapter" test -S /rt/adapter.sock || { docker logs "$adapter"; exit 1; }
    }
    if [[ -z $repair || $a4 ]]; then start_adapter; fi
    if [[ $restart && $turn == 2 && -z $repair && ${ACP_RELEASE_IMAGE:-} ]]; then
      # Release builds open the real HTTP service, including on the first
      # boot. Stop it before Gateway takes ownership of the legacy session.
      docker stop -t 5 "$adapter" >/dev/null
      start_adapter
      echo "PASS restarted release Adapter before Gateway migration"
    fi
    source "$dir/a3/auto/browser.sh"
    if [[ $a4 == --a4-upgrade ]]; then
      if [[ ${A3_SLOW_ROOT:-} ]]; then docker exec "$api" touch /ledger/slow-root; fi
      a4=
      follow=1
      continue
    fi
    break
  fi
  run_adapter
  docker stop -t 3 "$runner" >/dev/null
done
if [[ $repair ]]; then
  docker exec "$api" python /probe/repair.py verify
  docker logs "$api" 2>&1 | python3 "$dir/a3/verify.py" repair
elif [[ $real_mcp ]]; then
  task=$(docker exec "$api" python -c 'import json; print(json.load(open("/ledger/job.json"))["task"])')
  docker logs "$api" 2>&1 | python3 "$dir/a3/verify.py" "$task"
fi
