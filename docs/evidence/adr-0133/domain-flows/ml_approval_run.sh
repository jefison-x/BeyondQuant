#!/usr/bin/env bash
# Offline contract probe. No model, external network or production configuration.
set -euo pipefail
root="$PWD"
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
gateway=sha256:d5dbc3f62756e7fdcc59832d26271c00ba10f8c77016ad6734f99eb827a42930
ml=sha256:8719a55410092245f8e2e72f619c723af040adf341947b5f0049ac3f5138ebec
db=; api=; worker=
cleanup() {
  for c in "$worker" "$api" "$db"; do
    if [[ $c ]]; then docker rm -fv "$c" >/dev/null 2>&1 || true; fi
  done
}
trap cleanup EXIT
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=1g \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg")
for i in {1..60}; do
  docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null
gateway_token=$(openssl rand -hex 32)
common=(--network "container:$db" --user 0 --cap-drop ALL --security-opt no-new-privileges
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test
  -e BYQ_GATEWAY_SERVICE_TOKEN="$gateway_token" -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1
  -v "$root/services/backend/app:/app/app:ro" -v "$root/services/backend/tests:/app/tests:ro"
  -v "$root/packages:/app/packages:ro" -v "$root/workers:/app/workers:ro"
  -v "$root/docs/evidence/adr-0133/domain-flows:/probe:ro")
api=$(docker run --pull never -d "${common[@]}" --entrypoint python "$backend" \
  -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log)
for i in {1..90}; do
  docker exec "$api" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/openapi.json')" >/dev/null 2>&1 && break
  sleep 1
done
fixture=$(docker exec "$api" python /probe/ml_approval_seed.py)
docker run --pull never --rm --network "container:$db" --user 0 --cap-drop ALL --security-opt no-new-privileges \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 -e BYQ_GATEWAY_SERVICE_TOKEN="$gateway_token" \
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$root/services/gateway/app:/app/app:ro" -v "$root/packages:/app/packages:ro" \
  -v "$root/docs/evidence/adr-0133/domain-flows:/probe:ro" \
  --entrypoint python "$gateway" /probe/ml_approval_gateway.py "$fixture"
worker=$(docker run --pull never -d "${common[@]}" -e BYQ_ML_OBJECT_ROOT=/tmp/byq-ml-objects \
  -e BYQ_ML_POLL_SECONDS=1 -e OMP_NUM_THREADS=1 --entrypoint python "$ml" /app/workers/ml/worker.py)
docker exec "$api" python /probe/ml_approval_contract.py "$fixture" || { docker logs --tail 20 "$worker"; exit 1; }
