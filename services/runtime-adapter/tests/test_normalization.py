import json

import pytest

from app.compat.types import RuntimeObservation, RuntimeToolResult
from app.normalization import NormalizationState, normalize_runtime_observation


def test_batched_tool_results_close_each_exact_activity() -> None:
    state = NormalizationState()

    def project(kind: str, data: dict, sequence: int):
        return normalize_runtime_observation(
            notify(kind, data),
            trace_id="t-1", session_id="s-1", sequence=sequence, state=state,
        )

    started = []
    for index, call_id in enumerate(("first", "second", "third"), 1):
        started.extend(project("tool/call", {"callId": call_id, "name": "byq_market_daily"}, index))
    results = [
        {"type": "tool-result", "toolCallId": call_id, "isError": failed,
         "content": [{"type": "text", "text": json.dumps({"status": status, "private": "not-public"})}]}
        for call_id, failed, status in [
            ("first", False, "ok"), ("second", True, "error"), ("third", False, "outcome_unknown"),
        ]
    ]
    # A hidden control result and malformed/duplicate blocks must not hide
    # later public results or allocate duplicate terminal events.
    project("tool/call", {"callId": "control", "name": "byq_agent_authorize"}, 4)
    results = [
        {"type": "text", "text": "private-not-a-result"},
        {"type": "tool-result", "toolCallId": "", "content": []},
        {"type": "tool-result", "toolCallId": "control", "content": []},
        results[0], results[0], *results[1:],
    ]
    events = project("tool/result", {"message": {"content": results}}, 4)
    assert [item["payload"]["state"] for item in events] == ["completed", "failed", "unknown"]
    assert [item["payload"]["activity_id"] for item in events] == [item["payload"]["activity_id"] for item in started]
    assert [item["sequence"] for item in events] == [4, 5, 6]
    assert state.tool_names == {}
    assert "not-public" not in json.dumps(events)
    assert project("tool/result", {"message": {"content": results}}, 7) == []


@pytest.mark.parametrize("terminal", ["result", "cancelled"])
def test_activity_limit_reserves_closure_for_visible_steps(terminal: str) -> None:
    from app.compat.types import RuntimeObservation
    from app.contracts import MAX_ACTIVITIES_PER_TURN
    from app.normalization import close_public_activities

    state = NormalizationState()
    events = []
    for index in range(MAX_ACTIVITIES_PER_TURN + 5):
        events.extend(normalize_runtime_observation(
            RuntimeObservation(kind="tool.call", root_session=True, call_id=f"call-{index}",
                               tool_name="byq_market_daily"),
            trace_id="t", session_id="s", sequence=len(events) + 1, state=state,
        ))
    if terminal == "result":
        for index in range(MAX_ACTIVITIES_PER_TURN + 5):
            events.extend(normalize_runtime_observation(
                RuntimeObservation(kind="tool.result", root_session=True, call_id=f"call-{index}",
                                   tool_result={"status": "ok"}),
                trace_id="t", session_id="s", sequence=len(events) + 1, state=state,
            ))
    else:
        events.extend(close_public_activities(state, "t", "s", len(events) + 1, "cancelled"))
    activities = [item["payload"] for item in events if item["kind"] == "agent.activity"]
    started = [item["activity_id"] for item in activities if item["state"] == "started"]
    ended = [item["activity_id"] for item in activities if item["state"] != "started"]
    assert started
    assert ended == started
    assert len(activities) <= MAX_ACTIVITIES_PER_TURN
    assert [item["sequence"] for item in events] == list(range(1, len(events) + 1))
    assert close_public_activities(state, "t", "s", len(events) + 1, "failed") == []


