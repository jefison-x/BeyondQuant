#!/usr/bin/env bash
# Offline signed backtest intent and real worker recovery. No host ports.
set -euo pipefail
root="$PWD"
pg_image=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
sandbox_image=sha256:eec389debe2e244af124b6f297e9b0d2b41d5d9abb819e614c0c0c9a2fc1a228
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=2g \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg_image")
sandbox=
cleanup(){ [[ -z "$sandbox" ]] || docker rm -fv "$sandbox" >/dev/null 2>&1 || true; docker rm -fv "$db" >/dev/null 2>&1 || true; }
trap cleanup EXIT
for i in {1..60}; do
  docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null
sandbox=$(docker run --pull never -d --network "container:$db" --cap-drop ALL --security-opt no-new-privileges \
  -v "$root/services/signal-sandbox/server.py:/opt/byq-signal-sandbox/server.py:ro" \
  -v "$root/services/signal-sandbox/runner.py:/opt/byq-signal-sandbox/runner.py:ro" \
  -v "$root/packages/contracts/bars_frame.py:/opt/byq-signal-sandbox/bars_frame.py:ro" \
  --entrypoint python "$sandbox_image" -m uvicorn server:app --app-dir /opt/byq-signal-sandbox --host 127.0.0.1 --port 8500)
for i in {1..40}; do
  docker exec "$sandbox" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8500/healthz")' >/dev/null 2>&1 && break
  sleep .5
done
docker run --pull never --rm --network "container:$db" --cap-drop ALL --security-opt no-new-privileges \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 \
  -e BYQ_SIGNAL_SANDBOX_URL=http://127.0.0.1:8500 -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost \
  -v "$root/services/backend/app:/app/app:ro" -v "$root/services/backend/tests:/app/tests:ro" \
  -v "$root/packages:/app/packages:ro" -v "$root/workers:/app/workers:ro" \
  -v "$root/docs/evidence/adr-0133/domain-flows/backtest_auto_probe.py:/seed/probe.py:ro" \
  -v "$root/docs/evidence/adr-0133/a3/complex_seed.py:/seed/complex_seed.py:ro" \
  --entrypoint sh "$backend" -c '
    mkdir -p /tmp/verify
    cp -R /app/tests /tmp/verify/tests
    cp /seed/probe.py /tmp/verify/tests/test_worker_auto.py
    cd /tmp/verify
    exec python -m pytest -q -s -p no:cacheprovider tests/test_worker_auto.py tests/test_backtest_auto.py
  '
