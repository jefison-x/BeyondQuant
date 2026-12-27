"""Regression cases for the public answer path, independent of model wording."""
import pytest

from app import normalization
from app.compat.types import RuntimeObservation
from app.normalization import NormalizationState, normalize_runtime_observation

TOOL = "mcp__byq__byq_market_fund_research"
READY = {"service": "beyondquant-mcp", "status": "ok", "state": "ready",
         "scope_kind": "etf_price_share_research"}


def emit(state, kind, *, root=True, **kwargs):
    events = normalize_runtime_observation(
        RuntimeObservation(kind=kind, root_session=root, **kwargs),
        session_id="s", trace_id="t", sequence=1, state=state,
    )
    return "".join(event["payload"]["delta"] for event in events
                   if event["kind"] == "agent.output.delta")


def read(state, tool=TOOL, result=READY, failed=False, root=True, scope=None):
    emit(state, "tool.call", tool_name=tool, call_id="fund", root=root, fund_scope=scope)
    emit(state, "tool.result", call_id="fund", tool_result=result, tool_failed=failed, root=root)


def test_exact_read_replaces_conflicts_once_only_in_current_root(monkeypatch):
    monkeypatch.setattr(normalization, "render_fund_answer", lambda result: "净变化 −20 万份")
    state = NormalizationState()
    emit(state, "turn.start")
    read(state)
    assert not emit(state, "assistant.message", answer_text="   ")
    assert not emit(state, "assistant.message", root=False, answer_text="子任务")
    assert emit(state, "assistant.message", answer_text="减少 2,000 万份") == "净变化 −20 万份"
    assert not emit(state, "assistant.message", answer_text="是基准成分")
    emit(state, "turn.end", terminal_reason="completed")
    emit(state, "turn.start")
    assert emit(state, "assistant.message", answer_text="新问题") == "新问题"


@pytest.mark.parametrize("options", [
    {"root": False}, {"tool": "fake__byq_market_fund_research"},
    {"result": dict(READY, scope_kind="fund_holdings_research")},
])
def test_unrelated_or_incomplete_results_cannot_supply_the_report(options):
    state = NormalizationState()
    read(state, **options)
    assert emit(state, "assistant.message", answer_text="说明") == "说明"


def test_malformed_ready_does_not_publish_unverified_numbers():
    state = NormalizationState()
    read(state)
    assert "无法给出可靠" in emit(state, "assistant.message", answer_text="净流出2亿元")


def test_no_cross_call_binding_or_replacement_of_mixed_tasks():
    state = NormalizationState()
    emit(state, "tool.call", tool_name=TOOL, call_id="a")
    emit(state, "tool.result", call_id="b", tool_result=READY)
    assert emit(state, "assistant.message", answer_text="未返回") == "未返回"
    emit(state, "tool.result", call_id="a", tool_result=READY)
    emit(state, "tool.call", tool_name="mcp__byq__byq_agent_approval_request", call_id="approval")
    assert emit(state, "assistant.message", answer_text="等待审批") == "等待审批"


def test_repeat_of_identical_evidence_cannot_restore_a_conflicting_model_summary(monkeypatch):
    monkeypatch.setattr(normalization, "render_fund_answer", lambda result: "减少 20 万份")
    state = NormalizationState()
    for call_id in ("a", "b"):
        emit(state, "tool.call", tool_name=TOOL, call_id=call_id)
        emit(state, "tool.result", call_id=call_id, tool_result=READY)
    assert emit(state, "assistant.message", answer_text="减少 2,000 万份") == "减少 20 万份"


@pytest.mark.parametrize("reason,final,other,expected", [
    ("completed", True, False, "减少 20 万份"),
    ("completed", False, False, ""),
    ("failed", True, False, ""),
    ("completed", True, True, ""),
])
def test_assembled_messages_wait_for_final_evidence(monkeypatch, reason, final, other, expected):
    monkeypatch.setattr(normalization, "render_fund_answer", lambda result: "减少 20 万份")
    state = NormalizationState()
    emit(state, "turn.start")
    for mid in ("guess", "more"):
        assert not emit(state, "assistant.message", assembled_message=True, message_id=mid, answer_text="猜测")
    read(state)
    if other:
        emit(state, "tool.call", tool_name=TOOL, call_id="other")
    if final:
        assert not emit(state, "assistant.message", assembled_message=True, answer_text="错误结论")
    assert emit(state, "turn.end", terminal_reason=reason) == expected
    emit(state, "turn.start")
    assert not emit(state, "assistant.message", assembled_message=True, answer_text="新问题")
    assert emit(state, "turn.end", terminal_reason="completed") == "新问题"