def test_next_turn_does_not_forget_a_tool_with_no_result() -> None:
    from app.compat.types import RuntimeObservation

    state = NormalizationState()

    def project(observation, sequence):
        return normalize_runtime_observation(observation, trace_id="t", session_id="s",
                                             sequence=sequence, state=state)

    project(RuntimeObservation(kind="turn.start", root_session=True), 1)
    started = project(RuntimeObservation(kind="tool.call", root_session=True, call_id="lost",
                                       tool_name="byq_market_daily"), 2)
    project(RuntimeObservation(kind="turn.end", root_session=True, terminal_reason="completed"), 3)
    next_turn = project(RuntimeObservation(kind="turn.start", root_session=True), 5)
    assert next_turn[0]["payload"]["activity_id"] == started[0]["payload"]["activity_id"]
    assert next_turn[0]["payload"]["state"] == "unknown"
    assert next_turn[1]["payload"]["state"] == "started"
    assert [item["sequence"] for item in next_turn] == [5, 6]


def notify(event_type: str, data: dict | None = None) -> RuntimeObservation:
    """Build bounded observations directly; ACP wire decoding is tested elsewhere."""
    selected = data or {}
    common = {"session_id": "s-1", "root_session": True}
    if event_type == "turn/start":
        return RuntimeObservation(kind="turn.start", runtime_activity=True, **common)
    if event_type == "turn/end":
        reason = selected.get("reason")
        value = reason.get("kind") if isinstance(reason, dict) else None
        terminal = "completed" if value == "completed" else "cancelled" if value == "aborted" else "failed"
        return RuntimeObservation(kind="turn.end", runtime_activity=True,
                                  terminal_reason=terminal, **common)
    if event_type == "assistant/chunk":
        return RuntimeObservation(kind="private.activity", runtime_activity=False, **common)
    if event_type == "assistant/message":
        message = selected.get("message")
        content = message.get("content") if isinstance(message, dict) else selected.get("content")
        has_tool_call = any(isinstance(block, dict) and block.get("type") == "tool-call"
                            for block in content or [])
        text = "".join(block.get("text", "") for block in content or []
                       if isinstance(block, dict) and block.get("type") == "text"
                       and isinstance(block.get("text"), str)).strip()
        message_id = message.get("id") if isinstance(message, dict) else selected.get("messageId")
        return RuntimeObservation(kind="assistant.message", runtime_activity=True,
                                  answer_text=None if has_tool_call else text or None,
                                  message_id=message_id, **common)
    if event_type == "tool/call":
        call_id, name = selected.get("callId"), selected.get("name")
        valid = isinstance(call_id, str) and bool(call_id) and isinstance(name, str) and bool(name)
        return RuntimeObservation(kind="tool.call" if valid else "ignored",
                                  runtime_activity=valid, call_id=call_id if valid else None,
                                  tool_name=name if valid else None, **common)
    if event_type == "tool/result":
        message = selected.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        results = []
        for block in content or []:
            if not isinstance(block, dict) or block.get("type") != "tool-result":
                continue
            call_id = block.get("toolCallId")
            if not isinstance(call_id, str) or not call_id:
                continue
            result = None
            for item in block.get("content", []):
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    try:
                        candidate = json.loads(item["text"])
                    except ValueError:
                        continue
                    if isinstance(candidate, dict):
                        result = candidate
                        break
            results.append(RuntimeToolResult(call_id, block.get("isError") is True, result))
        if not results:
            return RuntimeObservation(kind="ignored", **common)
        return RuntimeObservation(kind="tool.result", runtime_activity=True,
                                  call_id=results[0].call_id,
                                  tool_failed=results[0].failed, tool_result=results[0].result,
                                  completed_call_ids=tuple(item.call_id for item in results),
                                  tool_results=tuple(results), **common)
    return RuntimeObservation(kind="ignored", **common)


def normalize(notification: RuntimeObservation, state: NormalizationState | None = None):
    return normalize_runtime_observation(
        notification,
        trace_id="t-1",
        session_id="s-1",
        sequence=4,
        state=state,
    )


