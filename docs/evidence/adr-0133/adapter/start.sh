# Sourced only by business-probe.sh in a fresh offline namespace.
adapter_image=${ADAPTER_IMAGE:-sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684}
[[ $adapter_image =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
start "${app[@]}" --tmpfs /tmp:rw,mode=1777 -e PROBE_ADAPTER=1 -e PROBE_ROLE="${PROBE_ROLE:-strategy_researcher}" \
  "$backend" uvicorn app.main:app --host 127.0.0.1 --port 8000
api=$id
sources=(-v "$PWD/plugins/dsh-byq/runtime:/identity:ro" -v "$PWD/services/runtime-adapter/app:/app/app:ro"
  -v "$PWD/packages/contracts:/app/packages/contracts:ro" -v "$PWD/packages/operations:/app/packages/operations:ro")
if [[ -n ${ADAPTER_IMAGE:-} ]]; then
  sources=(-e PROBE_REQUIRE_RC4=1)
fi
start --network "container:$db" -v "$dir/adapter:/probe:ro" --user 10002:10002 --cap-drop ALL \
  --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,mode=1777 \
  "${sources[@]}" -e BYQ_BACKEND_URL=http://127.0.0.1:8000 \
  -e PYTHONPATH=/app -w /app --entrypoint /opt/byq-venv/bin/uvicorn "$adapter_image" \
  app.main:app --host 127.0.0.1 --port 8400
worker=$id
if [[ ${PROBE_NATIVE:-} == 1 ]]; then
  produce() { docker exec -e PYTHONPATH=/app:/probe "$api" python /probe/native.py "$1"; }
  for i in {1..60}; do
    docker exec "$api" python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/healthz");urlopen("http://127.0.0.1:8300/healthz")' >/dev/null 2>&1 && break
    sleep .5
  done
  data=$(produce seed)
  (produce assign && docker exec "$worker" touch /tmp/assigned &&
   produce withdraw && docker exec "$worker" touch /tmp/withdrawn) &
  producer=$!
  printf '%s' "$data" | timeout 75 docker exec -i "$worker" node /probe/native.mjs || {
    docker logs --tail 10 "$api"
    exit 1
  }
  wait "$producer"
  return
fi
run_phase() {
  docker exec -i -e PYTHONPATH=/app:/probe "$api" python - "$1" < "$dir/business_probe.py" || {
    docker logs --tail 15 "$worker"
    docker logs --tail 15 "$api"
    exit 1
  }
}
signed_read() {
  docker exec "$api" cat /tmp/probe-state.json | docker exec -i "$worker" node /probe/signed-read.mjs "$1"
}
run_phase first
signed_read first
marker=/tmp/sessions/task/.byq-acp-root-binding.json
saved=$(docker exec "$worker" cat "$marker")
docker restart -t 5 "$worker" >/dev/null
printf '%s' "$saved" | docker exec -i "$worker" sh -ec 'umask 077; mkdir -p /tmp/sessions/task; cat > /tmp/sessions/task/.byq-acp-root-binding.json'
run_phase second
signed_read second
run_phase cancelled
if docker logs "$worker" 2>&1 | grep -E 'Traceback'; then exit 1; fi
# The pre-boot GET can legitimately report that no authority is registered.
if docker logs "$api" 2>&1 | grep -v 'GET /internal/runtime-authority/current HTTP/1.1" 503' | grep -E 'Traceback|HTTP/1.1" 5[0-9][0-9]'; then exit 1; fi
