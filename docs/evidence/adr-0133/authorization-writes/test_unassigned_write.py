"""An unassigned ACP child must never receive implicit task write authority."""
import pytest

from app.acp_task_access import require_task
from app.agent_research import AgentResearchStore, AgentUnauthorized
from tests.test_agent_research import start


@pytest.mark.parametrize(("role", "action"), [
    ("market_researcher", "byq_research_task_create"),
    ("factor_researcher", "byq_factor_compute"),
    ("strategy_researcher", "byq_strategy_version_create"),
    ("backtest_analyst", "byq_backtest_task_create"),
    ("ml_researcher", "byq_ml_strategy_create"),
])
def test_unassigned_child_has_no_task_write_grant(role, action):
    store = AgentResearchStore()
    try:
        parent = start(store)
        child = start(store, role_id=role, parent_run_id=parent["run_id"],
                      idempotency_key="unassigned-" + role)
        assert store.authorize({"run_id": child["run_id"], "action": action})["authorized"]
        with store._transaction() as conn:
            with pytest.raises(AgentUnauthorized):
                require_task(conn, child["run_id"], "a" * 32, action, {})
    finally:
        store.close()