def test_session_status_is_a_byq_owned_event() -> None:
    events = normalize(
        RuntimeObservation(kind="session.status", session_id="s-1", root_session=True,
                           status="idle")
    )

    assert len(events) == 1
    assert events[0] == {
        "trace_id": "t-1",
        "session_id": "s-1",
        "sequence": 4,
        "timestamp": events[0]["timestamp"],
        "kind": "session.status",
        "source": "dsh",
        "payload": {"status": "idle"},
    }


def test_resumed_runtime_identity_is_correlated_to_the_stable_byq_session() -> None:
    events = normalize_runtime_observation(
        RuntimeObservation(kind="session.status", session_id="s-1-resume-private",
                           root_session=True, status="idle"),
        trace_id="t-1",
        session_id="s-1",
        sequence=5,
    )

    assert events[0]["session_id"] == "s-1"
    assert "resume-private" not in json.dumps(events)


def test_turn_does_not_forward_raw_event_data() -> None:
    events = normalize(notify("turn/end", {"reason": {"kind": "completed"}, "private": "no"}))

    assert events[0]["kind"] == "turn.completed"
    assert events[0]["payload"] == {"reason": "completed"}
    assert "event" not in events[0]


def test_turn_activity_reaches_a_terminal_public_state() -> None:
    state = NormalizationState()
    started = normalize(notify("turn/start", {"turn": 1}), state)
    completed = normalize(notify("turn/end", {"reason": {"kind": "completed"}}), state)

    assert started[0]["payload"]["activity_id"] == completed[0]["payload"]["activity_id"]
    assert started[0]["payload"]["state"] == "started"
    assert completed[0]["payload"]["state"] == "completed"
    assert completed[1]["kind"] == "turn.completed"


def test_dsh_error_turn_is_never_projected_as_completed() -> None:
    state = NormalizationState()
    normalize(notify("turn/start", {"turn": 1}), state)

    failed = normalize(notify("turn/end", {"reason": {"kind": "error"}}), state)

    assert failed[0]["payload"]["state"] == "failed"
    assert failed[1]["kind"] == "turn.completed"
    assert failed[1]["payload"] == {"reason": "failed"}


def test_answer_excludes_reasoning_and_duplicate_messages() -> None:
    state = NormalizationState()
    message = notify(
        "assistant/message",
        {
            "message": {
                "id": "m-1",
                "content": [
                    {"type": "reasoning", "text": "private chain"},
                    {"type": "text", "text": "公开答案"},
                ],
            }
        },
    )
    events = normalize(message, state)

    assert [event["kind"] for event in events] == ["agent.output.delta"]
    assert events[0]["payload"]["delta"] == "公开答案"
    assert normalize(message, state) == []


def test_tool_bearing_assistant_step_is_not_a_public_answer() -> None:
    events = normalize(
        notify(
            "assistant/message",
            {
                "message": {
                    "id": "m-tool",
                    "content": [
                        {
                            "type": "text",
                            "text": "Data retrieved. Now I'll authorize and audit the next call.",
                        },
                        {"type": "tool-call", "name": "byq_agent_authorize", "arguments": {}},
                    ],
                }
            },
        ),
        NormalizationState(),
    )

    assert events == []


def test_final_answer_translates_raw_research_terms_and_preserves_evidence() -> None:
    events = normalize(
        notify(
            "assistant/message",
            {
                "message": {
                    "id": "m-final",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "截至 20260825，coverage.usable=false；600036.SH 的 roe 与 "
                                "debt_to_assets 缺失，近五日收益为 -2.31%。"
                            ),
                        }
                    ],
                }
            },
        ),
        NormalizationState(),
    )

    answer = events[0]["payload"]["delta"]
    assert "coverage.usable" not in answer
    assert "debt_to_assets" not in answer
    assert "当前数据覆盖不足，暂不适合比较" in answer
    assert "资产负债率" in answer
    assert "20260825" in answer
    assert "-2.31%" in answer


