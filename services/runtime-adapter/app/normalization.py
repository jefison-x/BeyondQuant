"""Convert private DSH notifications into bounded BYQ-owned projections."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from typing import Any

from .answer_integrity import FINANCIAL_ENDPOINTS, Report, checked_answer, report_receipt
from .quantitative_answer import OTHER_READS, lifecycle_receipt, quantitative_answer, quantitative_receipt
from .compat.types import RuntimeObservation
from .contracts import (
    MAX_ACTIVITIES_PER_TURN,
    MAX_ANSWER_FRAGMENT_BYTES,
    MAX_CARDS_PER_TURN,
    WORKFLOW_ACTIVITY_VERSION,
    WORKFLOW_ANSWER_VERSION,
    WORKFLOW_CARD_VERSION,
    WorkflowTraceEvent,
    make_workflow_trace_event,
    project_public_answer_text,
    render_fund_answer,
    inventory_answer,
    UNCONFIRMED,
    validate_workflow_trace_event,
)


_CAPABILITIES: dict[str, tuple[str, str]] = {
    "byq_product_help_query": ("review", "查询产品使用说明"),
    "byq_delegate_market_research": ("select", "开展市场研究"),
    "byq_delegate_factor_research": ("strategy", "开展因子研究"),
    "byq_delegate_strategy_research": ("strategy", "开展策略研究"),
    "byq_delegate_backtest_analysis": ("backtest", "分析回测证据"),
    "byq_delegate_ml_research": ("strategy", "开展模型研究"),
    "byq_workflow_card_propose": ("strategy", "整理工作台建议"),
    "byq_backtest_submit": ("backtest", "提交回测"),
    "byq_backtest_run": ("backtest", "运行回测"),
    "byq_backtest_get": ("backtest", "读取回测状态"),
    "byq_backtest_analysis_get": ("backtest", "读取回测分析证据"),
    "byq_backtest_cancel": ("backtest", "取消回测"),
    "byq_backtest_task_prepare": ("backtest", "准备回测任务"),
    "byq_backtest_task_create": ("backtest", "创建回测任务"),
    "byq_backtest_task_get": ("backtest", "跟踪回测任务"),
    "byq_backtest_task_execute": ("backtest", "执行回测任务"),
    "byq_backtest_task_cancel": ("backtest", "取消回测任务"),
    "byq_ml_capabilities": ("strategy", "查询模型能力"),
    "byq_ml_workspace_get": ("strategy", "定位模型研究对象"),
    "byq_ml_strategy_create": ("strategy", "创建模型研究策略"),
    "byq_ml_training_create": ("strategy", "创建模型训练任务"),
    "byq_ml_training_get": ("review", "跟踪模型训练任务"),
    "byq_ml_training_cancel": ("review", "取消模型训练任务"),
    "byq_ml_prediction_create": ("strategy", "生成样本外预测与冻结信号"),
    "byq_ml_prediction_get": ("review", "跟踪模型预测任务"),
    "byq_agent_approval_request": ("review", "发起审批"),
    "byq_agent_approval_get": ("review", "读取审批状态"),
    "byq_agent_approval_decide": ("review", "记录审批决定"),
    "byq_data_demand_create": ("select", "申请补数"),
    "byq_data_demand_get": ("select", "核对补数状态"),
    "byq_data_demand_cancel": ("select", "申请停止补数"),
    "byq_market_daily": ("select", "读取市场数据"),
    "byq_market_index_daily": ("select", "读取指数历史行情"),
    "byq_market_session_context": ("select", "确认交易日与数据截止"),
    "byq_market_data_capabilities": ("select", "查询数据能力目录"),
    "byq_market_industry_comparison": ("select", "查询行业与宽基对照"),
    "byq_market_series": ("select", "查询市场历史序列"),
    "byq_market_macro_releases": ("select", "查询宏观历史发布"),
    "byq_market_fund_research": ("select", "查询基金与 ETF"),
    "byq_market_valuation": ("select", "读取估值数据"),
    "byq_market_fundamentals": ("select", "读取基本面数据"),
    "byq_web_evidence_create": ("select", "保存网页研究来源"),
    "web_search": ("select", "检索公开网页"),
    "web_fetch": ("select", "读取公开网页"),
    "byq_pool_list": ("select", "读取股票池"),
    "byq_pool_get": ("select", "读取股票池详情"),
    "byq_pool_history": ("select", "读取股票池历史"),
    "byq_pool_create": ("select", "创建股票池"),
    "byq_index_pool_catalog": ("select", "核查指数成分就绪状态"),
    "byq_index_pool_create": ("select", "提交指数股票池创建"),
    "byq_index_pool_status": ("select", "查询指数股票池生成进度"),
    "byq_pool_snapshot_replace": ("select", "更新股票池快照"),
    "byq_pool_lifecycle": ("select", "更新股票池状态"),
    "byq_strategy_draft_save": ("strategy", "保存策略草稿"),
    "byq_strategy_draft_delete": ("strategy", "归档策略草稿"),
    "byq_strategy_validate": ("strategy", "校验策略"),
    "byq_strategy_version_create": ("strategy", "创建策略版本"),
    "byq_strategy_approve": ("review", "审批策略"),
    "byq_strategy_export": ("strategy", "导出策略"),
    "byq_signal_snapshot_get": ("strategy", "读取信号快照"),
    "byq_research_get": ("strategy", "读取研究对象"),
    "byq_research_task_create": ("strategy", "保存研究计划"),
    "byq_research_transition": ("strategy", "推进研究状态"),
    "byq_artifact_create": ("strategy", "保存研究结论"),
    "byq_experiment_create": ("strategy", "记录研究验证"),
    "byq_factor_compute": ("strategy", "计算因子"),
    "byq_experiment_compare": ("review", "比较实验"),
    "byq_paper_account_get": ("review", "读取模拟账户"),
    "byq_paper_account_list": ("review", "读取模拟账户列表"),
    "byq_paper_order_get": ("review", "读取模拟订单"),
    "byq_paper_snapshot_list": ("review", "读取模拟快照"),
    "byq_agent_roles": ("tool", "读取 Agent 角色"),
    "byq_agent_run_start": ("tool", "启动 Agent 运行"),
    "byq_agent_authorize": ("review", "检查动作授权"),
    "byq_agent_audit": ("review", "记录 Agent 审计"),
    "byq_agent_audit_get": ("review", "读取 Agent 审计"),
    "byq_learning_run_start": ("strategy", "启动学习运行"),
    "byq_learning_run_get": ("review", "读取学习运行"),
    "byq_learning_run_review": ("review", "审阅学习运行"),
    "byq_learning_iteration_list": ("review", "读取学习迭代"),
    "byq_learning_iteration_record": ("strategy", "记录学习迭代"),
    "byq_evaluation_signal_create": ("strategy", "创建评估信号"),
    "byq_evaluation_signal_get": ("review", "读取评估信号"),
    "byq_lesson_propose": ("strategy", "提出研究经验"),
    "byq_lesson_get": ("review", "读取研究经验"),
    "byq_lesson_review": ("review", "审阅研究经验"),
}
_INTERNAL_CONTROL_CAPABILITIES = frozenset(
    {
        "byq_agent_context",
        "byq_agent_roles",
        "byq_agent_run_start",
        "byq_agent_authorize",
        "byq_agent_audit",
        "byq_agent_audit_get",
    }
)
_BACKTEST_TOOLS = frozenset(name for name in _CAPABILITIES if name.startswith("byq_backtest_"))
_APPROVAL_TOOLS = frozenset(name for name in _CAPABILITIES if name.startswith("byq_agent_approval_"))
_REPORT_SCOPES = ("fund_nav_research", "etf_price_share_research")
_UNVERIFIED = "本次基金数据不完整或未能核对一致，暂时无法给出可靠的区间结论。"
_FUND_READ = "mcp__byq__byq_market_fund_research"
_FUND_CONTEXT = _INTERNAL_CONTROL_CAPABILITIES | {"byq_market_session_context", "byq_market_data_capabilities"}


def explicit_market_targets(prompt: str) -> tuple[frozenset[str], tuple[str, str] | None]:
    """Extract only unambiguous code tokens and a directly stated date interval."""
    codes = frozenset(
        code.upper() for code in re.findall(
            r"(?<![0-9A-Za-z])([0-9]{6}(?:\.(?:SH|SZ|OF|BJ))?)(?![0-9A-Za-z])", prompt, re.I)
        if not re.fullmatch(r"(?:19|20)[0-9]{2}(?:0[1-9]|1[012])", code)
    )
    day = r"([0-9]{4}(?:[0-9]{4}|[-年/][0-9]{1,2}[-月/][0-9]{1,2}日?))"
    ranges = re.findall(r"(?<![0-9])" + day + r"\s*(?:至|到|~|～|—|-)\s*" + day + r"(?![0-9])", prompt)
    if len(ranges) != 1:
        return codes, None
    def canonical(value: str) -> str:
        parts = re.findall(r"[0-9]+", value)
        return "".join(part.zfill(2) for part in parts)

    start, end = ranges[0]
    return codes, (canonical(start), canonical(end))


@dataclass(frozen=True, slots=True)
class _CatalogEvidence:
    """Retain only bounded facts, never free-form tool text or previous answers."""

    fallback: str = UNCONFIRMED
    credential: str = "unknown"
    total: int | None = None
    listed: int | None = None
    paused: int | None = None
    delisted: int | None = None
    quarantined: int | None = None
    no_daily: bool = False
    historical_probe: bool = False

    def project(self, text: str) -> str:
        # Most answers need no rewriting. Only veto high-confidence conflicts
        # against this exact read or promises a metadata-only read cannot prove.
        if self.fallback == UNCONFIRMED:
            return UNCONFIRMED
        plain = re.sub(r"[\s*`_]", "", text).lower()
        def asserted(pattern: str) -> bool:
            # A limitation such as "不能证明日线已同步" is not an assertion of coverage.
            for match in re.finditer(pattern, plain):
                prefix = plain[max(0, match.start() - 24):match.start()]
                if not re.search(r"(?:不等于|并非|不是|不代表|不能|不表示|不可|无法|不足以|尚未|没有证据)"
                                 r"(?:据此|由此|直接|就|确定|断言|认定|推论|得出|结论|认为|判断|这些|已经|证明|说明|保证|推断|推定|确认|表明|意味着|说|所有|历史|股票|已|会|能|的|：|“|你)*$", prefix):
                    return True
            return False

        if asserted(r"(?<![不未无])(?:已全覆盖|可随时下载|可(?:以)?(?:直接)?补齐|"
                     r"(?:我会|系统会|平台会|会按该范围)自动(?:生成|下载|补|拉取)|"
                     r"已(?:核实|验证|开通)全部接口|所有接口(?:权限)?(?:均|都)?已(?:开通|验证|核验))"):
            return self.fallback
        if self.credential == "configured" and asserted(
                r"(?<!此前)(?<!之前)(?<!原来)(?:尚未|没有|未)配置tushare|tushare(?:凭据|密钥|token|key)?(?:尚未|未)配置"):
            return self.fallback
        if self.credential != "configured" and asserted(
                r"已配置tushare|tushare(?:凭据|密钥|token|key)?已(?:配置|验证|通过)"):
            return self.fallback
        if self.total and asserted(
                r"(?:本地|数据中心)(?:目前|尚)?(?:没有任何数据|完全为空)|"
                r"(?:股票名录|股票基础信息|股票列表)(?:仍|尚)?(?:为空|未同步|没有记录)"):
            return self.fallback
        if self.no_daily and asserted(r"(?:日线|日行情)(?:数据)?(?:都)?已(?:全部)?(?:入库|同步|落库)"):
            return self.fallback
        if self.historical_probe and asserted(r"(?:没有|从未|未)做过连接测试|未见连接测试记录"):
            return self.fallback
        for label, observed in (
            (r"(?:股票名录|股票基础信息|股票列表)(?:已入库|共计|共|合计|总计|总数)?", self.total),
            (r"(?<![退暂停])上市(?:股票)?", self.listed),
            (r"暂停上市(?:股票)?", self.paused),
            (r"退市(?:股票)?", self.delisted),
            (r"隔离", self.quarantined),
        ):
            if observed is not None:
                for count in re.findall(label + r"[:：为]?([0-9][0-9,]{0,15})(?:只|条|家)", plain):
                    if int(count.replace(",", "")) != observed:
                        return self.fallback
        return text


def _catalog_evidence(result: dict[str, Any]) -> _CatalogEvidence:
    datasets = result.get("datasets")
    assets = result.get("asset_status")
    if assets is not None and (not isinstance(assets, dict) or assets.get("schema_version") != "market-assets.v1"):
        return _CatalogEvidence()
    summary = inventory_answer(datasets, assets)
    if not isinstance(datasets, list) or summary == UNCONFIRMED:
        return _CatalogEvidence()
    daily = next((item for item in datasets if isinstance(item, dict) and item.get("id") == "stock_daily"), {})
    status = daily.get("availability")
    stock = (assets or {}).get("stock_basic", {})
    if not isinstance(status, dict) or not isinstance(stock, dict):
        return _CatalogEvidence()
    credential, coverage = status.get("credential"), status.get("persisted_coverage")
    if not isinstance(credential, dict) or not isinstance(coverage, dict):
        return _CatalogEvidence()
    counts = {field: stock.get(field) for field in ("total", "listed", "paused", "delisted", "quarantined")}
    if any(value is not None and (type(value) is not int or value < 0) for value in counts.values()):
        return _CatalogEvidence()
    binding = credential.get("status")
    return _CatalogEvidence(summary, binding if binding in ("missing", "configured") else "unknown", **counts,
                            no_daily=coverage.get("status") == "no_rows_observed",
                            historical_probe=isinstance((assets or {}).get("historical_probe"), dict))


@dataclass(slots=True)
class NormalizationState:
    """Per-session correlation state; counters reset at each DSH turn."""

    tool_names: dict[str, str] = field(default_factory=dict)
    breadth_calls: dict[str, tuple[str, bool]] = field(default_factory=dict, repr=False)
    rejected_scope: str | None = field(default=None, repr=False)
    seen_messages: set[str] = field(default_factory=set)
    activity_count: int = 0
    visible_activity_ids: set[str] = field(default_factory=set)
    open_activity_ids: set[str] = field(default_factory=set)
    card_count: int = 0
    activity_truncated: bool = False
    card_truncated: bool = False
    turn_activity_id: str | None = None
    activity_scope: str = ""

    pending_answer: RuntimeObservation | None = field(default=None, repr=False)

    # A single, root-owned, read-only fund report. Never cache raw tool data.
    fund_calls: dict[str, str | None] = field(default_factory=dict, repr=False)
    report_scope: str | None = None
    fund_report: str | None = field(default=None, repr=False)
    fund_report_sent: bool = False
    mixed_research: bool = False
    series_calls: set[str] = field(default_factory=set, repr=False)
    industry_calls: set[str] = field(default_factory=set, repr=False)
    other_reads: dict[str, str] = field(default_factory=dict, repr=False)
    projections: list[str] = field(default_factory=list, repr=False)
    projection_overflow: bool = False
    market_computation: bool = False
    typed_attempt: bool = False
    lifecycle_counts: list[str] = field(default_factory=list, repr=False)
    reports: list[Report] = field(default_factory=list, repr=False)
    financial_read: bool = False
    catalog_calls: set[str] = field(default_factory=set)
    catalog_evidence: _CatalogEvidence | None = field(default=None, repr=False)
    requested_codes: frozenset[str] = frozenset()
    requested_window: tuple[str, str] | None = None
    target_conflict: bool = False

    def clear_answer_state(self) -> None:
        self.pending_answer = None
        self.fund_calls.clear()
        self.catalog_calls.clear()
        self.series_calls.clear()
        self.industry_calls.clear()
        self.other_reads.clear()
        self.projections.clear()
        self.projection_overflow = False
        self.market_computation = False
        self.typed_attempt = False
        self.lifecycle_counts.clear()
        self.reports.clear()
        self.financial_read = False
        self.catalog_evidence = None
        self.target_conflict = False
        self.requested_window = None
        self.requested_codes = frozenset()
        self.report_scope = None
        self.fund_report = None
        self.fund_report_sent = False
        self.mixed_research = False

    def reset_turn(self) -> None:
        self.clear_answer_state()
        self.tool_names.clear()
        self.breadth_calls.clear()
        self.rejected_scope = None
        self.seen_messages.clear()
        self.activity_count = 0
        self.visible_activity_ids.clear()
        self.open_activity_ids.clear()
        self.card_count = 0
        self.activity_truncated = False
        self.card_truncated = False
        self.turn_activity_id = None
        self.activity_scope = ""


def normalize_runtime_observation(
    observation: RuntimeObservation,
    *,
    trace_id: str,
    session_id: str,
    sequence: int,
    state: NormalizationState | None = None,
) -> list[WorkflowTraceEvent]:
    """Project a bounded internal observation into BYQ-owned public events."""

    current = state or NormalizationState()
    if not observation.root_session:
        return []
    if observation.kind == "session.status" and observation.status is not None:
        return [_event(trace_id, session_id, sequence, "session.status", "dsh", {"status": observation.status})]
    if observation.kind == "turn.start":
        events = close_public_activities(current, trace_id, session_id, sequence, "unknown")
        sequence += len(events)
        current.reset_turn()
        current.turn_activity_id = _stable_id("activity", trace_id, str(sequence), "turn")
        current.activity_scope = str(sequence)
        events.extend(_bounded_activity(
            current,
            trace_id,
            session_id,
            sequence,
            activity_id=current.turn_activity_id,
            phase="understand",
            activity_state="started",
            label="理解请求",
        ))
        return events
    if observation.kind == "turn.end":
        safe_reason = observation.terminal_reason or "failed"
        events: list[WorkflowTraceEvent] = []
        if current.turn_activity_id is not None:
            events.extend(
                _bounded_activity(
                    current,
                    trace_id,
                    session_id,
                    sequence,
                    activity_id=current.turn_activity_id,
                    phase="understand",
                    activity_state="completed" if safe_reason == "completed" else "failed",
                    label="理解请求",
                )
            )
        if safe_reason == "completed" and current.pending_answer and not current.fund_calls:
            events.extend(_answer_events(
                current, current.pending_answer, trace_id, session_id, sequence + len(events),
            ))
        current.clear_answer_state()
        events.append(
            _event(
                trace_id,
                session_id,
                sequence + len(events),
                "turn.completed",
                "dsh",
                {"reason": safe_reason},
            )
        )
        current.turn_activity_id = None
        return events
    if observation.kind == "assistant.message":
        # ACP can emit several complete messages before calling a tool.
        # Keep only its final post-tool answer for durable public history.
        if observation.assembled_message and state is not None:
            if (observation.answer_text or "").strip():
                current.pending_answer = observation
            return []
        return _answer_events(current, observation, trace_id, session_id, sequence)
    if observation.kind == "tool.call":
        current.pending_answer = None
        return _tool_call_events(current, observation, trace_id, session_id, sequence)
    if observation.kind == "tool.result":
        if observation.tool_results:
            events = []
            for result in observation.tool_results:
                events.extend(_tool_result_events(
                    current,
                    replace(observation, call_id=result.call_id, tool_failed=result.failed,
                            tool_result=result.result, tool_results=()),
                    trace_id, session_id, sequence + len(events),
                ))
            return events
        return _tool_result_events(current, observation, trace_id, session_id, sequence)
    return []


def close_public_activities(state: NormalizationState, trace_id: str, session_id: str,
                            sequence: int, outcome: str) -> list[WorkflowTraceEvent]:
    """Close only public runtime steps, never independently running domain jobs."""
    events = []
    pending = []
    if state.turn_activity_id is not None:
        pending.append((state.turn_activity_id, "understand", "理解请求"))
    for call_id, capability in state.tool_names.items():
        if capability in _INTERNAL_CONTROL_CAPABILITIES:
            continue
        phase, label = _CAPABILITIES.get(capability, ("tool", "受控能力"))
        pending.append((_tool_activity_id(state, trace_id, call_id), phase, label))
    state.tool_names.clear()
    state.clear_answer_state()
    state.turn_activity_id = None
    for identity, phase, label in pending:
        events.extend(_bounded_activity(
            state, trace_id, session_id, sequence + len(events),
            activity_id=identity, phase=phase, activity_state=outcome, label=label,
        ))
    return events


def _tool_activity_id(state: NormalizationState, trace_id: str, call_id: str) -> str:
    return (_stable_id("activity", trace_id, state.activity_scope, call_id) if state.activity_scope
            else _stable_id("activity", trace_id, call_id))


def _answer_events(
    state: NormalizationState,
    observation: RuntimeObservation,
    trace_id: str,
    session_id: str,
    sequence: int,
) -> list[WorkflowTraceEvent]:
    message_id = observation.message_id
    if message_id is not None:
        if message_id in state.seen_messages:
            return []
        state.seen_messages.add(message_id)
    text = observation.answer_text or ""
    if not text:
        return []
    report = state.fund_report
    if state.target_conflict:
        report = "基金返回的标的或日期与本次要求不一致，无法据此回答，请核对标的和日期。"
    elif report is None and not state.mixed_research and not state.fund_calls:
        if state.catalog_calls:
            report = UNCONFIRMED
        elif state.catalog_evidence is not None:
            report = state.catalog_evidence.project(text)
    if report is not None and (state.target_conflict or not state.mixed_research):
        # A read alone must never manufacture an answer for an empty turn.
        if not text.strip() or state.fund_report_sent:
            return []
        text = report
        state.fund_report_sent = True
    if not state.target_conflict and (report is None or state.mixed_research):
        tables = state.projections + state.lifecycle_counts
        text = quantitative_answer(text, tables, state.projection_overflow,
                                   require_receipt=state.market_computation or state.typed_attempt)
    text = checked_answer(text, state.reports, financial_read=state.financial_read)
    text = project_public_answer_text(text)
    fragments = _split_utf8(text, MAX_ANSWER_FRAGMENT_BYTES)
    return [
        _event(
            trace_id,
            session_id,
            sequence + index,
            "agent.output.delta",
            "runtime-adapter",
            {
                "schema_version": WORKFLOW_ANSWER_VERSION,
                "channel": "answer",
                "delta": fragment,
                "truncated": False,
            },
        )
        for index, fragment in enumerate(fragments)
    ]


def _tool_call_events(
    state: NormalizationState,
    observation: RuntimeObservation,
    trace_id: str,
    session_id: str,
    sequence: int,
) -> list[WorkflowTraceEvent]:
    call_id = observation.call_id
    name = observation.tool_name
    if not isinstance(call_id, str) or not call_id:
        return []
    capability = _canonical_capability(name)
    # Match the exact MCP namespace, not a similarly named plugin. Do not
    # overwrite answers that also cover trades, other research or approvals.
    state.series_calls.discard(call_id)
    state.industry_calls.discard(call_id)
    state.other_reads.pop(call_id, None)
    if capability in OTHER_READS and name == f"mcp__byq__{capability}":
        state.other_reads[call_id] = capability
        state.mixed_research = True
    elif name == "mcp__byq__byq_market_industry_comparison":
        state.industry_calls.add(call_id)
        state.mixed_research = True
    elif name == "mcp__byq__byq_market_series":
        state.series_calls.add(call_id)
        state.mixed_research = True
    elif name == "mcp__byq__byq_market_data_capabilities":
        state.catalog_calls.add(call_id)
    elif name == _FUND_READ:
        if observation.fund_scope is not None and observation.fund_scope not in _REPORT_SCOPES:
            state.mixed_research = True
        else:
            state.fund_calls[call_id] = observation.fund_scope
    elif capability not in _FUND_CONTEXT and name != "skill":
        state.mixed_research = True
    if capability:
        state.tool_names[call_id] = capability
    # Correlate at dispatch, never by the arrival order of parallel results.
    if observation.breadth_scope:
        scope, paged = observation.breadth_scope
        if paged or scope == state.rejected_scope:
            state.breadth_calls[call_id] = observation.breadth_scope
        if not paged and scope == state.rejected_scope:
            state.rejected_scope = None
    if capability is None or capability in _INTERNAL_CONTROL_CAPABILITIES:
        return []
    phase, label = _CAPABILITIES.get(capability or "", ("tool", "调用受控能力"))
    return _bounded_activity(
        state,
        trace_id,
        session_id,
        sequence,
        activity_id=_tool_activity_id(state, trace_id, call_id),
        phase=phase,
        activity_state="started",
        label=label,
        **_execution_context(capability),
    )


def _tool_result_events(
    state: NormalizationState,
    observation: RuntimeObservation,
    trace_id: str,
    session_id: str,
    sequence: int,
) -> list[WorkflowTraceEvent]:
    call_id = observation.call_id
    if not isinstance(call_id, str):
        return []
    capability = state.tool_names.pop(call_id, None)
    breadth_scope = state.breadth_calls.pop(call_id, None)
    other_read = state.other_reads.pop(call_id, None)
    if ((other_read and other_read == capability)
            or (call_id in state.industry_calls and capability == "byq_market_industry_comparison")
            or (call_id in state.series_calls and capability == "byq_market_series")):
        state.industry_calls.discard(call_id)
        result = observation.tool_result
        if (observation.tool_failed or not isinstance(result, dict) or result.get("state") != "ready"
                or "analysis" in result):
            state.typed_attempt = True
        projection = None if observation.tool_failed else quantitative_receipt(capability, result)
        if projection and projection not in state.projections:
            size = sum(len(p.encode()) for p in state.projections) + len(projection.encode())
            if len(state.projections) < 16 and size <= 44000:
                state.projections.append(projection)
            else:
                state.projection_overflow = True
    if call_id in state.series_calls:
        state.series_calls.discard(call_id)
        result = observation.tool_result
        if (capability == "byq_market_series" and isinstance(result, dict)
                and isinstance(result.get("endpoint"), str) and result["endpoint"] in FINANCIAL_ENDPOINTS
                and result.get("symbol") != "ALL"):
            state.financial_read = True
            receipt = None if observation.tool_failed else report_receipt(result)
            if receipt and receipt not in state.reports and len(state.reports) < 16:
                state.reports.append(receipt)
    if call_id in state.catalog_calls:
        state.catalog_calls.remove(call_id)
        result = observation.tool_result
        state.catalog_evidence = _CatalogEvidence()
        if (capability == "byq_market_data_capabilities" and not observation.tool_failed
                and isinstance(result, dict) and result.get("service") == "beyondquant-mcp"
                and result.get("status") == "ok"):
            schema = result.get("schema_version")
            if schema == "local-catalog.v1":
                dated = lifecycle_receipt(result)
                if dated and dated not in state.lifecycle_counts and len(state.lifecycle_counts) < 8:
                    state.lifecycle_counts.append(dated)
                # The old capability summary does not describe a filtered list or page.
                state.catalog_evidence = None
                state.mixed_research = True
            elif (schema == "market-data-capabilities.v1"
                  and result.get("provider_access_checked") is False
                  and result.get("coverage_completeness_claimed") is False):
                state.catalog_evidence = _catalog_evidence(result)
    if capability == "byq_market_fund_research" and (state.requested_codes or state.requested_window):
        result = observation.tool_result
        if isinstance(result, dict) and result.get("state") in ("ready", "partial", "insufficient_observations"):
            symbol = result.get("symbol")
            if state.requested_codes and (not isinstance(symbol, str) or
                    (symbol not in state.requested_codes and symbol.split(".")[0] not in state.requested_codes)):
                state.target_conflict = True
            if state.requested_window and (result.get("start_date"), result.get("end_date")) != state.requested_window:
                state.target_conflict = True
    if observation.tool_failed and capability in _FUND_CONTEXT:
        # A refused discovery attempt supplies no evidence. It cannot
        # invalidate a later, separately authorized complete fund report.
        if capability in _INTERNAL_CONTROL_CAPABILITIES or state.fund_report is not None:
            state.mixed_research = True
    if capability == "byq_market_fund_research" and call_id in state.fund_calls:
        requested = state.fund_calls.pop(call_id)
        result = observation.tool_result
        returned = result.get("scope_kind") if isinstance(result, dict) else None
        scope = requested or returned
        if scope not in _REPORT_SCOPES or state.report_scope not in (None, scope):
            state.mixed_research = True
        elif not state.mixed_research:
            state.report_scope = scope
            answer = None
            if (not observation.tool_failed and returned == scope and isinstance(result, dict)
                    and result.get("service") == "beyondquant-mcp" and result.get("status") == "ok"
                    and result.get("state") == "ready"):
                answer = render_fund_answer(result)
            # A successful retry supersedes a failed attempt. Two distinct
            # complete reports cannot be represented by a single summary.
            if answer and state.fund_report not in (None, _UNVERIFIED, answer):
                state.mixed_research = True
            else:
                state.fund_report = answer or _UNVERIFIED
    if capability is None or capability in _INTERNAL_CONTROL_CAPABILITIES:
        return []
    phase, label = _CAPABILITIES.get(capability or "", ("tool", "受控能力已返回"))
    failed = observation.tool_failed
    result = observation.tool_result
    status = result.get("status") if isinstance(result, dict) else None
    activity_state = "failed" if failed else "completed"
    if isinstance(result, dict) and result.get("service") == "beyondquant-mcp":
        if capability == "byq_market_series" and result.get("endpoint") == "fund_screen":
            integrity = result.get("integrity")
            full_scan = isinstance(integrity, dict) and integrity.get("full_scan") is True
            label = "汇总基金分批筛选结果" if full_scan else "筛选境内基金"
        elif capability == "byq_market_industry_comparison":
            coverage = result.get("coverage")
            if isinstance(coverage, dict) and coverage.get("projection") == "endpoints_only":
                label = "核对分段行业数据"
        if capability.startswith("byq_market_") or capability == "byq_data_demand_create":
            backend = result.get("backend")
            if status == "error" and isinstance(backend, dict):
                issue = backend.get("validation")
                code = issue.get("code") if isinstance(issue, dict) else None
                if isinstance(code, str):
                    label += {
                        "historical_date_required": "（历史截止日最晚为昨天）",
                        "invalid_symbol": "（标的代码不匹配）",
                        "unsupported_symbol": "（接口不支持该标的类型）",
                        "period_end_required": "（请核对月末或季末）",
                        "invalid_screen": "（请核对筛选条件）",
                        "invalid_date_range": "（起止日期无效）",
                    }.get(code, "")
                elif backend.get("http_status") == 422:
                    label += "（请求参数未通过校验）"
    if status == "outcome_unknown":
        activity_state = "unknown"
    elif status in ("accepted", "queued", "running", "waiting_for_data"):
        activity_state = "waiting"
    elif status in ("error", "failed"):
        activity_state = "failed"
    elif status == "ok" and capability.endswith(("_create", "_execute", "_submit", "_run")):
        for field in ("training_run", "prediction_run", "task", "job", "run", "demand"):
            domain = result.get(field)
            domain_status = domain.get("status") if isinstance(domain, dict) else None
            if domain_status in ("accepted", "queued", "running", "waiting_for_data", "preparing"):
                activity_state = "waiting"
                break
            if domain_status in ("failed", "cancelled"):
                activity_state = domain_status
                break
    # Keep the original failure state for audit. Only claim correction on a
    # matching aggregate read with a verified response in this same turn.
    if failed and observation.rejected_input_tool == capability:
        label += "（参数校验未通过，未执行）"
        if breadth_scope and breadth_scope[1]:
            state.rejected_scope = breadth_scope[0]
    elif not failed and status == "ok" and result.get("service") == "beyondquant-mcp":
        if breadth_scope and not breadth_scope[1]:
            label += "（已自动纠正参数）"
        if capability in ("byq_data_demand_create", "byq_data_demand_get", "byq_data_demand_cancel"):
            demand = result.get("demand") or result.get("preparation")
            if isinstance(demand, dict):
                stage = demand.get("status")
                if stage == "queued":
                    activity_state, label = "waiting", "补数已排队"
                elif stage in ("running", "preparing", "syncing"):
                    activity_state, label = "waiting", "正在补数"
                elif stage == "cancelled":
                    activity_state, label = "cancelled", "补数请求已取消"
                elif stage == "failed":
                    activity_state, label = "failed", "补数执行失败"
                elif stage == "ready":
                    label = "补数范围已就绪"
                elif stage == "partial":
                    label = "补数范围仅部分就绪"
                elif result.get("preparation") and demand.get("request_id") is None:
                    label = "未创建补数任务"
    events = _bounded_activity(
        state,
        trace_id,
        session_id,
        sequence,
        activity_id=_tool_activity_id(state, trace_id, call_id),
        phase=phase,
        activity_state=activity_state,
        label=label,
        **_execution_context(capability),
    )
    if failed or capability is None:
        return events
    result = observation.tool_result
    candidate = _card_candidate(capability, result, trace_id, sequence)
    if candidate is None:
        return events
    if state.card_count >= MAX_CARDS_PER_TURN:
        if not state.card_truncated:
            state.card_truncated = True
            events.append(_progress(trace_id, session_id, sequence + len(events), "card-limit", True))
        return events
    state.card_count += 1
    kind, source, payload = candidate
    card_event = _event(trace_id, session_id, sequence + len(events), kind, source, payload)
    if kind not in {"agent.card.backtest_context", "agent.card.approval"}:
        try:
            validate_workflow_trace_event(card_event)
        except ValueError:
            events.append(_progress(trace_id, session_id, sequence + len(events), "card-rejected"))
            return events
    events.append(card_event)
    return events


def _card_candidate(
    capability: str,
    result: dict[str, Any] | None,
    trace_id: str,
    sequence: int,
) -> tuple[str, str, dict[str, Any]] | None:
    if result is None or result.get("status") != "ok":
        return None
    if capability == "byq_workflow_card_propose":
        candidate = result.get("candidate")
        if not isinstance(candidate, dict):
            return None
        kind = candidate.get("kind")
        body = candidate.get("payload")
        if kind not in {
            "agent.card.strategy_draft",
            "agent.card.stock_candidates",
            "agent.card.optimization",
        } or not isinstance(body, dict):
            return None
        payload = {
            "schema_version": WORKFLOW_CARD_VERSION,
            "card_id": _stable_id("card", trace_id, str(sequence), kind),
            "revision": 1,
            "authority": "proposal",
            "truncated": False,
            **body,
        }
        return kind, "runtime-adapter", payload
    if capability in _BACKTEST_TOOLS:
        resource_key, identifier_key = "job", "job_id"
    elif capability in _APPROVAL_TOOLS:
        resource_key, identifier_key = "approval", "approval_id"
    else:
        return None
    resource = result.get(resource_key)
    identifier = resource.get(identifier_key) if isinstance(resource, dict) else None
    if not isinstance(identifier, str) or not identifier:
        return None
    kind = "agent.card.backtest_context" if capability in _BACKTEST_TOOLS else "agent.card.approval"
    # This is intentionally an internal reference candidate. Gateway replaces
    # every field after an owner-scoped Product/Backend read before persistence.
    return kind, "runtime-adapter", {identifier_key: identifier}


def _bounded_activity(
    state: NormalizationState,
    trace_id: str,
    session_id: str,
    sequence: int,
    *,
    activity_id: str,
    phase: str,
    activity_state: str,
    label: str,
    agent_label: str | None = None,
    plugin_label: str | None = None,
    skill_label: str | None = None,
) -> list[WorkflowTraceEvent]:
    if activity_state == "started":
        if activity_id in state.visible_activity_ids:
            return []
        # Every visible start reserves one eventual result/closure event.
        # Limiting starts without this reservation strands already shown steps.
        if state.activity_count + len(state.open_activity_ids) + 2 > MAX_ACTIVITIES_PER_TURN:
            if state.activity_truncated:
                return []
            state.activity_truncated = True
            return [_progress(trace_id, session_id, sequence, "activity-limit", True)]
        state.visible_activity_ids.add(activity_id)
        state.open_activity_ids.add(activity_id)
    else:
        if activity_id not in state.open_activity_ids:
            return []
        state.open_activity_ids.remove(activity_id)
    state.activity_count += 1
    payload: dict[str, Any] = {
        "schema_version": WORKFLOW_ACTIVITY_VERSION,
        "activity_id": activity_id,
        "phase": phase,
        "state": activity_state,
        "label": label,
    }
    if agent_label:
        payload["agent_label"] = agent_label
    if plugin_label:
        payload["plugin_label"] = plugin_label
    if skill_label:
        payload["skill_label"] = skill_label
    event = _event(trace_id, session_id, sequence, "agent.activity", "runtime-adapter", payload)
    validate_workflow_trace_event(event)
    return [event]


def _split_utf8(value: str, maximum: int) -> list[str]:
    fragments: list[str] = []
    remaining = value
    while remaining:
        encoded = remaining.encode("utf-8")
        if len(encoded) <= maximum:
            fragments.append(remaining)
            break
        boundary = maximum
        while boundary > 0:
            try:
                fragment = encoded[:boundary].decode("utf-8")
                break
            except UnicodeDecodeError:
                boundary -= 1
        fragments.append(fragment)
        remaining = encoded[boundary:].decode("utf-8")
    return fragments


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode()).hexdigest()
    return f"{prefix}_{digest}"


def _canonical_capability(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value in _CAPABILITIES:
        return value
    for capability in _CAPABILITIES:
        prefix = value[: -len(capability)] if value.endswith(capability) else ""
        if prefix.endswith(("__", "/", ":", ".")):
            return capability
    return None


def _execution_context(capability: str) -> dict[str, str]:
    """Map an observed allow-listed call to product-owned execution labels."""

    delegates = {
        "byq_delegate_market_research": ("市场研究 Agent", "子 Agent 编排插件", "市场研究 Skill"),
        "byq_delegate_factor_research": ("因子研究 Agent", "子 Agent 编排插件", "因子研究 Skill"),
        "byq_delegate_strategy_research": ("策略研究 Agent", "子 Agent 编排插件", "策略研究 Skill"),
        "byq_delegate_backtest_analysis": ("回测分析 Agent", "子 Agent 编排插件", "回测分析 Skill"),
        "byq_delegate_ml_research": ("模型研究 Agent", "子 Agent 编排插件", "模型研究 Skill"),
    }
    if capability in delegates:
        agent, plugin, skill = delegates[capability]
    elif capability in {"web_search", "web_fetch"}:
        agent, plugin, skill = "市场研究 Agent", "网页研究插件", "市场研究 Skill"
    elif capability.startswith("byq_market_") or capability == "byq_web_evidence_create":
        agent, plugin, skill = "量化研究 Agent", "BeyondQuant MCP", "市场研究 Skill"
    elif capability.startswith("byq_factor_"):
        agent, plugin, skill = "量化研究 Agent", "BeyondQuant MCP", "因子研究 Skill"
    elif capability.startswith("byq_strategy_"):
        agent, plugin, skill = "量化研究 Agent", "BeyondQuant MCP", "策略研究 Skill"
    elif capability.startswith("byq_ml_"):
        agent, plugin, skill = "模型研究 Agent", "BeyondQuant MCP", "模型研究 Skill"
    elif capability.startswith("byq_backtest_"):
        agent, plugin, skill = "量化研究 Agent", "BeyondQuant MCP", "回测分析 Skill"
    elif capability.startswith("byq_pool_"):
        agent, plugin, skill = "小巴协调 Agent", "BeyondQuant MCP", "股票池管理 Skill"
    else:
        agent, plugin, skill = "小巴协调 Agent", "BeyondQuant MCP", "量化研究职责 Skill"
    return {"agent_label": agent, "plugin_label": plugin, "skill_label": skill}


def _progress(
    trace_id: str,
    session_id: str,
    sequence: int,
    reason: str,
    truncated: bool = False,
) -> WorkflowTraceEvent:
    return _event(
        trace_id,
        session_id,
        sequence,
        "session.progress",
        "runtime-adapter",
        {"reason": reason, "truncated": truncated},
    )


def _event(
    trace_id: str,
    session_id: str,
    sequence: int,
    kind: str,
    source: str,
    payload: dict[str, Any],
) -> WorkflowTraceEvent:
    return make_workflow_trace_event(
        trace_id=trace_id,
        session_id=session_id,
        sequence=sequence,
        kind=kind,
        source=source,  # type: ignore[arg-type]
        payload=payload,
    )