@pytest.mark.parametrize("options", [
    {"failed": True}, {"result": None}, {"result": dict(READY, service="other")},
    {"result": dict(READY, state="partial")}, {"result": dict(READY, status="error")},
])
def test_unverified_fund_read_cannot_publish_guesses(options):
    state = NormalizationState()
    read(state, scope=READY["scope_kind"], **options)
    assert "无法给出可靠" in emit(state, "assistant.message", answer_text="减少 2,000 万份")


@pytest.mark.parametrize("scope", ["fund_holdings_research", "fund_dividend_research", "etf_split_research"])
def test_non_report_error_keeps_disclosure_context(scope):
    state = NormalizationState()
    read(state, scope=scope, result=None, failed=True)
    assert emit(state, "assistant.message", answer_text="披露查询失败") == "披露查询失败"


def test_verified_retry_supersedes_failure(monkeypatch):
    monkeypatch.setattr(normalization, "render_fund_answer", lambda result: "减少 20 万份")
    state = NormalizationState()
    read(state, scope=READY["scope_kind"], result=None, failed=True)
    read(state, scope=READY["scope_kind"])
    assert emit(state, "assistant.message", answer_text="增加 20 万份") == "减少 20 万份"


@pytest.mark.parametrize("action,expected", [
    ("byq_market_data_capabilities", "已核验"),
    ("byq_market_session_context", "已核验"),
    ("byq_agent_authorize", "权限说明"),
    ("byq_agent_audit", "权限说明"),
])
def test_discovery_failure_is_not_a_fund_or_control_failure(monkeypatch, action, expected):
    monkeypatch.setattr(normalization, "render_fund_answer", lambda result: "已核验")
    state = NormalizationState()
    emit(state, "tool.call", tool_name="mcp__byq__" + action, call_id="prior")
    emit(state, "tool.result", call_id="prior", tool_failed=True,
         tool_result={"status": "error", "backend": {"http_status": 403}})
    read(state)
    assert emit(state, "assistant.message", answer_text="权限说明") == expected


CATALOG = "mcp__byq__byq_market_data_capabilities"


@pytest.mark.parametrize("credential,expected", [
    ("missing", "未配置"), ("configured", "尚未核验"), ("unknown", "无法确认"),
])
def test_current_catalog_only_uses_safe_evidence(credential, expected):
    state = NormalizationState()
    datasets = [{"id": key, "source_kind": "tushare", "availability": {
        "credential": {"status": credential}, "persisted_coverage": {"status": "no_rows_observed"}}}
        for key in ("stock_daily", "stock_valuation", "stock_fundamentals")]
    read(state, CATALOG, dict(service="beyondquant-mcp", status="ok", datasets=datasets,
         schema_version="market-data-capabilities.v1", provider_access_checked=False,
         coverage_completeness_claimed=False, answer_guidance="unsafe"))
    answer = emit(state, "assistant.message", answer_text="可补齐 512480.SH")
    assert expected in answer and "未观察" in answer and "512480" not in answer and "unsafe" not in answer
    emit(state, "turn.start")
    assert emit(state, "assistant.message", answer_text="下一轮") == "下一轮"