def test_unknown_submission_is_not_completed_and_unclosed_steps_are_closed():
    from app.compat.types import RuntimeObservation
    from app.normalization import close_public_activities, normalize_runtime_observation
    state = NormalizationState()
    def project(observation, sequence):
        return normalize_runtime_observation(observation, trace_id="t", session_id="s", sequence=sequence, state=state)
    project(RuntimeObservation(kind="turn.start", root_session=True), 1)
    started = project(RuntimeObservation(kind="tool.call", root_session=True, call_id="call",
                                         tool_name="byq_ml_training_create"), 2)
    result = project(RuntimeObservation(kind="tool.result", root_session=True, call_id="call",
                                        tool_result={"status": "outcome_unknown"}), 3)
    assert result[0]["payload"]["state"] == "unknown"
    assert result[0]["payload"]["activity_id"] == started[0]["payload"]["activity_id"]
    project(RuntimeObservation(kind="tool.call", root_session=True, call_id="accepted",
                               tool_name="byq_ml_training_create"), 4)
    accepted = project(RuntimeObservation(kind="tool.result", root_session=True, call_id="accepted",
                                          tool_result={"status": "ok", "training_run": {"status": "waiting_for_data"}}), 5)
    assert accepted[0]["payload"]["state"] == "waiting"
    project(RuntimeObservation(kind="tool.call", root_session=True, call_id="pending",
                               tool_name="byq_ml_training_create"), 4)
    closures = close_public_activities(state, "t", "s", 5, "cancelled")
    assert len(closures) == 2
    assert all(event["payload"]["state"] == "cancelled" for event in closures)
    assert close_public_activities(state, "t", "s", 7, "failed") == []
    project(RuntimeObservation(kind="turn.start", root_session=True), 8)
    later = project(RuntimeObservation(kind="tool.call", root_session=True, call_id="call",
                                       tool_name="byq_ml_training_create"), 9)
    assert later[0]["payload"]["activity_id"] != started[0]["payload"]["activity_id"]


def test_known_tool_emits_curated_activity_and_proposal_card() -> None:
    state = NormalizationState()
    started = normalize(
        notify(
            "tool/call",
            {"callId": "call-1", "name": "mcp__byq__byq_workflow_card_propose", "arguments": {"secret": "x"}},
        ),
        state,
    )
    result = {
        "service": "beyondquant-mcp",
        "status": "ok",
        "candidate": {
            "kind": "agent.card.strategy_draft",
            "payload": {"title": "策略草稿", "name": "双均线", "summary": "趋势跟随草稿"},
        },
    }
    completed = normalize(
        notify(
            "tool/result",
            {
                "message": {
                    "content": [
                        {
                            "type": "tool-result",
                            "toolCallId": "call-1",
                            "isError": False,
                            "content": [{"type": "text", "text": json.dumps(result)}],
                        }
                    ]
                }
            },
        ),
        state,
    )

    assert started[0]["payload"] == {
        "schema_version": "workflow-activity.v1",
        "activity_id": started[0]["payload"]["activity_id"],
        "phase": "strategy",
        "state": "started",
        "label": "整理工作台建议",
        "agent_label": "小巴协调 Agent",
        "plugin_label": "BeyondQuant MCP",
        "skill_label": "量化研究职责 Skill",
    }
    assert [event["kind"] for event in completed] == [
        "agent.activity",
        "agent.card.strategy_draft",
    ]
    assert completed[1]["payload"]["authority"] == "proposal"


