"""ADR-0138 keeps generic history requests bound to the verified projection."""

import pytest

from app.agent_research import AgentUnauthorized, ROLE_CATALOG
from app.domain_call_admission import _require_research_continuation_arguments as authorize
from app.research_data_continuation import ResearchDataContinuationStore as Continuation


TOOL = "byq_market_series"
VERSION = "a" * 64
QUERY = {"symbols": ["510300.SH"], "fields": ["fund_daily"],
         "start_date": "20250303", "end_date": "20250305"}
SCOPE = {"kind": "conversation_research", "asset_type": "series", "capability_id": "market_series",
         "use_case": "research", **QUERY}
READ = {"symbol": "510300.SH", "endpoint": "fund_daily", "start_date": "20250303",
        "end_date": "20250305", "data_version": VERSION}


def test_series_read_does_not_expand_other_roles_or_grants():
    assert [role.role_id for role in ROLE_CATALOG if TOOL in role.allowed_tools] == ["quant_orchestrator"]
    grant = {"run_id": "agent_run_" + "b" * 32, "action": TOOL,
             "resource_type": "market_data", "resource_id": "510300.SH"}
    for tool, args in (("byq_agent_authorize", grant), ("byq_agent_audit", {**grant, "outcome": "success"})):
        authorize(SCOPE, tool, args, data_version=VERSION)
        for delta in ({"resource_id": None}, {"resource_id": "510500.SH"}, {"resource_type": "other"},
                      {"action": "byq_market_daily"}):
            with pytest.raises(AgentUnauthorized):
                authorize(SCOPE, tool, {**args, **delta}, data_version=VERSION)


def test_series_read_pins_symbol_endpoint_dates_and_version():
    authorize(SCOPE, TOOL, READ, data_version=VERSION)
    authorize(SCOPE, TOOL, {**READ, "offset": 100}, data_version=VERSION)
    authorize(SCOPE, TOOL, {**READ, "offset": 10000}, data_version=VERSION)
    for bad_offset in (True, -1, "100", 1.0, None):
        with pytest.raises(AgentUnauthorized):
            authorize(SCOPE, TOOL, {**READ, "offset": bad_offset}, data_version=VERSION)
    for delta in ({"endpoint": "fund_share"}, {"symbol": "510500.SH"}, {"start_date": "20250302"},
                  {"end_date": "20250306"}, {"data_version": "d" * 64}, {"fields": []}):
        with pytest.raises(AgentUnauthorized):
            authorize(SCOPE, TOOL, {**READ, **delta}, data_version=VERSION)
    for tool in ("byq_data_demand_create", "byq_market_daily", "byq_market_fund_research"):
        with pytest.raises(AgentUnauthorized):
            authorize(SCOPE, tool, READ, data_version=VERSION)
    with pytest.raises(AgentUnauthorized):
        authorize(SCOPE, TOOL, READ)


def test_series_continuation_revalidates_original_requirement(monkeypatch):
    from app.market_series import series_scope

    scope, requirement = series_scope(QUERY)
    row = {"scope_json": {"kind": "conversation_research", **scope}, "requirements_json": [requirement]}

    from app.market_series import _hash, _query
    query = _query(requirement)
    rows = [{"ts_code": "510300.SH", "trade_date": "20250305", "close": 1.1}]
    version = _hash({**query, "rows": rows})

    def frozen(connection, sql, params):
        assert params == {**query, "version": version}
        return {"rows_json": rows, "data_version": version}

    monkeypatch.setattr("app.data_center.fetch_one", frozen)

    def assess(item):
        return Continuation._assess_ready(item, None, connection=object(), series_version=version)

    assert assess(row) == version
    assert assess({**row, "ready_input_sha256": VERSION}) is None
    for delta in ({"symbol": "510500.SH"}, {"endpoint": "fund_share"}, {"requirement_sha256": "b" * 64}):
        assert assess({**row, "requirements_json": [{**requirement, **delta}]}) is None
    rows[0]["close"] = 2.0
    assert assess(row) is None
    prompt = Continuation._instruction(row["scope_json"], VERSION, continuation_id="rdcontinuation_" + "1" * 32)
    assert TOOL in prompt and VERSION in prompt and "510300.SH" in prompt and "fund_daily" in prompt
    assert "byq_market_daily" not in prompt and len(prompt.encode()) <= 4096


