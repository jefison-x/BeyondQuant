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