def test_web_fetch_projects_activity_without_page_content() -> None:
    state = NormalizationState()
    started = normalize(
        notify("tool/call", {"callId": "fetch-1", "name": "web_fetch"}),
        state,
    )
    page_result = {
        "url": "https://example.com/article",
        "statusCode": 200,
        "body": {"kind": "html", "content": "PRIVATE_PAGE_TEXT_SENTINEL"},
        "truncated": False,
    }
    completed = normalize(
        notify(
            "tool/result",
            {"message": {"content": [{
                "type": "tool-result",
                "toolCallId": "fetch-1",
                "isError": False,
                "content": [{"type": "text", "text": json.dumps(page_result)}],
            }]}},
        ),
        state,
    )

    assert started[0]["payload"]["label"] == "读取公开网页"
    assert started[0]["payload"]["agent_label"] == "市场研究 Agent"
    assert started[0]["payload"]["plugin_label"] == "网页研究插件"
    assert completed[0]["payload"]["state"] == "completed"
    assert completed[0]["payload"]["label"] == "读取公开网页"
    assert "example.com" not in json.dumps([*started, *completed])
    assert "PRIVATE_PAGE_TEXT_SENTINEL" not in json.dumps([*started, *completed])
    assert "statusCode" not in json.dumps(completed)


def test_domain_tool_result_is_only_an_internal_reference_candidate() -> None:
    state = NormalizationState()
    normalize(
        notify("tool/call", {"callId": "call-2", "name": "byq_backtest_analysis_get"}),
        state,
    )
    events = normalize(
        notify(
            "tool/result",
            {
                "message": {
                    "content": [
                        {
                            "type": "tool-result",
                            "toolCallId": "call-2",
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {"status": "ok", "job": {"job_id": "job-1", "owner": "leak"}}
                                    ),
                                }
                            ],
                        }
                    ]
                }
            },
        ),
        state,
    )

    assert events[1]["kind"] == "agent.card.backtest_context"
    assert events[1]["payload"] == {"job_id": "job-1"}
    assert "owner" not in str(events)


def test_unknown_tool_never_exposes_name_or_arguments() -> None:
    events = normalize(
        notify("tool/call", {"callId": "call-x", "name": "shell", "arguments": {"password": "x"}}),
        NormalizationState(),
    )

    assert events == []


def test_internal_control_activity_is_hidden_but_domain_research_is_public() -> None:
    state = NormalizationState()
    assert normalize(
        notify("tool/call", {"callId": "auth-1", "name": "byq_agent_authorize"}), state
    ) == []
    assert normalize(
        notify("tool/result", {"message": {"content": [{"type": "tool-result", "toolCallId": "auth-1"}]}}),
        state,
    ) == []

    started = normalize(
        notify("tool/call", {"callId": "value-1", "name": "byq_market_valuation"}), state
    )
    completed = normalize(
        notify(
            "tool/result",
            {"message": {"content": [{"type": "tool-result", "toolCallId": "value-1"}]}},
        ),
        state,
    )

    assert started[0]["payload"]["label"] == "读取估值数据"
    assert started[0]["payload"]["agent_label"] == "量化研究 Agent"
    assert started[0]["payload"]["plugin_label"] == "BeyondQuant MCP"
    assert started[0]["payload"]["skill_label"] == "市场研究 Skill"
    assert completed[0]["payload"]["label"] == "读取估值数据"
    assert "capability" not in started[0]["payload"]

    session_started = normalize(
        notify(
            "tool/call",
            {"callId": "session-context-1", "name": "byq_market_session_context"},
        ),
        state,
    )
    assert session_started[0]["payload"]["label"] == "确认交易日与数据截止"
    assert "capability" not in session_started[0]["payload"]


def test_ml_prediction_and_derived_backtest_have_closed_public_activities() -> None:
    state = NormalizationState()
    prediction = normalize(
        notify("tool/call", {"callId": "ml-pred-1", "name": "byq_ml_prediction_create"}),
        state,
    )
    assert prediction[0]["payload"]["phase"] == "strategy"
    assert prediction[0]["payload"]["label"] == "生成样本外预测与冻结信号"
    assert prediction[0]["payload"]["agent_label"] == "模型研究 Agent"
    assert prediction[0]["payload"]["skill_label"] == "模型研究 Skill"
    assert "capability" not in prediction[0]["payload"]

    backtest = normalize(
        notify("tool/call", {"callId": "ml-bt-1", "name": "byq_backtest_task_execute"}),
        state,
    )
    assert backtest[0]["payload"]["phase"] == "backtest"
    assert backtest[0]["payload"]["label"] == "执行回测任务"
    assert "arguments" not in backtest[0]["payload"]


