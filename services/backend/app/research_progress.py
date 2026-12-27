"""Trusted worker progress. Only a live generation can advance the shared repair."""
from contextlib import contextmanager
from contextvars import ContextVar

from .db import execute, fetch_one

_sink = ContextVar("research_progress_sink", default=None)
_guard = ContextVar("research_write_guard", default=None)
UNITS = {"sessions", "segments", "industries", "funds"}


def guard_current(connection):
    """Hold the claim lock through commit, never through provider I/O."""
    guard = _guard.get()
    if guard:
        guard(connection)


def checkpoint(done: int, total: int, unit: str):
    sink = _sink.get()
    if sink is not None:
        if type(done) is not int or type(total) is not int or not 0 <= done <= total or unit not in UNITS:
            raise ValueError("invalid research progress")
        sink(done, total, unit)


@contextmanager
def track_repair(automation, claim):
    from .market_automation import RepairLeaseLost

    def report(done, total, unit):
        updated = automation._execute("""UPDATE market_data_repair_requests SET research_progress=:progress
            WHERE request_id=:id AND status='running' AND NOT stop_requested
            AND repair_generation=:generation AND repair_lease_until>clock_timestamp() RETURNING request_id""",
            {"progress": {"done": done, "total": total, "unit": unit},
             "id": claim["request_id"], "generation": claim["repair_generation"]})
        if not updated:
            raise RepairLeaseLost("inactive research generation")

    token = _sink.set(report)
    fence = _guard.set(lambda connection: automation.guard_repair(connection, claim))
    try:
        yield
    finally:
        _guard.reset(fence)
        _sink.reset(token)


def controllable(scope):
    return (scope.get("asset_type") == "industry" or
            (scope.get("asset_type") == "series" and scope.get("fields") == ["fund_screen"]))


def control(store, demand_id, context, action, revision):
    """Lock the shared repair before changing a single subscription, like operator stop."""

    if (not isinstance(action, str) or action not in {"pause", "resume", "cancel"}
            or type(revision) is not int or revision < 0):
        raise ValueError("invalid research control")
    repair_id = store.preparation_repair(demand_id, context)
    params = dict(id=repair_id, demand=demand_id, owner=context["owner_principal"],
                  workspace=context["workspace_id"], session=context["session_id"])
    with store._transaction() as connection:
        execute(connection, "SET LOCAL lock_timeout = '2s'")
        store._require_conversation(connection, context)
        _change_subscription(connection, params, action, revision)


def cancel_paused_on_delete(connection, conversation):
    # The caller holds the conversation row exclusively. New subscriptions cannot race deletion.
    params = {"owner": conversation["owner_principal"], "workspace": conversation["workspace_id"],
              "session": conversation["runtime_session_id"]}
    pending = execute(connection, """SELECT demand_id,control_revision,repair_request_ids_json->>0 AS repair
        FROM data_demands WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
          AND scope_json->>'kind'='conversation_research' AND status IN ('queued','syncing')
          AND research_paused ORDER BY repair""", params)
    for row in pending:
        _change_subscription(connection, dict(params, demand=row["demand_id"], id=row["repair"]),
                             "cancel", row["control_revision"])


def _change_subscription(connection, params, action, revision):
    from .data_demand import DataDemandConflict
    from .market_automation import CONVERSATION_REPAIR_ACTOR

    repair = fetch_one(connection, """SELECT * FROM market_data_repair_requests
        WHERE request_id=:id FOR UPDATE""", params)
    row = fetch_one(connection, """SELECT * FROM data_demands WHERE demand_id=:demand
        AND owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
        AND repair_request_ids_json->>0=:id AND scope_json->>'kind'='conversation_research'
        FOR UPDATE""", params)
    if (not row or not repair or not controllable(row["scope_json"])
            or row["status"] not in {"queued", "syncing"} or repair["stop_requested"]
            or row["control_revision"] != revision
            or action == "resume" and not row["research_paused"]
            or action == "pause" and row["research_paused"]):
        raise DataDemandConflict("任务状态已变化，请刷新后再操作。")
    cancel = action == "cancel"
    execute(connection, """UPDATE data_demands SET research_paused=:paused,
        control_revision=control_revision+1, updated_at=now(),
        status=CASE WHEN :cancel THEN 'cancelled' ELSE status END,
        error_code=CASE WHEN :cancel THEN 'subscription_cancelled' ELSE error_code END,
        completed_at=CASE WHEN :cancel THEN now() ELSE completed_at END
        WHERE demand_id=:demand""", {**params, "cancel": cancel, "paused": action == "pause"})
    if cancel:
        execute(connection, """UPDATE research_data_continuations SET status='cancelled',
            reason='data_preparation_cancelled',updated_at=now() WHERE demand_id=:demand
            AND status='waiting' AND dispatch_root_id IS NULL""", params)
    if repair["requested_by"] != CONVERSATION_REPAIR_ACTOR or repair["status"] not in {"queued", "running"}:
        return
    consumers = fetch_one(connection, """SELECT count(*) AS remaining,
        count(*) FILTER (WHERE NOT research_paused) AS active FROM data_demands
        WHERE repair_request_ids_json->>0=:id AND status IN ('queued','syncing')""", params)
    if consumers["active"]:
        execute(connection, """UPDATE market_data_repair_requests SET research_hold=false
            WHERE request_id=:id""", params)
    else:
        # Fence the old worker before allowing resume. Already verified segments remain reusable.
        execute(connection, """UPDATE market_data_repair_requests SET
            repair_generation=repair_generation+1,repair_lease_until=NULL,claimed_at=NULL,
            research_hold=NOT :abandoned, stop_requested=:abandoned,
            status=CASE WHEN :abandoned THEN 'failed' ELSE 'queued' END,
            error_message=CASE WHEN :abandoned THEN 'subscription_cancelled' ELSE NULL END,
            completed_at=CASE WHEN :abandoned THEN now() ELSE NULL END WHERE request_id=:id""",
            {**params, "abandoned": not consumers["remaining"]})
