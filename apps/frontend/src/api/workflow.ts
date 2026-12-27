import type {
  WorkflowActivityPayload,
  WorkflowCardEvent,
  WorkflowCardKind,
  WorkflowTraceEvent,
} from "./types";

const CARD_KINDS = new Set<WorkflowCardKind>([
  "agent.card.strategy_draft",
  "agent.card.stock_candidates",
  "agent.card.optimization",
  "agent.card.backtest_context",
  "agent.card.approval",
]);

export function isWorkflowCard(event: WorkflowTraceEvent): event is WorkflowCardEvent {
  return CARD_KINDS.has(event.kind as WorkflowCardKind)
    && event.payload?.schema_version === "workflow-card.v1"
    && typeof event.payload?.card_id === "string"
    && typeof event.payload?.revision === "number";
}

export function foldWorkflowCards(events: WorkflowTraceEvent[]): WorkflowCardEvent[] {
  const latest = new Map<string, WorkflowCardEvent>();
  for (const event of events) {
    if (!isWorkflowCard(event)) continue;
    const previous = latest.get(event.payload.card_id);
    if (!previous || event.payload.revision > previous.payload.revision) {
      latest.set(event.payload.card_id, event);
    }
  }
  return [...latest.values()].sort((left, right) => left.sequence - right.sequence);
}

function foldActivityStatus(events: WorkflowTraceEvent[]) {
  let waiting: { elapsed: number; quiet: number } | null = null;
  let active = false;
  const latest = new Map<string, {
    sequence: number;
    timestamp: string;
    payload: WorkflowActivityPayload;
    runId: string;
  }>();
  let activeRunId = "";
  let closed = false;
  const openSteps = new Set<string>();
  function closeSteps(state: WorkflowActivityPayload["state"]) {
    for (const id of openSteps) {
      const step = latest.get(id)!;
      step.payload = { ...step.payload, state };
    }
    openSteps.clear();
  }
  for (const event of [...events].sort((a, b) => a.sequence - b.sequence)) {
    const runId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
    if (event.kind === "session.started") {
      closeSteps("unknown");
      activeRunId = runId;
      active = true;
      waiting = null;
      closed = false;
      continue;
    }
    if (TERMINAL_RUN_EVENTS.has(event.kind) && activeRunId === runId) {
      closeSteps(event.kind === "session.cancelled" ? "cancelled"
        : event.kind === "session.failed" ? "failed" : "unknown");
      closed = true;
      active = false;
      waiting = null;
      continue;
    }
    if (active && event.source === "runtime-adapter") {
      if (event.kind === "session.waiting" && (!activeRunId || activeRunId === runId)
          && Number.isInteger(event.payload.elapsed_seconds) && Number.isInteger(event.payload.last_activity_seconds)
          && Number(event.payload.elapsed_seconds) >= 0 && Number(event.payload.last_activity_seconds) >= 0) {
        waiting = { elapsed: Number(event.payload.elapsed_seconds), quiet: Number(event.payload.last_activity_seconds) };
      }
      if (event.kind === "agent.output.delta" && (!runId || runId === activeRunId)
          && typeof event.payload.delta === "string" && event.payload.delta.trim()) waiting = null;
    }
    if (event.kind !== "agent.activity" || event.payload.schema_version !== "workflow-activity.v1"
        || typeof event.payload.activity_id !== "string") continue;
    const id = event.payload.activity_id;
    const payload = event.payload as unknown as WorkflowActivityPayload;
    const inProgress = payload.state === "started" || payload.state === "progress";
    // Waiting for a domain job or an approval is a durable receipt, not a
    // live processing step. Never infer the business outcome from a run end.
    // Normalized activity IDs are scoped to a turn. Keep late receipts on
    // their original turn. Only a fresh start may reuse an ID in a new turn.
    const previous = latest.get(id);
    const owner = runId || (payload.state === "started" ? activeRunId : previous?.runId ?? activeRunId);
    if (owner !== activeRunId && previous?.runId !== owner) continue;
    if (inProgress && (closed || owner !== activeRunId
        || (previous?.runId === owner && !openSteps.has(id)))) continue;
    if (owner === activeRunId && event.source === "runtime-adapter") waiting = null;
    if (inProgress) openSteps.add(id);
    else openSteps.delete(id);
    latest.set(id, { sequence: event.sequence, timestamp: event.timestamp, payload, runId: owner });
  }
  return { waiting, activities: [...latest.values()].sort((a, b) => a.sequence - b.sequence).slice(-20) };
}