def test_raw_chunks_and_unknown_events_do_not_cross_the_boundary() -> None:
    assert normalize(notify("assistant/chunk", {"text": "private partial"})) == []
    assert normalize(notify("request/context", {"credentials": "private"})) == []
    assert normalize(notify("future/private-event", {"value": "private"})) == []


@pytest.mark.parametrize("code,expected", [
    ("historical_date_required", "历史截止日最晚为昨天"),
    ("unsupported_symbol", "接口不支持该标的类型"),
    ("invalid_screen", "核对筛选条件"),
])
def test_public_market_validation_label_is_allowlisted(code, expected):
    state = NormalizationState()
    args = dict(root_session=True, call_id="read")
    kw = dict(trace_id="t", session_id="s", state=state)
    normalize_runtime_observation(RuntimeObservation(kind="tool.call", **args,
        tool_name="mcp__byq__byq_market_series"), sequence=1, **kw)
    receipt = {"service": "beyondquant-mcp", "status": "error",
               "backend": {"validation": {"code": code}, "guidance": "private text"}}
    event, = normalize_runtime_observation(RuntimeObservation(kind="tool.result", **args,
        tool_failed=True, tool_result=receipt), sequence=2, **kw)
    assert event["payload"]["state"] == "failed" and expected in event["payload"]["label"]
    assert "private text" not in str(event)


@pytest.mark.parametrize("market", ["E", "O"])
def test_public_fund_screen_label_covers_both_markets(market):
    state = NormalizationState()
    args = dict(root_session=True, call_id="fund-screen")
    kw = dict(trace_id="t", session_id="s", state=state)
    normalize_runtime_observation(RuntimeObservation(kind="tool.call", **args,
        tool_name="mcp__byq__byq_market_series"), sequence=1, **kw)
    receipt = {"service": "beyondquant-mcp", "status": "ok", "endpoint": "fund_screen",
               "integrity": {"market": market}}
    event, = normalize_runtime_observation(RuntimeObservation(kind="tool.result", **args,
        tool_result=receipt), sequence=2, **kw)
    assert event["payload"]["label"] == "筛选境内基金"


@pytest.mark.parametrize("tool,fields,expected", [
    ("series", {"endpoint": "fund_screen", "integrity": {"full_scan": True}}, "汇总基金分批筛选结果"),
    ("industry_comparison", {"coverage": {"projection": "endpoints_only"}}, "核对分段行业数据"),
    ("industry_comparison", {"coverage": {"projection": "private input"}}, "查询行业与宽基对照"),
])
def test_long_market_research_labels_use_only_public_operation_names(tool, fields, expected):
    state = NormalizationState()
    args = dict(root_session=True, call_id="research")
    kw = dict(trace_id="t", session_id="s", state=state)
    normalize_runtime_observation(RuntimeObservation(kind="tool.call", **args,
        tool_name="mcp__byq__byq_market_" + tool), sequence=1, **kw)
    receipt = {"service": "beyondquant-mcp", "status": "ok", **fields}
    event, = normalize_runtime_observation(RuntimeObservation(kind="tool.result", **args,
        tool_result=receipt), sequence=2, **kw)
    assert event["payload"]["label"] == expected
    assert "private input" not in str(event)


