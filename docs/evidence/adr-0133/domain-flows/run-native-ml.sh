#!/usr/bin/env bash
set -euo pipefail
root="$PWD"
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
ml=sha256:57a4724eb27d93ddbdc0bef62b51ff3473ce90ffe431e19ae87587413f63b56c
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=1g \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg")
cleanup(){ docker rm -fv "$db" >/dev/null; }
trap cleanup EXIT
for i in {1..60}; do
  docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null
common=(--network "container:$db" --user 0 --cap-drop ALL --security-opt no-new-privileges
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1
  -v "$root/services/backend/app:/app/app:ro" -v "$root/services/backend/tests:/app/tests:ro"
  -v "$root/packages/contracts:/app/packages/contracts:ro" -v "$root/workers:/app/workers:ro"
  -v "$root/docs/evidence/adr-0133/domain-flows:/probe:ro")
docker run --pull never --rm "${common[@]}" --entrypoint python "$backend" -c \
  'import os; from tests.conftest import _reset_schema; _reset_schema(os.environ["BYQ_DATABASE_URL"])'
docker run --pull never --rm "${common[@]}" --entrypoint python "$ml" /probe/native_ml.py
