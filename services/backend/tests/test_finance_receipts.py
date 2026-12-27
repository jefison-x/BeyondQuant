"""ADR-0150. Exercise the receipt join against isolated PostgreSQL projections."""
from functools import partial

from app.db import execute
from app.research_calculations import CalculationStore


def test_finance_comparison_requires_consistent_receipt(byq_test_engine):
    version = "a" * 64
    scope = dict(root="current", owner="owner", actor="agent", workspace="workspace",
                 session="session", trace="trace")
    query = dict(symbol="600000.SH", endpoint="income", start_date="20240101", end_date="20241231")
    with byq_test_engine.begin() as conn:
        store = object.__new__(CalculationStore)
        store._execute = sql = partial(execute, conn)
        # Only the columns used by the join, without touching the actual audit ledger.
        sql("""CREATE TEMP TABLE research_series_inputs(
            observation text, root_id text, endpoint text, symbol text, start_date text, end_date text,
            version text, metric text, PRIMARY KEY(root_id, observation)) ON COMMIT DROP""")
        sql("""CREATE TEMP TABLE agent_acp_tool_ingress_observations(
            root_run_id text, mcp_request_id text, agent_run_id text, tool_name text, event_sha256 text,
            arguments_sha256 text, owner_principal text, workspace_id text, actor_principal text,
            session_id text, trace_id text, origin text, depth int, status text,
            settlement_json jsonb, created_at timestamptz) ON COMMIT DROP""")
        sql("""CREATE TEMP TABLE agent_audit(run_id text, action text, detail_json jsonb, outcome text)
            ON COMMIT DROP""")
        sql("""CREATE TEMP TABLE research_data_continuations(source_root_id text, conversation_id text,
            dispatch_root_id text, status text, ready_input_sha256 text) ON COMMIT DROP""")
        sql("""INSERT INTO research_data_continuations VALUES
            ('source','chat','current','bound',NULL), ('source','chat','prior','succeeded',:v)""", {"v": version})
        store.remember(dict(scope, root="prior"), "obs", dict(query, endpoint="cashflow"),
                       dict(state="ready", data_version=version))
        sql("""INSERT INTO agent_acp_tool_ingress_observations VALUES
            ('prior','obs','run','byq_market_series','event','args','owner','workspace','agent',
             'session','trace','root',0,'settled',:receipt,now())""", {"receipt": {"outcome": "settled"}})
        ordinary = dict(query, compare_version=version)
        assert store.previous(scope, ordinary, False) is None
        sql("""INSERT INTO agent_audit VALUES ('run','byq_market_series',:audit,'success')""",
            {"audit": {"acp_verified_read": dict(mcp_request_id="obs", event_sha256="event", arguments_sha256="args")}})
        # Only unpinned ordinary reads can legitimately omit the settlement version.
        assert store.previous(scope, ordinary, False)["version"] == version
        assert store.previous(scope, query, True) is None
        for digest in (None, "b" * 64, version):
            sql("UPDATE agent_acp_tool_ingress_observations SET settlement_json=:receipt",
                {"receipt": dict(outcome="settled", series_data_version=digest)})
            for sealed, args in ((True, query), (False, ordinary)):
                assert bool(store.previous(scope, args, sealed)) == (digest == version)
        for sealed, args in ((True, query), (False, ordinary)):
            assert store.previous(dict(scope, workspace="other"), args, sealed) is None
            assert store.previous(scope, dict(args, start_date="20240102"), sealed) is None
        sql("UPDATE research_data_continuations SET source_root_id='unrelated' WHERE dispatch_root_id='prior'")
        assert store.previous(scope, query, True) is None
        # A warm financial read in the very same source turn is usable only
        # after successful settlement with the exact digest.
        sql("UPDATE research_data_continuations SET source_root_id='prior' WHERE dispatch_root_id='current'")
        assert store.previous(scope, query, True)["version"] == version
        assert not store.previous(scope, dict(query, endpoint="daily"), True)
        assert not store.previous(scope, dict(query, symbol="000333.SZ"), True)
        sql("UPDATE agent_acp_tool_ingress_observations SET settlement_json=:r", {"r": dict(outcome="settled")})
        assert not store.previous(scope, query, True)
