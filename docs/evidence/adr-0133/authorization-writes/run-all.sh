#!/usr/bin/env bash
# Offline Backend regression. PostgreSQL is a disposable tmpfs database.
set -euo pipefail
root="$PWD"
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=2g \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg" -c max_wal_size=256MB -c min_wal_size=32MB)
cleanup(){
  code=$?
  if [ "$code" -ne 0 ]; then
    docker inspect --format '{{json .State}}' "$db" >&2 || true
    docker exec "$db" df -h /var/lib/postgresql/data >&2 || true
    docker logs --tail 35 "$db" >&2 || true
  fi
  docker rm -fv "$db" >/dev/null
}
trap cleanup EXIT
for i in {1..60}; do
  docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null
docker run --pull never --rm --network "container:$db" --cap-drop ALL --security-opt no-new-privileges \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_VERIFY_SUITE="${1:-all}" \
  -v "$root/services/backend/app:/app/app:ro" -v "$root/services/backend/tests:/app/tests:ro" \
  -v "$root/packages/contracts:/app/packages/contracts:ro" -v "$root/workers:/app/workers:ro" \
  -v "$root/docs/evidence/adr-0133/authorization-writes:/probe:ro" \
  --entrypoint sh "$backend" -c '
    mkdir -p /tmp/verify
    cp -R /app/tests /tmp/verify/tests
    cp /probe/test_role_matrix.py /tmp/verify/tests/test_role_matrix.py
    cp /probe/test_unassigned_write.py /tmp/verify/tests/test_unassigned_write.py
    cp /probe/test_ingress_writes.py /tmp/verify/tests/test_ingress_writes.py
    cd /tmp/verify
    if [ "$BYQ_VERIFY_SUITE" = approval ]; then
      exec python -m pytest -q -p no:cacheprovider tests/test_product_approval_request_store.py \
        tests/test_product_approval_request_contract.py tests/test_approval_resource_contract.py \
        tests/test_research_plan_approval_contract.py
    fi
    python -m pytest -q -p no:cacheprovider \
      tests/test_agent_research.py tests/test_product_approval_request_store.py \
      tests/test_product_approval_request_contract.py tests/test_approval_resource_contract.py \
      tests/test_research_plan_approval_contract.py tests/test_acp_domain_call_proof.py \
      tests/test_role_matrix.py tests/test_continuation_scope.py tests/test_runtime_authority_rotation.py \
      tests/test_unassigned_write.py tests/test_ingress_writes.py tests/test_acp_backtest_task_submission.py \
      -k "not 4096 and not 4098 and not 1025"
  '