const TERMINAL_RUN_EVENTS = new Set([
  "session.result", "session.failed", "session.cancelled", "session.result.discarded",
]);

export function workflowActivities(events: WorkflowTraceEvent[]) {
  return foldActivityStatus(events).activities;
}

export function workflowWaiting(events: WorkflowTraceEvent[], sessionId: string) {
  return foldActivityStatus(events.filter(item => item.session_id === sessionId)).waiting;
}

const FAILURE_MESSAGES: Record<string, string> = {
  "model-initial-connection-failed": "本轮首个模型请求未发出。系统不会自动重发原问题。核验通过后可在原会话重试。",
  "model-connection-failed": "未能连接模型服务，这次模型请求未发出。此前步骤可能已执行，请先核对任务状态。系统不会自动重发原问题。",
  "model-balance-insufficient": "模型服务账户余额不足，请检查余额或更换模型。系统不会自动重发原问题。",
  "model-service-unavailable": "模型服务暂时不可用，本轮未能完成回答。对话已保留，系统不会自动重发；请稍后重新发送。已提交的业务任务请先核对状态。",
  "model-service-rate-limited": "模型服务限制了请求频率，本轮未能完成回答。系统不会自动重发，请先核对已提交的任务，稍后再试。",
  "model-service-auth-failed": "模型服务验证未通过，本轮未能完成回答。请在模型设置中检查凭据和访问权限；系统不会自动重发。",
  "model-request-rejected": "模型服务拒绝了本轮请求，系统不会自动重试。请联系管理员检查模型接入配置；对话内容已保留。",
  "domain-correction-stopped": "本轮策略校验已停止，系统不会继续重复调用。请核对当前方案和已有结果后，再发起新的请求。",
  "domain-call-reference-unproven": "本轮调用缺少可核验的任务关联，系统已停止执行且不会自动重试。请确认研究对象后，再发起新的请求。",
  "domain-call-retention-bound": "本轮已达到调用记录上限，系统已停止继续调用。请检查已有结果并缩小后续研究范围。",
  "runtime-no-progress-timeout": "本轮在较长时间内没有形成可展示的结论，系统为避免持续占用已停止。已完成的读取步骤仍保留。请先核对已提交的任务。",
  "runtime-run-timeout": "本轮总处理时间超过运行上限，系统已停止任务。对话内容已保留。请先核对已有结果，再缩小分析范围。",
  "runtime-subagent-timeout": "本轮专项分析超过等待上限，系统已停止任务。对话内容已保留。请先核对已提交的任务。",
  "model-run-failed": "模型服务本轮未能完成回答。对话内容已保留；请新建会话继续，若持续失败请联系管理员。",
  "runtime-transport-failed": "本轮与智能助手的运行连接异常，回答未能完成。对话内容已保留；系统不会自动重发。再次发送前将先核实上一轮状态，未结算的业务操作不会重做。",
  "budget-exhausted": "本轮已达到模型预算上限，系统已停止本轮且不会自动重试。对话仍可继续；请明确重述要执行的具体指令后再次发送。",
};

const FAILURE_SUMMARIES: Record<string, string> = {
  "model-initial-connection-failed": "模型连接失败，首个请求未发出。",
  "model-connection-failed": "模型连接失败，请先核对已执行的步骤。",
  "model-balance-insufficient": "模型服务账户余额不足，请检查余额。",
  "model-service-unavailable": "模型服务暂时不可用，未能回答。请先核对已提交的任务。",
  "model-service-rate-limited": "模型服务已限流。请先核对已提交的任务。",
  "model-service-auth-failed": "模型验证未通过，请检查凭据和访问权限。",
  "model-request-rejected": "本次请求被拒绝，请联系管理员检查模型设置。",
  "domain-correction-stopped": "策略校验已停止，请核对方案和已有结果。",
  "domain-call-reference-unproven": "无法确认任务关联，请明确研究对象。",
  "domain-call-retention-bound": "本轮已停止，请检查已有结果并缩小范围。",
  "runtime-no-progress-timeout": "长时间没有新进展，本轮已停止。请先核对已提交的任务。",
  "runtime-run-timeout": "已达到本轮时限，请先核对已提交的任务。",
  "runtime-subagent-timeout": "专项分析超时，请先核对已提交的任务。",
  "model-run-failed": "本轮未能回答，请先核对已提交的任务。",
  "runtime-transport-failed": "连接中断，未自动重发。请先核对已提交的任务。",
  "budget-exhausted": "已达到模型预算上限。继续研究请明确说明下一步。",
};

