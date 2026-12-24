# Called after the legacy Runner is stopped, with only a synthetic waiting task.
net="byq-a3-auto-$$"
docker network create --internal "$net" >/dev/null
qa=sha256:55ba9a2f96b5ee65ffd6af0b943e5c4055259f43b58317498e6484435d45172c
gw=$(docker run --pull never -d --network "$net" --network-alias gateway --user 10002:10002 \
  -v "$PWD/services/gateway/app:/app/app:ro" -v "$PWD/packages:/app/packages:ro" \
  -e A3_VERIFY_SUBMISSIONS=1 -e A3_REPAIR="$repair" -e PYTHONPATH=/app -e BYQ_WORKFLOW_TRACE_ROOT=/traces -v "$traces:/traces" \
  -v "$rt:/rt:ro" -v "$api_socket:/api:ro" -v "$dir/a3/auto/gateway.py:/serve.py:ro" \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 -e BYQ_RUNTIME_ADAPTER_URL=http://127.0.0.1:8400 \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN="$token" --entrypoint python \
  sha256:d5dbc3f62756e7fdcc59832d26271c00ba10f8c77016ad6734f99eb827a42930 /serve.py)
containers+=("$gw")
web=$(docker run --pull never -d --network "$net" --network-alias frontend \
  -v "$PWD/apps/frontend/src:/app/src:ro" -v "$PWD/apps/frontend/index.html:/app/index.html:ro" \
  -v "$dir/browser/vite.config.mjs:/app/probe.config.mjs:ro" --entrypoint sh "$qa" \
  -ec 'exec /app/node_modules/.bin/vite --config /app/probe.config.mjs --host 0.0.0.0 --port 5173 --strictPort')
containers+=("$web")
for i in {1..50}; do
  [[ $(docker inspect -f '{{.State.Running}}' "$gw") == true ]] || { docker logs --tail 20 "$gw"; exit 1; }
  docker exec "$web" node -e "fetch('http://gateway:8100/readyz').then(r=>process.exit(r.ok?0:1))" >/dev/null 2>&1 && break
  sleep 0.5
done
if [[ -z $repair ]]; then
count=1
if [[ $multi ]]; then count=2; fi
docker logs "$gw" 2>&1 | grep -x "COLD_RESTORE_OK $count" >/dev/null || { docker logs --tail 15 "$gw"; exit 1; }
echo "PASS separate Gateway restored $count registered session(s) via Adapter HTTP and persisted recovery boundary"
fi
sibling=""
if [[ $multi ]]; then
  sibling=$(docker exec "$gw" python -c 'import json; print(json.load(open("/traces/byq-session-sibling.continuation.json"))["context"]["conversation_id"])')
fi
read -r username cid < <(docker exec "$api" python -c 'import json, os; j=json.load(open("/ledger/browser-job.json" if os.path.exists("/ledger/browser-job.json") else "/ledger/job.json")); print(j["owner_principal"],j["conversation"])')
probe_js="$dir/a3/auto/browser.mjs"
if [[ $a4 ]]; then probe_js="$dir/a4/browser.mjs"; fi
launch_chrome(){
chrome=$(docker run --pull never -d --shm-size=512m --network "container:$web" \
  -v /usr/share/fonts:/usr/share/fonts:ro -v /etc/fonts:/etc/fonts:ro \
  -v /opt/google/chrome:/opt/google/chrome:ro -v /usr/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu:ro \
  -e A3_MULTI="$multi" -e A3_FOLLOW="$follow" -e A3_REPAIR="$repair" -v "$probe_js:/app/probe.mjs:ro" --entrypoint node "$qa" /app/probe.mjs "$username" "$cid" "$1" "$sibling")
containers+=("$chrome")
}
launch_chrome "${offline:-live}"
diagnose() {
  for service in "$chrome" "$gw" "${adapter:-$mcp}" "$api"; do docker logs --tail 24 "$service" >&2; done
}
for i in {1..85}; do
  docker logs "$chrome" 2>&1 | grep -x READY >/dev/null && break
  [[ $(docker inspect -f '{{.State.Running}}' "$chrome") == true ]] || break
  sleep 1
done
docker logs "$chrome" 2>&1 | grep -x READY >/dev/null || { diagnose; exit 1; }
echo "PASS Chrome opened original conversation while $fixture pending"
if [[ $a4 == --a4-upgrade ]]; then
  source "$dir/a4/drain.sh"
  return
fi
if [[ $offline ]]; then
  [[ $(timeout 10 docker wait "$chrome") == 0 ]] || { diagnose; exit 1; }
  echo 'PASS Chrome exited before completion'
fi
docker exec "$api" python /probe/"$fixture".py complete
if [[ $repair && -z $a4 ]]; then start_adapter; fi
if [[ $offline ]]; then
  for i in {1..130}; do docker exec "$api" test -f /ledger/settled && break; sleep 1; done
  docker exec "$api" test -f /ledger/settled || { echo "missing settlement marker" >&2; diagnose; exit 1; }
  echo 'PASS settled with no Chrome process; logging in again'
  launch_chrome reopen
fi
status=$(timeout 160 docker wait "$chrome") || { diagnose; exit 1; }
[[ $status == 0 ]] || { diagnose; exit 1; }
docker logs "$chrome"
for i in {1..30}; do docker exec "$api" test -f /ledger/settled && break; sleep 1; done
docker exec "$api" test -f /ledger/settled || { echo "missing settlement marker" >&2; diagnose; exit 1; }
expected="AUTO_PROMPT timer"
if [[ $a4 ]]; then
  expected=$'AUTO_PROMPT other\nAUTO_PROMPT timer\nAUTO_PROMPT other'
  if [[ $deny ]]; then docker logs "$adapter" 2>&1 | grep '^PASS DSH denied second demand before MCP$'; fi
  middle=default
  if [[ $a4 == --a4-rc4 ]]; then middle=data-read; fi
  [[ $(docker logs "$adapter" 2>&1 | grep '^SLOT ') == "$(printf 'SLOT default\nSLOT %s\nSLOT default' "$middle")" ]] || { diagnose; exit 1; }
  echo "PASS $a4 Runner selectors default / $middle / default"
  for marker in first settled followed; do
    for i in {1..20}; do docker exec "$api" test -f "/ledger/$marker" && break; sleep .5; done
    docker exec "$api" test -f "/ledger/$marker" || { diagnose; exit 1; }
  done
elif [[ $follow || $multi == --failed ]]; then
  expected+=$'\nAUTO_PROMPT other'
  for i in {1..30}; do docker exec "$api" test -f /ledger/followed && break; sleep .5; done
  docker exec "$api" test -f /ledger/followed || { diagnose; exit 1; }
fi
attempts=$(docker logs "$gw" 2>&1 | grep '^PROMPT_ATTEMPT ' || true)
if [[ $attempts != "${expected//AUTO_PROMPT/PROMPT_ATTEMPT}" ]]; then
  printf 'unexpected Gateway submission attempts %q\n' "$attempts" >&2
  diagnose
  exit 1
fi
python3 -B "$dir/a3/auto/check-receipts.py" "$gw" "$adapter" "$(wc -l <<< "$attempts")" || { diagnose; exit 1; }
if [[ $repair && -z $a4 ]]; then
  docker logs "$adapter" 2>&1 | grep '^PASS durable reattachment and ACK before automatic read$'
fi
echo 'PASS Gateway timer submitted one prompt and the original continuation settled'