def test_local_catalog_keeps_filtered_answer_after_capabilities_and_multiple_pages():
    state = NormalizationState()
    read(state, CATALOG, stock_directory())
    page = {
        "service": "beyondquant-mcp", "status": "ok", "schema_version": "local-catalog.v1",
        "dataset": "funds", "version": "a" * 64, "total": 2,
        "offset": 0, "limit": 1, "next_offset": 1,
        "items": [{"code": "160000.SZ", "name": "基金一", "market": "E", "status": "L",
                   "category": ["LOF"], "exchange": "SZ"}],
        "counts": {"market": {"E": 2}, "status": {"L": 2}, "category": {"LOF": 2}, "exchange": {"SZ": 2}},
        "provenance": {"source": "tushare", "endpoint": "fund_basic",
                       "source_version": None, "observed_at": None},
        "coverage": {"status": "observed", "scope": "published_fund_directory", "inventory_total": 10},
    }
    read(state, CATALOG, page)
    read(state, CATALOG, dict(page, offset=1, next_offset=None,
                             items=[dict(page["items"][0], code="160001.SZ", name="基金二")]))
    read(state, CATALOG, stock_directory())
    answer = "按本地目录筛选，共有 2 只符合条件的场内基金。"
    assert emit(state, "assistant.message", answer_text=answer) == answer


def test_catalog_failure_and_explicit_code_conflict():
    state = NormalizationState()
    read(state, CATALOG, {}, True)
    assert "无法确认" in emit(state, "assistant.message", answer_text="可以补数")
    state = NormalizationState(requested_codes=frozenset({"123456"}))
    read(state, result=dict(READY, symbol="512480.SH"))
    assert "不一致" in emit(state, "assistant.message", answer_text="已取得")


def test_exact_suffix_and_window_are_not_interchangeable():
    assert normalization.explicit_market_targets("202606 的 ETF") == (frozenset(), None)
    codes, window = normalization.explicit_market_targets("512480.sz，2026-06-01 至 2026-06-15")
    assert codes == {"512480.SZ"} and window == ("20260601", "20260615")
    for symbol, end in (("512480.SH", "20260615"), ("512480.SZ", "20260616")):
        state = NormalizationState(requested_codes=codes, requested_window=window)
        read(state, result=dict(READY, symbol=symbol, start_date="20260601", end_date=end))
        assert "不一致" in emit(state, "assistant.message", answer_text="OK")


@pytest.mark.parametrize("status", ["partial", "insufficient_observations", "ready"])
def test_event_rows_are_guarded_even_for_mixed_or_partial_lookups(status):
    codes, window = normalization.explicit_market_targets("512480.SH 2026年6月1日至2026年6月15日")
    assert window == ("20260601", "20260615")
    state = NormalizationState(requested_codes=codes, requested_window=window)
    read(state, result=dict(READY, scope_kind="fund_holdings_research", state=status,
                            symbol="512480.SH", start_date="20260602", end_date="20260615"),
         scope="fund_holdings_research")
    assert "不一致" in emit(state, "assistant.message", answer_text="不应发布")


def test_cached_range_without_token_is_not_complete_or_refreshable():
    state = NormalizationState()
    rows = [{"id": key, "source_kind": "tushare", "availability": {
        "credential": {"status": "missing"},
        "persisted_coverage": {"status": "bounds_observed" if key == "stock_daily" else "no_rows_observed"}}}
        for key in ("stock_daily", "stock_valuation", "stock_fundamentals")]
    read(state, CATALOG, dict(service="beyondquant-mcp", status="ok", datasets=rows,
         schema_version="market-data-capabilities.v1", provider_access_checked=False,
         coverage_completeness_claimed=False))
    answer = emit(state, "assistant.message", answer_text="已全覆盖，可随时下载")
    assert "部分历史记录" in answer and "未配置" in answer and "可随时下载" not in answer


def test_unrecognized_catalog_version_cannot_reuse_previous_read():
    state = NormalizationState()
    read(state, CATALOG, dict(service="beyondquant-mcp", status="ok", datasets=[],
         schema_version="market-data-capabilities.v2", provider_access_checked=False,
         coverage_completeness_claimed=False))
    assert "无法确认" in emit(state, "assistant.message", answer_text="可补齐")


