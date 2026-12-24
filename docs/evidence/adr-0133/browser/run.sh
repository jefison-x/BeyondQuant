#!/usr/bin/env bash
# Local-only disposable Product stack. No image pulls or model credentials.
set -euo pipefail
root="$PWD"; dir="$root/docs/evidence/adr-0133/browser"
[[ -f "$dir/browser.mjs" && -f /opt/google/chrome/chrome ]] || exit 2
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
gateway=sha256:d5dbc3f62756e7fdcc59832d26271c00ba10f8c77016ad6734f99eb827a42930
qa=sha256:55ba9a2f96b5ee65ffd6af0b943e5c4055259f43b58317498e6484435d45172c
net="byq-qualification-browser-$$"; containers=()
cleanup(){ for id in "${containers[@]}"; do docker rm -fv "$id" >/dev/null 2>&1 || true; done; docker network rm "$net" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network create --internal "$net" >/dev/null
start(){ id=$(docker run --pull never -d --network "$net" "$@"); containers=("$id" "${containers[@]}"); }
wait_http(){ local host=$1 port=$2; for i in {1..80}; do if docker exec "$db" pg_isready -U byq_test -d byq_domain_test >/dev/null 2>&1 && docker exec "$api" python -c "import urllib.request; urllib.request.urlopen('http://$host:$port/readyz',timeout=2)" >/dev/null 2>&1; then return; fi; sleep 1; done; return 1; }
start --network-alias postgres --tmpfs /var/lib/postgresql/data:rw,size=512m -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg"; db=$id
for i in {1..60}; do docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break; sleep 1; done
sources=(-v "$root/services/backend/app:/app/app:ro" -v "$root/packages/contracts:/app/packages/contracts:ro" -v "$root/packages/operations:/app/packages/operations:ro")
start --network-alias backend -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@postgres:5432/byq_domain_test -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-browser-authority-token "${sources[@]}" "$backend"; api=$id
wait_http backend 8000
if [[ ${BYQ_BROWSER_ACP:-0} == 1 ]]; then source "$dir/../browser-acp.sh"; fi
start --network-alias runtime-adapter -e BYQ_BROWSER_ACP="${BYQ_BROWSER_ACP:-0}" -v "$dir/runtime_fixture.py:/fixture.py:ro" --entrypoint python "$backend" /fixture.py; runtime=$id
start --network-alias gateway -e BYQ_BACKEND_URL=http://backend:8000 -e BYQ_RUNTIME_ADAPTER_URL=http://runtime-adapter:8400 -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-browser-authority-token \
  -v "$root/services/gateway/app:/app/app:ro" -v "$root/packages/contracts:/app/packages/contracts:ro" -v "$root/packages/operations:/app/packages/operations:ro" "$gateway"; gw=$id
wait_http gateway 8100
docker exec "$api" python -c "from app.user_auth import UserAuthStore; s=UserAuthStore(); s.create_user({'username':'qualification-browser','password':'test-password-123','display_name':'Synthetic Browser','role':'user'},actor_role='admin'); s.close()"
start --network-alias frontend -v "$root/apps/frontend/src:/app/src:ro" -v "$root/apps/frontend/index.html:/app/index.html:ro" -v "$dir/vite.config.mjs:/app/probe.config.mjs:ro" --entrypoint sh "$qa" -ec '/app/node_modules/.bin/vite build --config /app/probe.config.mjs --outDir /tmp/byq-dist && exec /app/node_modules/.bin/vite preview --config /app/probe.config.mjs --outDir /tmp/byq-dist --host 0.0.0.0 --port 5173 --strictPort' ; frontend=$id
for i in {1..180}; do docker exec "$frontend" node -e "fetch('http://localhost:5173').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))" >/dev/null 2>&1 && break; sleep 1; done
browser(){ docker run --pull never --rm --shm-size=512m --network "container:$frontend" -v /usr/share/fonts:/usr/share/fonts:ro -v /etc/fonts:/etc/fonts:ro -v /opt/google/chrome:/opt/google/chrome:ro -v /usr/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu:ro -v "$dir/browser.mjs:/app/probe.mjs:ro" --entrypoint node "$qa" /app/probe.mjs "$@"; }
output=$(browser first) || { docker logs --tail 30 "$gw" >&2; docker logs --tail 20 "$runtime" >&2; exit 1; }
printf '%s\n' "$output"
link=$(printf '%s\n' "$output" | sed -n 's/^SESSION_LINK=//p'); [[ $link == /agent\?session=* ]]
docker restart -t 5 "$gw" >/dev/null
wait_http gateway 8100
browser second "$link" || { docker logs --tail 50 "$gw" >&2; exit 1; }
docker exec "$runtime" python -c "import json,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8400/fixture/observed')); p=[p for s in d.values() for p in s]; assert len(p)==2,p; c=p[1]['conversation_context']; print('CONTEXT',json.dumps(c,ensure_ascii=False)); assert [m['role'] for m in c]==['user','assistant'],c; assert c[0]['content']=='研究对象为合成组合 QX-431，基准日为 20261008。' and c[1]['content']=='记录基准值 387.25，版本 R17。',c; assert p[1]['content']=='继续',p[1]; print('CONTEXT PASS')"
if [[ ${BYQ_BROWSER_ACP:-0} == 1 ]]; then
  for acp in "$old_acp" "$new_acp"; do
    code=$(docker wait "$acp"); docker logs "$acp"; [[ $code == 0 ]]
  done
fi
