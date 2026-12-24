#!/usr/bin/env bash
# Offline business tests with a disposable PostgreSQL instance.
set -euo pipefail
root="$PWD"
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=2g \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg" \
  -c max_wal_size=256MB -c min_wal_size=32MB)
cleanup(){ docker rm -fv "$db" >/dev/null; }
trap cleanup EXIT
for i in {1..60}; do
  docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null
docker run --pull never --rm --network "container:$db" --cap-drop ALL --security-opt no-new-privileges \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
  -e PYTHONPATH=/app -e PYTHONDONTWRITEBYTECODE=1 -e BYQ_VERIFY_SUITE="${1:-business}" \
  -v "$root/services/backend/app:/app/app:ro" -v "$root/services/backend/tests:/app/tests:ro" \
  -v "$root/packages/contracts:/app/packages/contracts:ro" -v "$root/workers:/app/workers:ro" \
  -v "$root/docs/evidence/adr-0133/domain-flows:/probe:ro" \
  --entrypoint sh "$backend" -c '
    mkdir -p /tmp/verify
    cp -R /app/tests /tmp/verify/tests
    cp /probe/test_factor_process.py /tmp/verify/tests/test_factor_process.py
    cd /tmp/verify
    if [ "$BYQ_VERIFY_SUITE" = revoke ]; then
      exec python -m pytest -q -p no:cacheprovider \
        tests/test_continuation_scope.py::test_revocation_refuses_new_domain_admission_without_erasing_request_identity \
        tests/test_data_ready_continuation.py::test_v3_explicit_revoke_blocks_but_natural_expiry_does_not \
        tests/test_research_plan_grant_binding.py tests/test_user_policy.py::test_policy_rule_crud_is_owner_scoped_and_changes_authorization
    fi
    python -m pytest -q -p no:cacheprovider \
      tests/test_factor_process.py tests/test_factor_api.py tests/test_factor_job.py \
      tests/test_strategy_api.py::test_strategy_draft_version_export_and_approval_flow \
      tests/test_strategy_api.py::test_agent_strategy_approval_is_bound_to_exact_resource_and_human_decision \
      tests/test_strategy_version_correction.py \
      tests/test_backtest_api.py::test_backtest_submit_worker_and_get_flow \
      tests/test_backtest_api.py::test_backtest_finalization_fences_cancel_and_expired_claim \
      tests/test_backtest_submission_reconciliation.py tests/test_backtest_task_reconciliation.py \
      tests/test_ml_api.py::test_ml_strategy_version_and_human_approval_are_owner_scoped \
      tests/test_ml_api.py::test_agent_ml_strategy_approval_requires_exact_grant_and_preserves_human_path \
      tests/test_ml_api.py::test_agent_ml_training_requires_exact_action_grant_before_job_creation \
      tests/test_ml_api.py::test_ml_training_requires_separate_human_strategy_approval \
      tests/test_ml_training.py::test_training_run_creates_immutable_feature_and_model_artifacts \
      tests/test_ml_training_process_lifecycle.py tests/test_ml_prediction.py::test_prediction_run_creates_immutable_prediction_and_standard_signal
  '