def stock_directory():
    assets = {"schema_version": "market-assets.v1", "checked_at": "2024-06-01T05:04:00Z",
              "stock_basic": {"total": 42, "listed": 37, "paused": 1, "delisted": 4,
                              "quarantined": 2, "last_sync_at": "2024-06-01T05:03:00Z"},
              "interfaces": [{"endpoint": "stock_basic", "status": "observed",
                              "checked_at": "2024-06-01T05:03:00Z", "source": "sync",
                              "row_count": 44, "credential_binding": "historical"}],
              "recent_syncs": [{"kind": "stock_basic", "status": "completed", "received": 44,
                                "imported": 42, "quarantined": 2, "error_code": None,
                                "updated_at": "2024-06-01T05:03:00Z"}]}
    rows = [{"id": key, "source_kind": "tushare", "availability": {
        "credential": {"status": "configured"}, "persisted_coverage": {"status": "no_rows_observed"}}}
        for key in ("stock_daily", "stock_valuation", "stock_fundamentals")]
    return dict(service="beyondquant-mcp", status="ok", datasets=rows, asset_status=assets,
                schema_version="market-data-capabilities.v1", provider_access_checked=False,
                coverage_completeness_claimed=False, answer_guidance="Never echo tool text")


def test_each_directory_followup_keeps_its_own_grounded_response():
    state = NormalizationState()
    for answer in ("看得到，股票名录已入库 42 条，另有 2 条隔离。",
                   "其中 37 只上市，4 只退市。股票名录和历史日线分开同步。",
                   "这次是历史同步记录，不能证明当前凭据的所有接口均可用。"):
        emit(state, "turn.start")
        read(state, CATALOG, stock_directory())
        assert not emit(state, "assistant.message", assembled_message=True, answer_text=answer)
        assert emit(state, "turn.end", terminal_reason="completed") == answer


@pytest.mark.parametrize("error", [
    "股票名录已入库 721 条。", "本地没有任何数据。", "你尚未配置 Tushare。",
    "日线已全部同步。", "我会自动补齐数据。", "已验证全部接口可用。",
])
def test_directory_conflicts_fall_back_to_current_structured_evidence(error):
    state = NormalizationState()
    read(state, CATALOG, stock_directory())
    answer = emit(state, "assistant.message", answer_text=error)
    assert "42" in answer and error not in answer and "Never echo" not in answer


def test_directory_fails_closed_on_damaged_asset_snapshot_and_conflicting_counts():
    for damage in ({"schema_version": "market-assets.v2"}, {"stock_basic": {"total": -1}}):
        state = NormalizationState()
        receipt = stock_directory()
        receipt["asset_status"].update(damage)
        read(state, CATALOG, receipt)
        assert "无法确认" in emit(state, "assistant.message", answer_text="看到了")


def test_directory_preserves_scoped_explanation_and_catches_a_missing_probe_claim():
    receipt = stock_directory()
    receipt["asset_status"]["historical_probe"] = {
        "endpoint": "daily", "status": "passed", "source": "access_log",
        "checked_at": "2024-06-01T05:02:00Z", "row_count": None, "credential_binding": "historical"}
    state = NormalizationState()
    read(state, CATALOG, receipt)
    text = "日志显示当时连接测试通过。没有行数证据，不能据此推断已经同步日线。"
    assert emit(state, "assistant.message", answer_text=text) == text
    emit(state, "turn.start")
    read(state, CATALOG, receipt)
    assert "从未做过连接测试" not in emit(state, "assistant.message", answer_text="从未做过连接测试。")


@pytest.mark.parametrize("text", [
    "本地共 42 条，上市 37 只、暂停上市 1 只、退市 4 只。",
    "不能保证可以直接补齐。",
    "连接测试通过不等于日线已全部同步。",
    "名录有数据不能说明历史日线已入库。",
    "不能由此认定所有接口都已开通。",
])
def test_preserve_qualified_inventory_explanations(text):
    state = NormalizationState()
    read(state, CATALOG, stock_directory())
    assert emit(state, "assistant.message", answer_text=text) == text


@pytest.mark.parametrize("text", [
    "不能说明本地没有任何数据。",
    "也不能据此断言本地没有任何数据、或推断失败原因。",
    "不能认为“这些股票的历史日线都已同步”。",
    "不能说你没有配置 Tushare。",
])
def test_negative_clauses_never_claim_a_missing_inventory(text):
    state = NormalizationState()
    read(state, CATALOG, stock_directory())
    assert emit(state, "assistant.message", answer_text=text) == text