/** Historical outcomes are operational records, never assistant answers or commands. */
export function workflowOutcomes(events: WorkflowTraceEvent[], sessionId: string) {
  const ordered = [...events].filter(event => event.session_id === sessionId)
    .sort((left, right) => left.sequence - right.sequence);
  const latestStart = ordered.reduce((sequence, event) =>
    event.kind === "session.started" ? Math.max(sequence, event.sequence) : sequence, -1);
  const seen = new Set<number>();
  return ordered.flatMap(event => {
    if (!TERMINAL_RUN_EVENTS.has(event.kind) || event.kind === "session.result" || seen.has(event.sequence)) return [];
    seen.add(event.sequence);
    const code = typeof event.payload.code === "string" ? event.payload.code : "";
    const message = event.kind === "session.cancelled"
      ? "本轮已取消。已提交的业务任务请先核对实际状态，取消对话不代表撤销业务操作。接续子助手工作时会新建子助手，不会恢复原实例，也不会自动重做原任务。"
      : event.kind === "session.result.discarded"
        ? "本轮迟到结果未被采纳。已提交的业务任务请查看其实际状态。"
        : Object.hasOwn(FAILURE_MESSAGES, code) ? FAILURE_MESSAGES[code]!
          : "本轮运行未能完成。对话内容已保留；已提交的业务操作请先核实状态。";
    return [{
      key: `${event.session_id}:${event.sequence}`,
      sequence: event.sequence,
      timestamp: event.timestamp,
      diagnosticId: `${event.trace_id}:${event.sequence}`,
      summary: event.kind === "session.cancelled" ? "已停止本轮回复，已提交的业务操作不会撤销。"
        : event.kind === "session.result.discarded" ? "迟到结果未采纳，请核对已提交的任务。"
        : Object.hasOwn(FAILURE_SUMMARIES, code) ? FAILURE_SUMMARIES[code]!
        : "本轮未完成，请先核对已提交的任务。",
      message,
      laterTurnStarted: latestStart > event.sequence,
      retryInSession: event.kind === "session.failed" && code === "model-initial-connection-failed",
      retryDraftCandidate: event.kind === "session.failed"
        && ["model-service-unavailable", "model-service-rate-limited"].includes(code),
    }];
  });
}

export function workflowRunState(events: WorkflowTraceEvent[]): {
  running: boolean;
  answerStarted: boolean;
  startedAt?: string;
  failed: boolean;
  retryable: boolean;
  failureCode?: string;
} {
  let started: WorkflowTraceEvent | undefined;
  let latestTerminal: WorkflowTraceEvent | undefined;
  let answerSequence = -1;
  for (const event of events) {
    if (event.kind === "session.started" && (!started || event.sequence > started.sequence)) started = event;
    if (TERMINAL_RUN_EVENTS.has(event.kind) && (!latestTerminal || event.sequence > latestTerminal.sequence)) latestTerminal = event;
    if (event.kind === "agent.output.delta") answerSequence = Math.max(answerSequence, event.sequence);
  }
  const startedRunId = typeof started?.payload.run_id === "string" ? started.payload.run_id : "";
  const terminal = startedRunId
    ? events.filter(event => TERMINAL_RUN_EVENTS.has(event.kind) && event.payload.run_id === startedRunId)
      .reduce<WorkflowTraceEvent | undefined>((latest, event) =>
        !latest || event.sequence > latest.sequence ? event : latest, undefined)
    : latestTerminal && (!started || latestTerminal.sequence > started.sequence) ? latestTerminal : undefined;
  const running = Boolean(started && started.sequence > (terminal?.sequence ?? -1));
  const answerStarted = Boolean(running && started && answerSequence > started.sequence);
  // A passive runtime recreation emits ready/resumed without retrying the
  // failed turn. Preserve that failure until a later session.started event
  // proves that a new run actually began.
  const failed = !running && terminal?.kind === "session.failed";
  return {
    running,
    answerStarted,
    startedAt: running ? started?.timestamp : undefined,
    failed,
    retryable: failed && terminal?.payload.retryable === true,
    failureCode: failed && typeof terminal?.payload.code === "string" ? terminal.payload.code : undefined,
  };
}
