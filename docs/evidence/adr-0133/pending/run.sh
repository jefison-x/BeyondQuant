#!/usr/bin/env bash
# Run from the worktree root. All containers are offline and disposable.
set -euo pipefail
pg=sha256:a0aa83bb6b608d6d3471e79745b6be0fd25f09d1ae6a2ad87bb4b0074816ffbf
backend=sha256:ec1f6504218b50dc029b206fe87dc89113f26fd4f9ed13b997ac4e8b9b6e12d0
gateway=sha256:648a2af73992c909a5494af643347c3399ff992ba2ad86f2b6ec4c37c1ec2eb5
db=$(docker run --pull never -d --network none --tmpfs /var/lib/postgresql/data:rw,size=512m \
  -e POSTGRES_USER=byq_test -e POSTGRES_PASSWORD=probe -e POSTGRES_DB=byq_domain_test "$pg")
trap 'docker rm -fv "$db" >/dev/null' EXIT
for i in {1..40}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U byq_test -d byq_domain_test >/dev/null; then break; fi
  sleep 1
done
if [[ ${1:-} == revocation ]]; then
  echo 'PostgreSQL-backed revoked permissions and late task completion'
  docker run --pull never --rm --network "container:$db" \
    -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
    -e BYQ_MCP_BACKEND_PROOF_TOKEN=isolated-proof-token-2026-research-only \
    -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
    -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/services/backend/tests:/app/tests:ro" \
    -v "$PWD/packages/contracts:/app/packages/contracts:ro" -v "$PWD/workers:/app/workers:ro" "$backend" \
    python -m pytest -q -p no:cacheprovider \
    tests/test_research_continuation.py::test_permission_persists_without_enabling_execution_or_refreshing_expiry \
    tests/test_research_continuation.py::test_expired_permission_cannot_be_refreshed_and_wrong_revoke_version_is_rejected \
    tests/test_research_handoff.py::test_durable_receipt_controls_queue_state_and_revocation \
    tests/test_research_handoff.py::test_cancelled_task_wins_over_late_active_conversation \
    tests/test_research_handoff.py::test_orphaned_running_task_waits_for_event_and_survives_restart \
    tests/test_data_demand.py::test_task_bound_data_import_cancel_is_scoped_idempotent_and_fences_worker \
    tests/test_data_demand.py::test_data_import_worker_completion_wins_over_concurrent_cancel
  exit
fi
echo 'PostgreSQL-backed authority and ACP fencing'
docker run --pull never --rm --network "container:$db" \
  -e BYQ_DATABASE_URL=postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test \
  -e BYQ_MCP_BACKEND_PROOF_TOKEN=isolated-proof-token-2026-research-only \
  -e BYQ_RUNTIME_AUTHORITY_TOKEN=isolated-runtime-token-2026-research-only \
  -v "$PWD/services/backend/app:/app/app:ro" -v "$PWD/services/backend/tests:/app/tests:ro" \
  -v "$PWD/packages/contracts:/app/packages/contracts:ro" -v "$PWD/workers:/app/workers:ro" "$backend" \
  python -m pytest -q -p no:cacheprovider \
  tests/test_runtime_authority_rotation.py::test_rotation_serializes_new_claims_and_keeps_inflight_claim_unknown \
  tests/test_runtime_authority_rotation.py::test_same_root_transfer_is_exact_idempotent_and_preserves_unknown_call_receipts \
  tests/test_runtime_authority_rotation.py::test_same_root_transfer_fails_closed_for_unbound_registration_and_wrong_scope \
  tests/test_acp_domain_call_proof.py::test_acp_same_root_transfer_rebinds_native_identity_but_preserves_unknown_claim \
  tests/test_acp_domain_call_proof.py::test_acp_transfer_rejects_pending_or_unknown_tool_dispatch \
  tests/test_acp_domain_call_proof.py::test_acp_close_fences_pending_and_unknown_ingress_then_freezes_settled_cursor \
  tests/test_acp_domain_call_proof.py::test_completed_roots_rebind_one_native_session_without_admitting_late_old_calls \
  tests/test_acp_domain_call_proof.py::test_acp_abort_before_observe_leaves_tombstone_and_fences_late_observe \
  tests/test_acp_domain_call_proof.py::test_acp_abort_commit_first_rejects_late_observe_and_exact_retry_survives_close \
  tests/test_data_demand.py::test_conversation_preparation_watches_only_exact_acp_ingress
echo 'Gateway recovery and no-replay tests'
docker run --pull never --rm --network none --tmpfs /tmp:rw,mode=1777 \
  -e BYQ_WORKFLOW_TRACE_ROOT=/tmp/workflow-traces \
  -v "$PWD/services/gateway/app:/app/app:ro" -v "$PWD/services/gateway/tests:/app/tests:ro" \
  -v "$PWD/packages/contracts:/app/packages/contracts:ro" -v "$PWD/packages/operations:/app/packages/operations:ro" \
  "$gateway" python -m pytest -q -p no:cacheprovider \
  tests/test_business_recovery.py tests/test_task_continuation_delivery.py \
  tests/test_runtime_recovery.py tests/test_product_agent.py \
  -k 'unknown_original_prompt or known_continuation_charge or unknown_never_resubmits or unclassified_error_preserves_unknown or revoked_intent or eligible_missing_runtime or restarted_gateway_attaches or v3_cancel_poller_restart or restore_transfers_exact_backend or settled_acp_recovery_requires or missing_runtime_replaces_exact_latest or late_data_answer_stays'