def test_series_foreground_grant_and_durable_version(byq_test_engine):
    from uuid import uuid4

    from app.agent_research import AgentConflict, AgentForbidden, AgentResearchStore
    from tests.test_acp_domain_call_proof import (
        _authorize_tool, _bind, _context, _observe_tool, _open_root, _scope, _settle_tool,
    )

    ctx = _context("market-series")
    store = AgentResearchStore()
    try:
        ctx["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
        root, identity = _open_root(store, ctx, f"acp-root-{uuid4().hex}", str(uuid4()))
        _bind(store, ctx, identity)
        trusted = _scope(ctx, root)
        caller = {key: identity[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id",
            "native_agent_session_id", "native_parent_session_id", "origin", "depth")}
        args = {"run_id": identity["agent_run_id"], "action": TOOL,
                "resource_type": "market_data", "resource_id": READ["symbol"]}
        grant = _observe_tool(store, ctx, identity, "byq_agent_authorize", args)
        assert _authorize_tool(store, ctx, identity, grant, args)["authorization"]["decision"] == "allowed"
        _settle_tool(store, ctx, identity, grant)
        read = _observe_tool(store, ctx, identity, TOOL, READ)
        read_context = {"mcp_request_id": read["mcp_request_id"], "trusted_scope": trusted,
                "trusted_identity": caller, "tool_name": TOOL}
        with pytest.raises(AgentForbidden):
            store.require_acp_market_read_authorization(**read_context, fund_symbol="510500.SH")
        assert store.require_acp_market_read_authorization(**read_context, fund_symbol=READ["symbol"])["status"] == "ok"
        payload = {"schema_version": "byq-acp-tool-ingress-settle.v1", **caller, "outcome": "settled",
                   **{key: read[key] for key in ("tool_name", "mcp_request_id", "sequence", "event_sha256")}}
        with pytest.raises(ValueError):
            store.settle_acp_tool_ingress({**payload, "fund_data_version": VERSION}, trusted_scope=trusted)
        result = store.settle_acp_tool_ingress({**payload, "series_data_version": VERSION}, trusted_scope=trusted)
        assert result["series_data_version"] == VERSION
        with pytest.raises(AgentConflict):
            store.settle_acp_tool_ingress({**payload, "series_data_version": "b" * 64}, trusted_scope=trusted)
    finally:
        store.close()


def test_cold_series_refresh_uses_new_key_and_preserves_previous_receipt(byq_test_engine):
    from app.conversation_catalog import ConversationCatalogStore
    from app.data_demand import DataDemandStore
    from app.market_automation import MarketAutomationStore
    from app.market_series import MarketSeriesStore, series_scope
    from tests.test_data_demand import _context

    context = _context("user")
    catalog, store, automation = ConversationCatalogStore(), DataDemandStore(), MarketAutomationStore()
    series = MarketSeriesStore()
    try:
        catalog.create(context["owner_principal"], context["session_id"], context["trace_id"])
        scope, requirement = series_scope(QUERY)

        def submit(key):
            return store.submit_conversation_preparation(
                context=context, scope=scope, requirement=requirement, automation_store=automation,
                idempotency_key=key,
            )

        class Readiness:
            def assess(self, req, *, projection_scope):
                return series.assess(req, projection_scope)

        def refresh():
            return store.refresh(first["demand_id"], trusted_owner=context["owner_principal"],
                                 trusted_workspace=context["workspace_id"], trusted_session=context["session_id"],
                                 readiness_store=Readiness(), automation_store=automation)

        first, created = submit("first-series")
        assert created and not submit("concurrent-series")[1]
        repair = automation.claim_data_repair()
        automation.complete_data_repair(repair["request_id"], error="series_empty", expected_generation=repair["repair_generation"])
        assert refresh()["status"] == "failed"
        assert not submit("first-series")[1] and not submit("concurrent-series")[1]
        second, created = submit("new-series")
        assert created and second["demand_id"] != first["demand_id"]
        assert automation.claim_data_repair()["attempt"] == 2
        assert refresh()["status"] == "failed"
    finally:
        for service in (catalog, store, automation, series):
            service.close()


def test_single_quarter_screen_frozen_universe_and_version():
    scope = {**SCOPE, "symbols": ["ALL"], "fields": ["income"], "start_date": "20241231", "end_date": "20241231"}
    args = {"symbol": "ALL", "endpoint": "income", "start_date": "20241231", "end_date": "20241231",
            "data_version": VERSION, "screen": {"field": "revenue", "min": 0, "limit": 3}}
    authorize(scope, TOOL, args, data_version=VERSION)
    for delta in ({"symbol": "600519.SH"}, {"data_version": "b"*64}, {"endpoint": "cashflow"},
                  {"screen": {"field": "token"}}, {"end_date": "20250331"}):
        with pytest.raises(AgentUnauthorized):
            authorize(scope, TOOL, {**args, **delta}, data_version=VERSION)


def test_catalog_discovery_does_not_replace_or_expand_pinned_reads():
    action = "byq_market_data_capabilities"
    grant = {"run_id": "agent_run_" + "b" * 32, "action": action,
             "resource_type": "market_data", "resource_id": "catalog"}
    authorize(SCOPE, "byq_agent_authorize", grant, data_version=VERSION)
    authorize(SCOPE, action, {"catalog": {"dataset": "funds"}}, data_version=VERSION)
    for tool, args in [
        ("byq_agent_authorize", {**grant, "resource_id": "other"}),
        ("byq_agent_audit", {**grant, "outcome": "success"}),
        (action, {}), (action, {"catalog": {"dataset": "credentials"}}),
        (action, {"catalog": {"dataset": "stocks", "offset": 3}}),
        (TOOL, {**READ, "data_version": "b" * 64}),
    ]:
        with pytest.raises(AgentUnauthorized):
            authorize(SCOPE, tool, args, data_version=VERSION)
