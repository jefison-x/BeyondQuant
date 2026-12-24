#!/usr/bin/env bash
# Isolated PostgreSQL, no network access, no image pulls.
set -euo pipefail
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg")
trap 'docker rm -fv "$db" >/dev/null' EXIT
for i in {1..40}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null; then break; fi
  sleep 1
done
docker run --pull never --rm --network "container:$db" \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_MCP_BACKEND_PROOF_TOKEN=isolated-proof-token-2026-research-only \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
  -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/services/backend/tests:/app/tests:ro" \
  -v "$PWD/packages/contracts:/app/packages/contracts:ro" -v "$PWD/workers:/app/workers:ro" \
  "$backend" python -m pytest -q -p no:cacheprovider \
  tests/test_a3_pending_restart.py tests/test_a3_pending_authority.py tests/test_session_replacement.py