def _acp_activity(state, call_id, args, text, failed=False, tool="byq_market_industry_comparison"):
    from app.compat.dsh_acp import AcpNotification, DshAcpCompatibility
    updates = [
        {"sessionUpdate": "tool_call", "title": "mcp__byq__"+tool, "rawInput": args},
        {"sessionUpdate": "tool_call_update", "status": "failed" if failed else "completed",
         "content": [{"type": "content", "content": {"type": "text", "text": text}}]},
    ]
    for update in updates:
        event, = normalize_runtime_observation(DshAcpCompatibility.observe(
            AcpNotification("session/update", {"sessionId": "s", "update": {**update, "toolCallId": call_id}}),
            root_session_id="s"), state=state, trace_id="t", session_id="s", sequence=state.activity_count+1)
        assert "secret" not in str(event)
    return event["payload"]


@pytest.mark.parametrize("change", ["none", "date", "turn", "industry", "version", "unknown"])
def test_breadth_correction_requires_same_turn_scope_and_success(change):
    state = NormalizationState()
    args = dict(start_date="2021-12-24", end_date="2026-12-24", mode="breadth")
    error = "Error: Input validation error: Invalid arguments for tool byq_market_industry_comparison: secret"
    first = _acp_activity(state, "a", dict(args, limit=200), error, True)
    assert first["state"] == "failed" and "参数校验未通过" in first["label"]
    if change == "turn":
        state.reset_turn()
    if change == "industry":
        args["industry_code"] = "801780.SI"
    if change == "date":
        args["end_date"] = "2026-12-23"
    if change == "version":
        args["data_version"] = "a"*64
    text = json.dumps({"service": "beyondquant-mcp", "status": "outcome_unknown" if change == "unknown" else "ok",
                       "state": "not_prepared"})
    second = _acp_activity(state, "b", args, text)
    assert ("已自动纠正参数" in second["label"]) == (change == "none")
    third = _acp_activity(state, "c", args, text)
    assert "已自动纠正参数" not in third["label"]


@pytest.mark.parametrize("text", ["secret", "Error: Input validation error: Invalid arguments for tool byq_market_daily: secret"])
def test_unverified_parameter_failure_is_generic(text):
    payload = _acp_activity(NormalizationState(), "a", {}, text, True)
    assert payload["state"] == "failed" and "参数校验" not in payload["label"]


@pytest.mark.parametrize("field,status,expected,label", [
    ("demand", "queued", "waiting", "补数已排队"),
    ("demand", "running", "waiting", "正在补数"),
    ("demand", "syncing", "waiting", "正在补数"),
    ("demand", "cancelled", "cancelled", "补数请求已取消"),
    ("preparation", "research_group_full", "completed", "未创建补数任务"),
    ("demand", "failed", "failed", "补数执行失败"),
])
def test_preparation_activity_separates_admission_and_outcome(field, status, expected, label):
    text = json.dumps({"service": "beyondquant-mcp", "status": "ok",
                       field: {"status": status, "request_id": None, "error": "secret"}})
    tool = "byq_data_demand_get" if status in ("syncing", "cancelled") else "byq_data_demand_create"
    payload = _acp_activity(NormalizationState(), "a", {}, text, tool=tool)
    assert payload["state"] == expected and payload["label"] == label


def test_parallel_aggregate_read_is_not_mistaken_for_a_correction():
    state = NormalizationState()
    tool = "byq_market_industry_comparison"
    def emit(kind, call, **kwargs):
        event, = normalize_runtime_observation(RuntimeObservation(kind=kind, root_session=True, call_id=call,
            tool_name=f"mcp__byq__{tool}", **kwargs), state=state, trace_id="t", session_id="s",
            sequence=state.activity_count+1)
        return event["payload"]
    emit("tool.call", "a", breadth_scope=("scope", True))
    emit("tool.call", "b", breadth_scope=("scope", False))
    emit("tool.result", "a", tool_failed=True, rejected_input_tool=tool)
    result = emit("tool.result", "b", tool_result={"service": "beyondquant-mcp", "status": "ok"})
    assert "自动纠正" not in result["label"]
