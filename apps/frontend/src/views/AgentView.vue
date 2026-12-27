<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, toRaw, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  AgentRequestError, cancelSession, createAgentSession, deleteAgentSession, getAgentRetryDraft, getAgentSession,
  listAgentSessions, resumeSession, streamWorkflowEvents, submitTurn, updateAgentSession,
} from "@/api/agent";
import { continueApproval } from "@/api/research";
import { foldWorkflowCards, workflowActivities, workflowOutcomes, workflowRunState, workflowWaiting } from "@/api/workflow";
import type { AgentReplayMessage, AgentSession, WorkflowCardEvent, WorkflowTraceEvent } from "@/api/types";
import AgentActivityPanel from "@/components/agent/AgentActivityPanel.vue";
import ResearchReceiptPanel from "@/components/agent/ResearchReceiptPanel.vue";
import ResearchDataPreparationPanel from "@/components/agent/ResearchDataPreparationPanel.vue";
import RichMessage from "@/components/agent/RichMessage.vue";
import WorkflowCard from "@/components/agent/WorkflowCard.vue";
import { useAgentStore, type AgentMessage } from "@/stores/agent";
import { useAuthStore } from "@/stores/auth";
import { workflowCardDestination } from "@/router/workflowCardNavigation";
import { createRequestId } from "@/utils/requestId";

const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const agent = useAgentStore();
const prompt = ref("");
const error = ref("");
const busy = ref(false);
const retryDraftBusy = ref(false);
const attemptedRetry = ref("");
const loading = ref(false);
const initialized = ref(false);
const requestedSessionUnavailable = ref(false);
const activityOpen = ref(false);
const researchPreparationPanel = ref<InstanceType<typeof ResearchDataPreparationPanel> | null>(null);
const historyOpen = ref(false);
const historyStatus = ref<"active" | "archived">("active");
const historySearch = ref("");
const historyItems = ref<AgentSession[]>([]);
const historyTotal = ref(0);
const selectedHistoryIds = ref<Set<string>>(new Set());
const historyBatchBusy = ref(false);
const stopping = ref(false);
const localRunStartedAt = ref("");
const clock = ref(Date.now());
const conversationRef = ref<HTMLElement | null>(null);
const composerInput = ref<{ focus: () => void } | null>(null);
const starters = [
  { id: "stock", title: "研究一只股票", description: "了解估值、盈利、分红与风险",
    draft: "我想研究招商银行（600036.SH），计划观察 3 至 6 个月。请先说明可用数据截至哪一天，再给出估值、盈利、分红和主要风险的简要分析，注明来源和缺失数据。这次只做研究，不创建策略或下单。" },
  { id: "screen", title: "寻找符合条件的股票", description: "把选股想法变成清晰的条件",
    draft: "我想寻找估值较低、盈利稳定且持续分红的 A 股。请先帮我明确筛选指标和范围，再说明本站哪些数据可用、哪些有缺口。先确认条件，不创建策略或运行回测。" },
  { id: "idea", title: "验证一个投资想法", description: "先明确规则、费用和所需数据",
    draft: "我想验证一个想法：股价向上突破 20 日均线时买入，向下跌破时卖出。请先和我确认选股范围、历史区间、交易费用和风险假设，并说明还缺哪些数据。这一步先讨论方案，不创建或执行回测。" },
  { id: "compare", title: "比较几只股票", description: "在同一日期和口径下比较",
    draft: "请比较招商银行（600036.SH）和工商银行（601398.SH）的估值、盈利和分红，注明各项数据的日期与来源。数据口径不同或缺失时请说明，不补造数字。这次只做比较研究。" },
];
let conversationGeneration = 0;
let streamController: AbortController | null = null;
let clockTimer: ReturnType<typeof setInterval> | null = null;
let historyRetryTimers: Array<ReturnType<typeof setTimeout>> = [];
let historyRefresh: Promise<boolean> | null = null;
let inputRevision = 0;
let approvalContinuationTimer: ReturnType<typeof setTimeout> | null = null;
let continuationWarningShown = false;
const approvalContinuationChecks = new Map<string, number>();
let viewDisposed = false;
let reconciliationTimer: ReturnType<typeof setTimeout> | null = null;
let lastStreamEventAt = 0;
let streamEvidenceUnavailableGeneration = -1;
const terminalSessionId = ref("");
let interruptedStreamCursor: number | null = null;
const persistedOutputs = new Set<number>();
function rememberOutputs(messages: AgentReplayMessage[]) {
  for (const message of messages) {
    if (message.role === "assistant" && typeof message.workflow_sequence === "number") {
      persistedOutputs.add(message.workflow_sequence);
    }
  }
}
const softCancelPending = ref(false);
const softCancelRunId = ref("");
const activeRunId = ref("");
const agentMessageRunIds = new WeakMap<object, string>();
const messageDisplayTimes = new WeakMap<object, string>();
const terminalSessionMessage = "当前会话无法安全接续。历史消息仍可查看；核实已提交业务的状态后，请新建会话继续。";
const softCancelWaitingMessage = "已请求停止本轮；这只停止当前回复，独立后台任务可能稍后接续。可在智能助手偏好中关闭后续自动接续。正在等待原轮次结算，确认后可在此会话继续。不会自动重发原输入。";
const savedPromptConflictCodes = new Set([
  "agent_workspace_busy", "agent_workspace_reconciliation_required", "agent_session_recovery_blocked",
]);
const terminalSessionCodes = new Set(["agent_session_interrupted", "agent_session_failed", "agent_session_recovery_blocked"]);
// A known, fully-settled model-budget exhaustion closes the failed root but
// leaves the live conversation promptable. The browser must not treat it as a
// terminal session and must not attempt a failed-run resume; an explicit new
// user instruction is submitted directly as a fresh root.
const budgetExhaustedCode = "budget-exhausted";

const activeSession = computed(() => agent.sessions.find((item) => item.session_id === agent.activeSessionId));
const hasResearchAnswer = computed(() => agent.messages.some((message) => message.role === "agent" && message.text.trim()));
const sessionContinuationBlocked = computed(() => Boolean(agent.activeSessionId)
  && terminalSessionId.value === agent.activeSessionId);
const starterDisabled = computed(() => loading.value || requestedSessionUnavailable.value
  || sessionContinuationBlocked.value || busy.value || runActive.value || Boolean(prompt.value.trim()));

function openResearchPreparation() {
  if (researchPreparationPanel.value?.openManualTools()) activityOpen.value = false;
}

async function prepareStarter(draft: string) {
  if (starterDisabled.value) return;
  prompt.value = draft;
  await nextTick();
  composerInput.value?.focus?.();
}
const userDisplayName = computed(() => auth.user?.display_name?.trim() || "我");
const activities = computed(() => workflowActivities(agent.events));
const currentActivities = computed(() => replayRun.value.running
  ? activities.value.filter(item => item.runId === activeRunId.value
    && ["started", "progress", "waiting_approval"].includes(item.payload.state))
  : []);
const activeActivityCount = computed(() => currentActivities.value.length);
const replayRun = computed(() => workflowRunState(agent.events));
const outcomes = computed(() => workflowOutcomes(agent.events, agent.activeSessionId));
const waiting = computed(() => workflowWaiting(agent.events, agent.activeSessionId));
const processingLabel = computed(() => {
  if (stopping.value || softCancelPending.value) return "正在停止";
  const step = currentActivities.value.at(-1);
  if (step?.payload.state === "waiting_approval") return "等待业务审批";
  if (waiting.value) return "正在等待处理";
  return step?.payload.label || "正在思考";
});
const runActive = computed(() => terminalSessionId.value !== agent.activeSessionId
  && (softCancelPending.value || replayRun.value.running || Boolean(localRunStartedAt.value)));
const processingVisible = computed(() => runActive.value && !replayRun.value.answerStarted);
const runStartedAt = computed(() => replayRun.value.startedAt || localRunStartedAt.value);
const elapsedSeconds = computed(() => {
  const started = Date.parse(runStartedAt.value || "");
  return Number.isFinite(started) ? Math.max(0, Math.floor((clock.value - started) / 1000)) : 0;
});
const allHistorySelected = computed(() => historyItems.value.length > 0
  && historyItems.value.every((item) => selectedHistoryIds.value.has(item.session_id)));
const elapsedLabel = computed(() => {
  const minutes = Math.floor(elapsedSeconds.value / 60);
  const seconds = elapsedSeconds.value % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
});
const cards = computed(() => foldWorkflowCards(agent.events));
const timeline = computed(() => [
  ...agent.messages.map((message, index) => ({ type: "message" as const,
    at: messageDisplayTimes.get(toRaw(message)) ?? message.createdAt ?? "", key: `message-${index}`, message })),
  ...cards.value.map((card) => ({ type: "card" as const, at: card.timestamp, key: `card-${card.payload.card_id}`, card })),
  ...outcomes.value.map((outcome) => ({ type: "outcome" as const, at: outcome.timestamp, key: `outcome-${outcome.key}`, outcome })),
].sort((left, right) => left.at.localeCompare(right.at)));

function runIdsBySequence(events: WorkflowTraceEvent[], sequences: number[]): Map<number, string> {
  const intervals: Array<{ start: number; end: number; runId: string }> = [];
  let currentRunId = "";
  let currentStart = 0;
  const terminalKinds = new Set(["session.result", "session.failed", "session.result.discarded"]);
  const closeCurrentRun = (end: number) => {
    if (currentRunId) intervals.push({ start: currentStart, end, runId: currentRunId });
    currentRunId = "";
  };
  for (const event of [...events].sort((left, right) => left.sequence - right.sequence)) {
    if (event.kind === "session.started") {
      closeCurrentRun(event.sequence);
      currentRunId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
      currentStart = event.sequence;
      continue;
    }
    const terminalRunEvent = terminalKinds.has(event.kind)
      || (event.kind === "session.cancelled" && event.payload.mode !== "soft");
    if (event.kind === "session.closed") {
      closeCurrentRun(event.sequence);
      continue;
    }
    if (!terminalRunEvent) continue;
    const eventRunId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
    const matchesActiveRun = !currentRunId || !eventRunId || eventRunId === currentRunId;
    const matchesDiscardedRun = event.kind !== "session.result.discarded"
      || !currentRunId || eventRunId === currentRunId;
    if (matchesActiveRun && matchesDiscardedRun) closeCurrentRun(event.sequence);
  }
  closeCurrentRun(Number.POSITIVE_INFINITY);
  const runIds = new Map<number, string>();
  for (const sequence of sequences) {
    const interval = intervals.find((candidate) => sequence >= candidate.start && sequence < candidate.end);
    if (interval) runIds.set(sequence, interval.runId);
  }
  return runIds;
}

function replayMessages(messages: AgentReplayMessage[], events: WorkflowTraceEvent[]): AgentMessage[] {
  // Older catalog entries trim each fragment. Recover whitespace only from
  // an identical projected delta, never replace a changed/redacted answer.
  const fragments = new Map<number, string>();
  for (const event of events) {
    if (event.kind === "agent.output.delta" && typeof event.payload.delta === "string") {
      fragments.set(event.sequence, event.payload.delta);
    }
  }
  function replayText(message: AgentReplayMessage) {
    if (message.role !== "assistant" || typeof message.workflow_sequence !== "number") return message.content;
    const raw = fragments.get(message.workflow_sequence);
    return raw?.trim() === message.content ? raw : message.content;
  }
  const persistedAnswerSequences = new Set(messages
    .filter((message) => message.role === "assistant" && typeof message.workflow_sequence === "number")
    .map((message) => message.workflow_sequence));
  const outputSequences = events.filter((event) => event.kind === "agent.output.delta"
    && typeof event.payload.delta === "string" && !persistedAnswerSequences.has(event.sequence))
    .map((event) => event.sequence);
  const messageSequences = messages.filter((message) => message.role === "assistant"
    && typeof message.workflow_sequence === "number")
    .map((message) => message.workflow_sequence as number);
  const runIds = runIdsBySequence(events, [...messageSequences, ...outputSequences]);
  const inputs = new Map<string, string>();
  for (const event of events) {
    if (event.kind === "session.prompt.accepted" && typeof event.payload.run_id === "string"
        && typeof event.payload.message_id === "string") {
      inputs.set(event.payload.run_id, event.payload.message_id);
    }
  }
  const ordered = [
    ...messages.map((message) => ({
      kind: message.role === "assistant" ? "agent" as const : "user" as const,
      at: message.created_at,
      text: replayText(message),
      messageId: message.message_id,
      anchor: message.role === "assistant"
        ? message.reply_to_message_id || inputs.get(runIds.get(message.workflow_sequence ?? -1) ?? "") || "" : "",
      order: message.workflow_sequence ?? message.sequence,
      runId: message.role === "assistant" && typeof message.workflow_sequence === "number"
        ? runIds.get(message.workflow_sequence) ?? ""
        : "",
    })),
    ...events.filter((event) => event.kind === "agent.output.delta"
      && typeof event.payload.delta === "string" && !persistedAnswerSequences.has(event.sequence))
      .map((event) => ({
        kind: "agent" as const,
        at: event.timestamp,
        text: String(event.payload.delta),
        messageId: "",
        anchor: inputs.get(runIds.get(event.sequence) ?? "") ?? "",
        order: event.sequence,
        runId: runIds.get(event.sequence) ?? "",
      })),
  ].sort((left, right) => left.at.localeCompare(right.at));
  // A persisted answer may arrive months after its source question. Place
  // anchored answers beside that question, even if newer questions exist.
  const userIds = new Set(ordered.filter(item => item.kind === "user").map(item => item.messageId));
  const anchored = ordered.filter(item => item.kind === "agent" && item.anchor && userIds.has(item.anchor));
  const visible = ordered.filter(item => !anchored.includes(item));
  const arranged = visible.flatMap(item => item.kind === "user" ? [
    item, ...anchored.filter(reply => reply.anchor === item.messageId).sort((a, b) => a.order - b.order),
  ] : [item]);
  const displayTimes = new Map(ordered.filter(item => item.kind === "user").map(item => [item.messageId, item.at]));
  const result: AgentMessage[] = [];
  for (const item of arranged) {
    const last = result[result.length - 1];
    const lastRunId = last?.role === "agent" ? agentMessageRunIds.get(toRaw(last)) ?? "" : "";
    if (item.kind === "agent" && item.runId && last?.role === "agent" && lastRunId === item.runId) {
      // Traces can be paged out. Preserve adjacent complete Markdown rows.
      if (item.messageId && !fragments.has(item.order) && item.text.startsWith("|")
          && /(?:^|\n)\|[^\n]+\|$/.test(last.text) && /^\|[^\n]+\|(?:\n|$)/.test(item.text)) {
        last.text += "\n";
      }
      last.text += item.text;
    } else {
      const message: AgentMessage = { role: item.kind, text: item.text, createdAt: item.at };
      if (item.kind === "agent" && item.runId) agentMessageRunIds.set(toRaw(message), item.runId);
      if (item.anchor && displayTimes.has(item.anchor)) messageDisplayTimes.set(toRaw(message), displayTimes.get(item.anchor)!);
      result.push(message);
    }
  }
  return result;
}

function stopStream() { streamController?.abort(); streamController = null; }
function stopReconciliation() {
  if (reconciliationTimer) clearTimeout(reconciliationTimer);
  reconciliationTimer = null;
}

function scrollConversation(behavior?: ScrollBehavior) {
  const canvas = conversationRef.value;
  if (!canvas || typeof canvas.scrollTo !== "function") return;
  canvas.scrollTo({ top: canvas.scrollHeight, behavior });
}

function handleEvent(event: WorkflowTraceEvent, generation: number) {
  if (generation !== conversationGeneration || event.session_id !== agent.activeSessionId) return;
  if (agent.events.some((current) => current.sequence === event.sequence)) return;
  if (event.kind === "agent.output.delta" && persistedOutputs.has(event.sequence)) return;
  agent.addEvent(event);
  // A stream can report the retired instance while Gateway is replacing it.
  // Only a newer, same-conversation reattachment can clear that stream error.
  if (event.kind === "session.reattached" && interruptedStreamCursor !== null
      && event.sequence > interruptedStreamCursor && terminalSessionId.value === event.session_id
      && event.trace_id === activeSession.value?.trace_id) {
    interruptedStreamCursor = null;
    terminalSessionId.value = "";
    if (error.value === terminalSessionMessage) error.value = "";
    // Finish applying the catalog snapshot before subscribing again.
    queueMicrotask(() => {
      if (!viewDisposed && generation === conversationGeneration && event.session_id === agent.activeSessionId
          && !terminalSessionId.value) {
        const tail = agent.events.reduce((seq, row) => Math.max(seq, row.sequence), event.sequence);
        startStream(event.session_id, tail, generation);
      }
    });
  }
  if (event.kind === "session.started") {
    const runId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
    const laterStart = agent.events.some(current => current.kind === "session.started"
      && current.sequence > event.sequence);
    if (!laterStart) activeRunId.value = runId;
  }
  if (event.kind === "session.cancelled" && event.payload.mode === "soft") {
    const runId = typeof event.payload.run_id === "string" ? event.payload.run_id : activeRunId.value;
    const alreadySettled = Boolean(runId) && agent.events.some((current) =>
      ["session.result", "session.failed", "session.result.discarded"].includes(current.kind)
      && current.payload.run_id === runId);
    if (!alreadySettled) {
      softCancelPending.value = true;
      softCancelRunId.value = runId;
    }
  }
  if (event.kind === "session.closed" || (event.kind === "session.cancelled" && event.payload.mode === "hard")) {
    interruptedStreamCursor = null;
    terminalSessionId.value = event.session_id;
    error.value = terminalSessionMessage;
    stopStream();
    stopReconciliation();
    localRunStartedAt.value = "";
  }
  if (event.kind === "agent.card.approval") {
    window.dispatchEvent(new Event("byq:approvals-changed"));
  }
  const terminalRunEvent = ["session.result", "session.failed", "session.result.discarded"].includes(event.kind)
    || (event.kind === "session.cancelled" && event.payload.mode !== "soft");
  const eventRunId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
  const matchesSoftCancelledRun = softCancelPending.value
    && Boolean(softCancelRunId.value)
    && eventRunId === softCancelRunId.value
    && terminalRunEvent;
  const matchesActiveRun = !activeRunId.value || !eventRunId || eventRunId === activeRunId.value;
  const matchesDiscardedRun = event.kind !== "session.result.discarded"
    || !activeRunId.value || eventRunId === activeRunId.value;
  if (terminalRunEvent && matchesActiveRun && matchesDiscardedRun
      && (!localRunStartedAt.value || Boolean(activeRunId.value)
        || (!eventRunId && !agent.events.some(current => current.kind === "session.started"
          && typeof current.payload.run_id === "string" && current.payload.run_id)))) {
    localRunStartedAt.value = "";
    stopping.value = false;
    stopReconciliation();
    activeRunId.value = "";
  }
  if (matchesSoftCancelledRun) {
    softCancelPending.value = false;
    softCancelRunId.value = "";
    if (error.value === softCancelWaitingMessage) error.value = "";
  }
  if (event.kind === "agent.output.delta" && typeof event.payload.delta === "string") {
    // A replayed earlier delta belongs to its earlier run. Durable history
    // reconciliation will place it beside the original question.
    const latestStart = agent.events.reduce((sequence, current) =>
      current.kind === "session.started" ? Math.max(sequence, current.sequence) : sequence, -1);
    if (event.sequence < latestStart) return;
    const last = agent.messages[agent.messages.length - 1];
    const runId = activeRunId.value;
    const lastRunId = last?.role === "agent" ? agentMessageRunIds.get(toRaw(last)) ?? "" : "";
    if (runId && last?.role === "agent" && lastRunId === runId) last.text += event.payload.delta;
    else {
      const message: AgentMessage = { role: "agent", text: event.payload.delta, createdAt: event.timestamp };
      if (runId) agentMessageRunIds.set(toRaw(message), runId);
      agent.addMessage(message);
    }
  }
  if (event.kind === "session.result" && matchesActiveRun && matchesDiscardedRun) {
    researchPreparationPanel.value?.refreshAfterAgentResult?.();
  }
  void nextTick(() => scrollConversation("smooth"));
}

function reconnectDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, milliseconds);
    signal.addEventListener("abort", () => { clearTimeout(timer); resolve(); }, { once: true });
  });
}

// Refresh durable messages after a stream reconnect or a background completion.
// Never replace an in-flight local submission with an older catalog snapshot.
async function refreshDurableHistory(
  sessionId: string, generation: number, snapshot?: Awaited<ReturnType<typeof getAgentSession>>,
): Promise<boolean> {
  if (historyRefresh || busy.value || localRunStartedAt.value || !sessionId || viewDisposed
      || generation !== conversationGeneration || sessionId !== agent.activeSessionId
      || (typeof document !== "undefined" && document.visibilityState !== "visible")) return false;
  const revision = inputRevision;
  const traceId = activeSession.value?.trace_id;
  const task = (async () => {
    const replay = snapshot ?? await getAgentSession(sessionId, auth.token);
    if (viewDisposed || generation !== conversationGeneration || sessionId !== agent.activeSessionId
        || replay.conversation.session_id !== sessionId
        || (traceId && replay.conversation.trace_id !== traceId) || revision !== inputRevision
        || busy.value || localRunStartedAt.value) return false;
    for (const event of [...replay.events].sort((a, b) => a.sequence - b.sequence)) {
      if (event.session_id === sessionId && event.trace_id === replay.conversation.trace_id) handleEvent(event, generation);
    }
    if (busy.value || localRunStartedAt.value || generation !== conversationGeneration) return false;
    const messages = replayMessages(replay.messages, agent.events);
    // An older catalog response must never remove a newer input or answer.
    // Match multiplicities to preserve repeated questions and answer fragments.
    const remaining = [...messages];
    for (const current of agent.messages) {
      const index = remaining.findIndex(candidate => candidate.role === current.role
        && (candidate.text === current.text || (current.role === "agent" && candidate.text.startsWith(current.text))));
      if (index < 0) return false;
      remaining.splice(index, 1);
    }
    rememberOutputs(replay.messages);
    agent.hydrateSession(sessionId, messages, agent.events);
    return true;
  })();
  historyRefresh = task;
  try { return await task; } catch { return false; }
  finally { if (historyRefresh === task) historyRefresh = null; }
}

function refreshCompletedResearch() {
  const sessionId = agent.activeSessionId;
  const generation = conversationGeneration;
  const retry = async (attempt: number) => {
    if (generation !== conversationGeneration || sessionId !== agent.activeSessionId || viewDisposed) return;
    if (await refreshDurableHistory(sessionId, generation)) return;
    const delay = [1000, 5000, 15000][attempt];
    if (delay) historyRetryTimers.push(setTimeout(() => { void retry(attempt + 1); }, delay));
  };
  void retry(0);
}

async function replayMissedEvents(sessionId: string, generation: number): Promise<number> {
  if (streamEvidenceUnavailableGeneration === generation) return 0;
  const traceId = activeSession.value?.trace_id;
  const replay = await getAgentSession(sessionId, auth.token);
  if (generation !== conversationGeneration || sessionId !== agent.activeSessionId
      || replay.conversation.session_id !== sessionId || (traceId && replay.conversation.trace_id !== traceId)
      || streamEvidenceUnavailableGeneration === generation) return 0;
  let maximum = 0;
  for (const event of [...replay.events].sort((left, right) => left.sequence - right.sequence)) {
    maximum = Math.max(maximum, event.sequence);
    handleEvent(event, generation);
  }
  void refreshDurableHistory(sessionId, generation, replay);
  return maximum;
}

async function maintainStream(
  sessionId: string,
  afterSequence: number,
  generation: number,
  controller: AbortController,
) {
  let cursor = afterSequence;
  let delay = 500;
  while (!controller.signal.aborted && generation === conversationGeneration) {
    try {
      await streamWorkflowEvents(sessionId, auth.token, (event) => {
        cursor = Math.max(cursor, event.sequence);
        delay = 500;
        lastStreamEventAt = Date.now();
        handleEvent(event, generation);
      }, String(cursor), controller.signal);
    } catch (exc) {
      if (controller.signal.aborted || generation !== conversationGeneration) return;
      if (exc instanceof AgentRequestError && exc.status === 409
          && exc.message === "runtime adapter evidence is unavailable") {
        streamEvidenceUnavailableGeneration = generation;
        stopStream();
        stopReconciliation();
        ElMessage.warning("当前运行记录尚未核清，历史已保留。");
        return;
      }
      if (exc instanceof AgentRequestError && [401, 403, 404, 410].includes(exc.status)) return;
      if (exc instanceof AgentRequestError && terminalSessionCodes.has(exc.code ?? "")) {
        if (exc.code === "agent_session_interrupted") {
          const newer = agent.events.find(event => event.kind === "session.reattached"
            && event.session_id === sessionId && event.trace_id === activeSession.value?.trace_id
            && event.sequence > cursor);
          if (newer) {
            cursor = newer.sequence;
            continue;
          }
          interruptedStreamCursor = cursor;
        }
        terminalSessionId.value = sessionId;
        error.value = terminalSessionMessage;
        stopReconciliation();
        return;
      }
    }
    try {
      cursor = Math.max(cursor, await replayMissedEvents(sessionId, generation));
    } catch {
      delay = Math.min(delay * 2, 5_000);
    }
    await reconnectDelay(delay, controller.signal);
  }
}

function startStream(sessionId: string, afterSequence: number, generation: number) {
  stopStream();
  const controller = new AbortController();
  streamController = controller;
  lastStreamEventAt = Date.now();
  void maintainStream(sessionId, afterSequence, generation, controller);
}

function scheduleRunReconciliation(sessionId: string, generation: number) {
  stopReconciliation();
  if (!localRunStartedAt.value || streamEvidenceUnavailableGeneration === generation) return;
  reconciliationTimer = setTimeout(async () => {
    reconciliationTimer = null;
    if (generation !== conversationGeneration || sessionId !== agent.activeSessionId || !localRunStartedAt.value
        || streamEvidenceUnavailableGeneration === generation) return;
    if (Date.now() - lastStreamEventAt >= 10_000) {
      try { await replayMissedEvents(sessionId, generation); }
      catch { /* the live stream remains primary; the next bounded poll retries */ }
    }
    if (localRunStartedAt.value && streamEvidenceUnavailableGeneration !== generation) {
      scheduleRunReconciliation(sessionId, generation);
    }
  }, 5_000);
}

async function openSession(sessionId: string, updateRoute = true, strictRequest = false, creating = false) {
  const generation = ++conversationGeneration;
  if (!creating) busy.value = false;
  stopStream(); stopReconciliation();
  for (const timer of historyRetryTimers) clearTimeout(timer);
  historyRetryTimers = [];
  localRunStartedAt.value = ""; stopping.value = false;
  softCancelPending.value = false; softCancelRunId.value = ""; activeRunId.value = "";
  terminalSessionId.value = "";
  interruptedStreamCursor = null;
  persistedOutputs.clear();
  if (strictRequest) {
    requestedSessionUnavailable.value = true;
    agent.clearActiveSession();
  } else {
    requestedSessionUnavailable.value = false;
  }
  loading.value = true; error.value = "";
  try {
    const replay = await getAgentSession(sessionId, auth.token);
    if (generation !== conversationGeneration) return;
    requestedSessionUnavailable.value = false;
    agent.replaceSession({ ...replay.conversation, session_id: sessionId });
    rememberOutputs(replay.messages);
    agent.hydrateSession(sessionId, replayMessages(replay.messages, replay.events), replay.events);
    for (const event of [...replay.events].sort((left, right) => left.sequence - right.sequence)) {
      if (event.kind === "session.started") {
        activeRunId.value = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
      }
      if (event.kind === "session.cancelled" && event.payload.mode === "soft") {
        softCancelPending.value = true;
        softCancelRunId.value = typeof event.payload.run_id === "string" ? event.payload.run_id : activeRunId.value;
      }
      const terminal = ["session.result", "session.failed", "session.result.discarded"].includes(event.kind)
        || (event.kind === "session.cancelled" && event.payload.mode !== "soft");
      const runId = typeof event.payload.run_id === "string" ? event.payload.run_id : "";
      if (terminal && softCancelPending.value && softCancelRunId.value && runId === softCancelRunId.value) {
        softCancelPending.value = false; softCancelRunId.value = "";
      }
      const matchesActiveRun = !activeRunId.value || !runId || runId === activeRunId.value;
      const matchesDiscardedRun = event.kind !== "session.result.discarded"
        || !activeRunId.value || runId === activeRunId.value;
      if (terminal && matchesActiveRun && matchesDiscardedRun) activeRunId.value = "";
    }
    if (replay.events.some((event) => event.kind === "session.closed"
      || (event.kind === "session.cancelled" && event.payload.mode === "hard"))) {
      terminalSessionId.value = sessionId;
      error.value = terminalSessionMessage;
    }
    if (replay.conversation.execution_state === "isolated") {
      terminalSessionId.value = sessionId;
      error.value = "此会话已隔离，历史消息仍可查看。请核实已提交业务的状态后新建会话。";
    }
    if (updateRoute) await router.replace({ path: "/agent", query: { session: sessionId } });
    if (generation !== conversationGeneration) return;
    const lastSequence = replay.events.reduce((maximum, event) => Math.max(maximum, event.sequence), 0);
    if (terminalSessionId.value !== sessionId) startStream(sessionId, lastSequence, generation);
    await nextTick();
    scrollConversation();
    return generation;
  } catch (exc) {
    if (generation === conversationGeneration) {
      if (strictRequest) {
        requestedSessionUnavailable.value = true;
        agent.clearActiveSession();
        error.value = "无法打开此会话。它可能不存在或你无权访问。请从历史会话中选择，或新建会话。";
      } else {
        error.value = exc instanceof Error ? exc.message : "会话加载失败";
      }
    }
  } finally { if (generation === conversationGeneration) loading.value = false; }
}

function startNewSession(preservePrompt = false) {
  conversationGeneration += 1;
  busy.value = false;
  stopStream(); stopReconciliation();
  localRunStartedAt.value = ""; stopping.value = false; loading.value = false; error.value = "";
  requestedSessionUnavailable.value = false;
  softCancelPending.value = false; softCancelRunId.value = ""; activeRunId.value = "";
  terminalSessionId.value = "";
  interruptedStreamCursor = null;
  persistedOutputs.clear();
  agent.clearActiveSession();
  if (!preservePrompt) prompt.value = "";
}

async function refreshCatalog() {
  const response = await listAgentSessions(auth.token, { limit: 100 });
  agent.replaceSessions(response.sessions);
}

async function loadHistory() {
  const response = await listAgentSessions(auth.token, { status: historyStatus.value, search: historySearch.value, limit: 50 });
  historyItems.value = response.sessions; historyTotal.value = response.total;
  selectedHistoryIds.value = new Set(
    [...selectedHistoryIds.value].filter((sessionId) => response.sessions.some((item) => item.session_id === sessionId)),
  );
}

async function showHistory() {
  historyOpen.value = true;
  try { await loadHistory(); }
  catch (exc) { error.value = exc instanceof Error ? exc.message : "历史会话加载失败"; }
}

async function historyAction(session: AgentSession, action: "pin" | "rename" | "archive" | "restore") {
  let payload: { title?: string; pinned?: boolean; status?: "active" | "archived" };
  if (action === "rename") {
    const result = await ElMessageBox.prompt("输入新的会话标题", "重命名会话", { inputValue: session.title ?? "" });
    payload = { title: result.value.trim() };
  } else if (action === "pin") payload = { pinned: !session.pinned };
  else payload = { status: action === "archive" ? "archived" : "active" };
  await updateAgentSession(session.session_id, payload, auth.token);
  await Promise.all([refreshCatalog(), loadHistory()]);
  ElMessage.success(action === "restore" ? "会话已恢复" : action === "archive" ? "会话已归档" : "会话已更新");
}

async function deleteHistorySession(session: AgentSession) {
  await ElMessageBox.confirm(
    `永久删除会话“${session.title || "新投研对话"}”？删除后无法恢复。`,
    "删除会话",
    { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" },
  );
  const wasActive = agent.activeSessionId === session.session_id;
  await deleteAgentSession(session.session_id, auth.token);
  agent.removeSession(session.session_id);
  if (wasActive) {
    startNewSession();
    await router.replace({ path: "/agent" });
  }
  await Promise.all([refreshCatalog(), loadHistory()]);
  ElMessage.success("会话已删除");
}

function toggleHistorySelection(sessionId: string, selected: boolean) {
  const next = new Set(selectedHistoryIds.value);
  if (selected) next.add(sessionId);
  else next.delete(sessionId);
  selectedHistoryIds.value = next;
}

function toggleAllHistory(selected: boolean) {
  selectedHistoryIds.value = selected ? new Set(historyItems.value.map((item) => item.session_id)) : new Set();
}

async function batchArchiveHistory() {
  const sessions = historyItems.value.filter((item) => selectedHistoryIds.value.has(item.session_id));
  if (!sessions.length) return;
  const target = historyStatus.value === "active" ? "archived" : "active";
  await ElMessageBox.confirm(
    `${target === "archived" ? "归档" : "恢复"}选中的 ${sessions.length} 个会话？`,
    target === "archived" ? "批量归档" : "批量恢复",
  );
  historyBatchBusy.value = true;
  try {
    const results = await Promise.allSettled(
      sessions.map((session) => updateAgentSession(session.session_id, { status: target }, auth.token)),
    );
    const failedIds = sessions.filter((_, index) => results[index].status === "rejected").map((item) => item.session_id);
    selectedHistoryIds.value = new Set(failedIds);
    await Promise.all([refreshCatalog(), loadHistory()]);
    if (failedIds.length) ElMessage.warning(`${sessions.length - failedIds.length} 个会话已更新，${failedIds.length} 个失败，请重试`);
    else ElMessage.success(target === "archived" ? "所选会话已归档" : "所选会话已恢复");
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "批量更新会话失败";
  } finally { historyBatchBusy.value = false; }
}

async function batchDeleteHistory() {
  const sessions = historyItems.value.filter((item) => selectedHistoryIds.value.has(item.session_id));
  if (!sessions.length) return;
  await ElMessageBox.confirm(
    `永久删除选中的 ${sessions.length} 个会话？删除后无法恢复。`,
    "批量删除会话",
    { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" },
  );
  historyBatchBusy.value = true;
  try {
    const results = await Promise.allSettled(
      sessions.map((session) => deleteAgentSession(session.session_id, auth.token)),
    );
    const deletedIds = new Set(sessions.filter((_, index) => results[index].status === "fulfilled").map((item) => item.session_id));
    const failedIds = sessions.filter((_, index) => results[index].status === "rejected").map((item) => item.session_id);
    const activeDeleted = deletedIds.has(agent.activeSessionId);
    for (const sessionId of deletedIds) agent.removeSession(sessionId);
    if (activeDeleted) {
      startNewSession();
      await router.replace({ path: "/agent" });
    }
    selectedHistoryIds.value = new Set(failedIds);
    await Promise.all([refreshCatalog(), loadHistory()]);
    if (failedIds.length) ElMessage.warning(`${deletedIds.size} 个会话已删除，${failedIds.length} 个失败，请重试`);
    else ElMessage.success("所选会话已删除");
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "批量删除会话失败";
  } finally { historyBatchBusy.value = false; }
}

function navigateCard(event: WorkflowCardEvent) {
  void router.push(workflowCardDestination(event, agent.activeSessionId));
}

const retryableOutcome = computed(() => {
  const last = outcomes.value.at(-1);
  return last?.retryInSession && !last.laterTurnStarted && last.key !== attemptedRetry.value
    && replayRun.value.failureCode === "model-initial-connection-failed" && !sessionContinuationBlocked.value
    ? last : undefined;
});

async function send(value = prompt.value, retrySequence?: number) {
  const content = value.trim();
  // A late initial catalog can still change the target conversation.
  if (!initialized.value || !content || busy.value || loading.value || requestedSessionUnavailable.value || runActive.value || softCancelPending.value) return;
  if (agent.activeSessionId && terminalSessionId.value === agent.activeSessionId) {
    error.value = terminalSessionMessage;
    return;
  }
  error.value = ""; busy.value = true; inputRevision++;
  let pendingMessage: AgentMessage | undefined;
  let pendingSession = agent.activeSessionId;
  let generation = conversationGeneration;
  const stillCurrent = () => !viewDisposed && generation === conversationGeneration
    && pendingSession === agent.activeSessionId;
  try {
    if (!pendingSession) {
      const session = await createAgentSession(auth.token);
      if (!stillCurrent()) return;
      pendingSession = session.session_id;
      agent.addSession(session);
      const opening = openSession(pendingSession, true, false, true);
      generation = conversationGeneration;
      if (await opening !== generation || !stillCurrent() || sessionContinuationBlocked.value) return;
    }
    if (replayRun.value.failed && replayRun.value.failureCode !== budgetExhaustedCode) {
      await resumeSession(pendingSession, auth.token);
      if (!stillCurrent() || sessionContinuationBlocked.value) return;
    }
    if (retrySequence !== undefined) {
      const outcome = retryableOutcome.value;
      if (outcome?.sequence !== retrySequence || runActive.value || prompt.value.trim()) return;
      // Claim the control before posting, including when the response is lost.
      attemptedRetry.value = outcome.key;
    }
    pendingMessage = { role: "user", text: content, createdAt: new Date().toISOString() };
    agent.addMessage(pendingMessage);
    localRunStartedAt.value = new Date().toISOString();
    if (retrySequence === undefined) await submitTurn(pendingSession, content, auth.token);
    else await submitTurn(pendingSession, content, auth.token, retrySequence);
    if (!stillCurrent()) return;
    scheduleRunReconciliation(pendingSession, generation);
    if (prompt.value === value) prompt.value = "";
    await refreshCatalog();
  } catch (exc) {
    if (!stillCurrent()) return;
    if (exc instanceof AgentRequestError && terminalSessionCodes.has(exc.code ?? "")
        && agent.activeSessionId === pendingSession) {
      interruptedStreamCursor = null;
      terminalSessionId.value = pendingSession;
      stopStream();
      stopReconciliation();
      error.value = pendingMessage && exc.code === "agent_session_recovery_blocked"
        ? "消息已保存。当前会话无法安全接续，历史仍可查看。核实业务状态后请新建会话。"
        : terminalSessionMessage;
    }
    if (exc instanceof AgentRequestError && exc.status === 409
        && savedPromptConflictCodes.has(exc.code ?? "")
        && pendingMessage && agent.activeSessionId === pendingSession) {
      // These codes are emitted after the catalog confirms the message write.
      // Keep the visible message, and avoid inviting a duplicate submission.
      prompt.value = "";
    }
    if (exc instanceof AgentRequestError && pendingMessage && agent.activeSessionId === pendingSession
        && ((exc.status === 503 && (exc.code === "chat_maintenance" || exc.code === "prompt_not_saved"))
          || (retrySequence !== undefined && exc.status === 409 && exc.code === "agent_retry_draft_unavailable"))) {
      // These exact Product codes guarantee rejection before the durable user
      // write. Do not roll back optimistic messages for ambiguous network loss.
      agent.messages = agent.messages.filter(message => !(message.role === "user"
        && message.createdAt === pendingMessage!.createdAt && message.text === pendingMessage!.text));
    }
    localRunStartedAt.value = "";
    if (!pendingSession || terminalSessionId.value !== pendingSession) {
      error.value = exc instanceof Error ? exc.message : "发送失败";
    }
  }
  finally { if (generation === conversationGeneration) busy.value = false; }
}

async function prepareRetryDraft(terminalSequence: number) {
  if (retryDraftBusy.value || busy.value || runActive.value || prompt.value.trim()) return;
  const sessionId = agent.activeSessionId;
  if (!sessionId) return;
  const generation = conversationGeneration;
  const stillCurrent = () => !viewDisposed && generation === conversationGeneration
    && agent.activeSessionId === sessionId && !runActive.value && !busy.value && !prompt.value.trim()
    && !loading.value && !requestedSessionUnavailable.value
    && outcomes.value.at(-1)?.sequence === terminalSequence && !outcomes.value.at(-1)?.laterTurnStarted;
  const sameSession = retryableOutcome.value?.sequence === terminalSequence;
  if (!stillCurrent() || (!sameSession && !outcomes.value.at(-1)?.retryDraftCandidate)) return;
  retryDraftBusy.value = true;
  try {
    const draft = await getAgentRetryDraft(sessionId, terminalSequence, auth.token);
    if (!stillCurrent() || draft.terminal_sequence !== terminalSequence || !draft.content.trim()) return;
    if (sameSession) {
      if (retryableOutcome.value?.sequence !== terminalSequence) return;
      try {
        await ElMessageBox.confirm(draft.content, "在原会话重新发送这个问题？", {
          confirmButtonText: "确认重试", cancelButtonText: "取消", dangerouslyUseHTMLString: false,
          customClass: "agent-retry-confirm",
        });
      } catch { return; }
      if (!stillCurrent() || retryableOutcome.value?.sequence !== terminalSequence) return;
      const verified = await getAgentRetryDraft(sessionId, terminalSequence, auth.token);
      if (!stillCurrent() || retryableOutcome.value?.sequence !== terminalSequence) return;
      if (verified.terminal_sequence !== terminalSequence || verified.content !== draft.content) {
        ElMessage.warning("原问题已变化，请先核对会话。");
        return;
      }
      await send(verified.content, terminalSequence);
      return;
    }
    const newSession = createRequestId();
    await router.replace({ path: "/agent", query: { new: newSession } });
    await nextTick();
    if (viewDisposed || route.query.new !== newSession || agent.activeSessionId || prompt.value.trim()) return;
    prompt.value = draft.content;
    ElMessage.success("已复制问题。请补充需要沿用的上下文，再发送。");
    await nextTick();
    composerInput.value?.focus?.();
  } catch (exc) {
    if (stillCurrent()) {
      ElMessage.warning(exc instanceof Error ? exc.message : "无法确认上一轮适合重试。");
    }
  } finally { retryDraftBusy.value = false; }
}

async function prepareResearchFollowup(draft: string) {
  if (sessionContinuationBlocked.value) return;
  if (prompt.value.trim()) {
    try {
      await ElMessageBox.confirm(
        "输入框中已有草稿。要保留原内容并在末尾追加续研草稿吗？",
        "保留当前草稿",
        { type: "warning", confirmButtonText: "追加续研草稿", cancelButtonText: "不更改草稿" },
      );
    } catch { return; }
    prompt.value = `${prompt.value.trim()}\n\n${draft}`;
  } else {
    prompt.value = draft;
  }
  await nextTick();
  composerInput.value?.focus?.();
}

function handleComposerKeydown(event: KeyboardEvent) {
  if (event.key !== "Enter" || !event.ctrlKey) return;
  event.preventDefault();
  if (!runActive.value) void send();
}

function applyRouteDraft(value: unknown) {
  if (typeof value !== "string" || !value.trim()) return;
  prompt.value = value.trim().slice(0, 2000);
}

async function retryApprovalContinuation(value: unknown) {
  if (viewDisposed || typeof value !== "string" || !value) return;
  const generation = conversationGeneration;
  const stillCurrent = () => !viewDisposed && generation === conversationGeneration;
  if (approvalContinuationTimer) {
    clearTimeout(approvalContinuationTimer);
    approvalContinuationTimer = null;
  }
  const checks = approvalContinuationChecks.get(value) ?? 0;
  if (checks >= 8) {
    error.value = "审批决定已保存，自动续接核对次数已用尽，请检查原任务状态。";
    return;
  }
  approvalContinuationChecks.set(value, checks + 1);
  try {
    const result = await continueApproval(value);
    if (!stillCurrent()) return;
    if (["outcome_unknown", "needs_attention"].includes(String(result.approval.continuation_status))) {
      error.value = "审批决定已保存，但续接结果尚未确认；不会自动重发，请检查原任务状态。";
      return;
    }
    if (result.approval.continuation_status === "submitted" && agent.activeSessionId) {
      localRunStartedAt.value = new Date().toISOString();
      scheduleRunReconciliation(agent.activeSessionId, conversationGeneration);
      continuationWarningShown = false;
      const { approval: _approval, ...query } = route.query;
      await router.replace({ path: "/agent", query });
      return;
    }
    const delay = result.approval.continuation_status === "submitting" ? 31_000 : 5_000;
    approvalContinuationTimer = setTimeout(() => { if (stillCurrent()) void retryApprovalContinuation(value); }, delay);
  } catch {
    if (!stillCurrent()) return;
    if (!continuationWarningShown) {
      continuationWarningShown = true;
      ElMessage.warning("审批已记录，正在等待原会话可继续执行");
    }
    approvalContinuationTimer = setTimeout(() => { if (stillCurrent()) void retryApprovalContinuation(value); }, 5_000);
  }
}

async function stopCurrentRun() {
  if (!agent.activeSessionId || stopping.value || !runActive.value) return;
  const generation = conversationGeneration;
  const sessionId = agent.activeSessionId;
  stopping.value = true;
  softCancelPending.value = true;
  softCancelRunId.value = activeRunId.value;
  try {
    await cancelSession(sessionId, "soft", auth.token);
    if (generation !== conversationGeneration || sessionId !== agent.activeSessionId) return;
    if (softCancelPending.value) {
      error.value = softCancelWaitingMessage;
      ElMessage.success("已请求停止当前回复；独立后台任务可能稍后接续");
    } else {
      stopping.value = false;
      error.value = "本轮已结算；停止本轮只停止当前回复，独立后台任务可能稍后接续。关闭自动接续可阻止后续事件。";
      ElMessage.success("本轮已停止；独立后台任务可能稍后接续");
    }
  } catch (exc) {
    if (generation !== conversationGeneration || sessionId !== agent.activeSessionId) return;
    error.value = exc instanceof Error ? exc.message : "停止失败";
    // The request outcome may be unknown. Keep the same session, stream and
    // input gate until replay proves whether the original run settled.
    scheduleRunReconciliation(agent.activeSessionId, conversationGeneration);
  }
}

onMounted(async () => {
  clockTimer = setInterval(() => { clock.value = Date.now(); }, 1000);
  applyRouteDraft(route.query.draft);
  const initialRequested = typeof route.query.session === "string" ? route.query.session : "";
  const explicitNew = typeof route.query.new === "string";
  if (initialRequested && !explicitNew) {
    requestedSessionUnavailable.value = true;
    agent.clearActiveSession();
  }
  const bootstrapGeneration = conversationGeneration;
  try {
    await refreshCatalog();
    if (bootstrapGeneration !== conversationGeneration) return;
    const requested = typeof route.query.session === "string" ? route.query.session : "";
    // The composer can already contain input while the initial catalog is loading.
    if (typeof route.query.new === "string") startNewSession(true);
    else if (requested || agent.sessions[0]) {
      const opened = await openSession(requested || agent.sessions[0].session_id, false, Boolean(requested));
      if (opened !== conversationGeneration) return;
    }
    else startNewSession(true);
    await retryApprovalContinuation(route.query.approval);
    if (route.query.history) await showHistory();
  } catch (exc) {
    if (bootstrapGeneration !== conversationGeneration) return;
    if (initialRequested && !explicitNew) {
      requestedSessionUnavailable.value = true;
      agent.clearActiveSession();
      error.value = "无法打开此会话。它可能不存在或你无权访问。请从历史会话中选择，或新建会话。";
    } else {
      error.value = exc instanceof Error ? exc.message : "初始化失败";
    }
  }
  finally { initialized.value = true; }
});
watch(() => route.query.new, (value, previous) => { if (typeof value === "string" && value !== previous) startNewSession(typeof route.query.draft === "string"); });
watch(() => route.query.session, async (value, previous) => {
  if ((initialized.value || loading.value) && typeof value === "string" && value !== previous
      && value !== agent.activeSessionId) await openSession(value, false, true);
});
watch(() => route.query.history, async (value) => { if (initialized.value && value) await showHistory(); });
watch(() => route.query.draft, applyRouteDraft);
watch(() => route.query.approval, retryApprovalContinuation);
watch(historyOpen, (open) => {
  if (open || !route.query.history) return;
  const { history: _history, ...query } = route.query;
  void router.replace({ path: "/agent", query });
});
watch([historyStatus, historySearch], () => { if (historyOpen.value) void loadHistory(); });
onBeforeUnmount(() => {
  viewDisposed = true;
  conversationGeneration += 1;
  stopStream();
  stopReconciliation();
  if (clockTimer) clearInterval(clockTimer);
  for (const timer of historyRetryTimers) clearTimeout(timer);
  historyRetryTimers = [];
  if (approvalContinuationTimer) clearTimeout(approvalContinuationTimer);
});
</script>

<template>
  <section class="conversation-workspace">
    <header class="conversation-header">
      <div><strong>{{ activeSession?.title || "小巴投研对话" }}</strong><small>{{ activeSession ? "研究对话 · 历史自动保存" : "发送第一条消息后保存" }}</small></div>
      <div class="header-actions">
        <el-button text @click="activityOpen = true">活动 <el-badge v-if="activeActivityCount" :value="activeActivityCount" type="info" /></el-button>
      </div>
    </header>
    <p v-if="error" class="page-error">{{ error }}</p>
    <main ref="conversationRef" class="conversation-canvas" aria-live="polite">
      <div v-if="loading" class="conversation-state"><el-skeleton :rows="4" animated /></div>
      <div v-else-if="!timeline.length" class="conversation-empty">
        <div class="xiaoba-mark">小巴</div><h1>今天想研究什么？</h1>
        <p>从一只股票或一个投资想法开始，查看有日期和来源的研究依据。</p>
        <div class="starter-grid">
          <button v-for="starter in starters" :key="starter.id" type="button"
            :data-testid="`research-starter-${starter.id}`" :disabled="starterDisabled"
            @click="prepareStarter(starter.draft)">
            <strong>{{ starter.title }}</strong><span>{{ starter.description }}</span>
          </button>
        </div>
        <p class="starter-hint">{{ prompt.trim() ? "草稿已保留在输入框中，可修改股票和条件后发送。清空输入可重新选择示例。" : "点击示例只填入草稿，不会自动发送。你可以修改股票、条件和研究范围。" }}</p>
        <el-button text @click="router.push('/stock-pool')">从已有股票池继续比较研究</el-button>
      </div>
      <div v-else class="timeline">
        <template v-for="item in timeline" :key="item.key">
          <article v-if="item.type === 'message'" :class="['conversation-message', item.message.role]">
            <span class="message-author" :title="item.message.role === 'user' ? userDisplayName : '小巴'">{{ item.message.role === "user" ? userDisplayName : "小巴" }}</span>
            <div class="message-body">
              <RichMessage v-if="item.message.role === 'agent'" :content="item.message.text" />
              <template v-else>{{ item.message.text }}</template>
            </div>
          </article>
          <article v-else-if="item.type === 'outcome'" class="conversation-message run-failure" aria-label="历史运行记录">
            <span class="message-author">运行记录</span>
            <div class="message-body">
              <details>
              <summary>{{ item.outcome.summary }}</summary>
              <div>{{ item.outcome.message }}</div>
              <small class="failure-diagnostic">诊断编号：{{ item.outcome.diagnosticId }}</small>
              <el-button v-if="item.outcome.retryDraftCandidate && !item.outcome.laterTurnStarted
                  && item.outcome.sequence === outcomes.at(-1)?.sequence"
                text data-testid="research-retry-draft" :loading="retryDraftBusy"
                :disabled="busy || runActive || Boolean(prompt.trim())"
                @click="prepareRetryDraft(item.outcome.sequence)">带到新会话重试</el-button>
              <small><time :datetime="item.outcome.timestamp">{{ new Date(item.outcome.timestamp).toLocaleString() }}</time><span v-if="item.outcome.laterTurnStarted"> · 后续已发起新一轮（不表示原任务已完成）</span></small>
              </details>
              <el-button v-if="item.outcome.key === retryableOutcome?.key"
                text type="primary" data-testid="retry-in-session" :loading="retryDraftBusy"
                :disabled="busy || loading || runActive || Boolean(prompt.trim())"
                @click="prepareRetryDraft(item.outcome.sequence)">在原会话重试</el-button>
            </div>
          </article>
          <WorkflowCard v-else :event="item.card" @navigate="navigateCard" />
        </template>
        <article v-if="processingVisible" class="conversation-message agent assistant-processing" role="status" aria-live="polite">
          <span class="message-author">小巴</span>
          <div class="thinking-status">
            <button type="button" class="thinking-summary" :aria-label="processingLabel + '，查看活动'" @click="activityOpen = true">
              <span class="thinking-spark" aria-hidden="true"><i></i><i></i><i></i></span>
              <strong>{{ processingLabel }}</strong>
              <span aria-hidden="true">›</span>
            </button>
          </div>
        </article>
      </div>
      <ResearchReceiptPanel v-if="agent.activeSessionId" :conversation-id="agent.activeSessionId" />
    </main>
    <ResearchDataPreparationPanel
      v-if="agent.activeSessionId"
      ref="researchPreparationPanel"
      :key="`${auth.user?.subject ?? 'user'}:${agent.activeSessionId}`"
      :conversation-id="agent.activeSessionId"
      :owner-key="auth.user?.subject ?? ''"
      :enabled="hasResearchAnswer && !runActive && !requestedSessionUnavailable"
      :observe="!requestedSessionUnavailable"
      :can-continue="!sessionContinuationBlocked"
      @continue="prepareResearchFollowup"
      @completed="refreshCompletedResearch"
    />
    <footer class="composer-wrap">
      <form class="agent-composer" @submit.prevent="send()">
        <el-input ref="composerInput" v-model="prompt" class="composer-input" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" placeholder="向小巴描述你的投研问题…" :disabled="loading || requestedSessionUnavailable || sessionContinuationBlocked" @keydown="handleComposerKeydown" />
        <el-button
          v-if="runActive"
          class="composer-action composer-stop"
          circle
          :loading="stopping"
          aria-label="停止本轮"
          title="停止本轮"
          @click="stopCurrentRun"
        ><span class="stop-square" aria-hidden="true"></span></el-button>
        <el-button v-else class="composer-action" type="primary" :loading="busy" :disabled="!initialized || !prompt.trim() || loading || requestedSessionUnavailable || sessionContinuationBlocked" @click="send()">发送</el-button>
      </form>
    </footer>
    <el-drawer v-model="activityOpen" title="活动与执行上下文" size="min(440px, 92vw)">
      <p v-if="runActive" class="activity-time">本轮已用时 {{ elapsedLabel }}</p>
      <p v-if="runActive && waiting" class="activity-time">收到等待提示时，距上次活动 {{ waiting.quiet }} 秒。等待不代表有新进展。</p>
      <AgentActivityPanel :activities="activities" />
      <el-button v-if="researchPreparationPanel?.manualToolsAvailable" text @click="openResearchPreparation">
        准备研究数据
      </el-button>
    </el-drawer>
    <el-drawer v-model="historyOpen" title="历史会话" size="min(520px, 94vw)">
      <div class="history-tools"><el-input v-model="historySearch" clearable placeholder="搜索标题或最近消息" />
        <el-segmented v-model="historyStatus" :options="[{ label: '进行中', value: 'active' }, { label: '已归档', value: 'archived' }]" /></div>
      <div class="history-batch-bar">
        <el-checkbox :model-value="allHistorySelected" :indeterminate="selectedHistoryIds.size > 0 && !allHistorySelected" @change="toggleAllHistory(Boolean($event))">全选当前列表</el-checkbox>
        <span class="history-count">共 {{ historyTotal }} 个会话 · 已选 {{ selectedHistoryIds.size }} 个</span>
        <el-button size="small" :disabled="!selectedHistoryIds.size" :loading="historyBatchBusy" @click="batchArchiveHistory">{{ historyStatus === "active" ? "批量归档" : "批量恢复" }}</el-button>
        <el-button size="small" type="danger" plain :disabled="!selectedHistoryIds.size" :loading="historyBatchBusy" @click="batchDeleteHistory">批量删除</el-button>
      </div>
      <div class="history-catalog">
        <article v-for="session in historyItems" :key="session.session_id" class="history-item">
          <el-checkbox :model-value="selectedHistoryIds.has(session.session_id)" :aria-label="`选择会话 ${session.title || '新投研对话'}`" @change="toggleHistorySelection(session.session_id, Boolean($event))" />
          <button type="button" @click="historyOpen = false; openSession(session.session_id)"><strong>{{ session.title || "新投研对话" }}</strong>
            <span>{{ session.last_message_preview || "尚未发送消息" }}</span><small>{{ session.message_count || 0 }} 条消息 · {{ session.updated_at?.slice(0, 16).replace('T', ' ') }}</small></button>
          <el-dropdown trigger="click"><el-button text>···</el-button><template #dropdown><el-dropdown-menu>
            <el-dropdown-item @click="historyAction(session, 'pin')">{{ session.pinned ? "取消置顶" : "置顶" }}</el-dropdown-item>
            <el-dropdown-item @click="historyAction(session, 'rename')">重命名</el-dropdown-item>
            <el-dropdown-item v-if="historyStatus === 'active'" divided @click="historyAction(session, 'archive')">归档</el-dropdown-item>
            <el-dropdown-item v-else @click="historyAction(session, 'restore')">恢复</el-dropdown-item>
            <el-dropdown-item divided @click="deleteHistorySession(session)">删除</el-dropdown-item>
          </el-dropdown-menu></template></el-dropdown>
        </article><el-empty v-if="!historyItems.length" description="没有匹配的会话" />
      </div>
    </el-drawer>
  </section>
</template>

<style scoped>
:global(.agent-retry-confirm .el-message-box__message) {
  max-height: 50vh;
  overflow: auto;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}
.failure-diagnostic { display: block; overflow-wrap: anywhere; margin-top: .4rem; }
.conversation-workspace { display: flex; flex-direction: column; height: 100%; min-height: 0; min-width: 0; }
.conversation-header, .composer-wrap { flex: none; }
.conversation-canvas { flex: 1 1 0; }
.run-failure summary { color: var(--byq-text); cursor: pointer; font-size: 13px; }
.run-failure details { color: var(--byq-text-muted); font-size: 12px; white-space: normal; }
.run-failure details[open] summary { margin-bottom: .4rem; }
.activity-time { color: var(--byq-text-muted); font-size: 13px; margin: 0 0 .7rem; }
.conversation-header { align-items: center; backdrop-filter: blur(10px); background: color-mix(in srgb, var(--byq-surface) 92%, transparent); border-bottom: 1px solid var(--byq-border-subtle); display: flex; justify-content: space-between; padding: .7rem 1.2rem; z-index: 2; }
.conversation-header > div:first-child { display: grid; gap: .15rem; } .conversation-header strong { color: var(--byq-text); font-size: 14px; } .conversation-header small { color: var(--byq-text-soft); font-size: 10px; }
.header-actions { align-items: center; display: flex; gap: .15rem; }
.conversation-canvas { min-height: 0; overflow-y: auto; padding: 2.2rem max(1rem, calc((100% - 860px) / 2)); }
.conversation-empty { margin: clamp(2rem, 9vh, 7rem) auto 0; max-width: 720px; text-align: center; }
.xiaoba-mark { align-items: center; background: var(--byq-brand-fill); border-radius: 18px; color: var(--byq-on-brand-fill); display: inline-flex; font-size: 13px; font-weight: 900; height: 56px; justify-content: center; width: 56px; }
.conversation-empty h1 { color: var(--byq-text); font-size: clamp(24px, 3vw, 34px); margin: 1rem 0 .55rem; }.conversation-empty p { color: var(--byq-text-muted); line-height: 1.7; margin: 0 auto 1.4rem; max-width: 620px; }
.starter-grid { display: grid; gap: .65rem; grid-template-columns: repeat(2, minmax(0, 1fr)); }.starter-grid button { background: var(--byq-surface); border: 1px solid var(--byq-border); border-radius: var(--byq-radius); color: var(--byq-text-muted); cursor: pointer; line-height: 1.5; padding: .85rem; text-align: left; }.starter-grid button:hover { border-color: var(--byq-brand); color: var(--byq-text); }
.timeline { display: grid; gap: 1.15rem; margin: 0 auto; max-width: 860px; }.conversation-message { display: grid; gap: .7rem; grid-template-columns: minmax(42px, max-content) minmax(0, 1fr); }.message-author { align-items: center; background: var(--byq-surface-muted); border-radius: 12px; color: var(--byq-text-muted); display: flex; font-size: 11px; font-weight: 850; height: 36px; justify-content: center; max-width: 96px; min-width: 36px; overflow: hidden; padding: 0 7px; text-overflow: ellipsis; white-space: nowrap; }.conversation-message.agent .message-author { background: var(--byq-brand-fill); color: var(--byq-on-brand-fill); width: 36px; }.message-body { color: var(--byq-text); line-height: 1.75; padding: .35rem 0; white-space: pre-wrap; }.conversation-message.user .message-body { background: var(--byq-brand-soft); border-radius: 16px; justify-self: start; padding: .7rem .9rem; }
.starter-grid button strong, .starter-grid button span { display: block; }
.starter-grid button strong { color: var(--byq-text); margin-bottom: .3rem; }
.starter-grid button span { font-size: 12px; }
.starter-grid button:disabled { cursor: default; opacity: .6; }
.conversation-empty .starter-hint { font-size: 12px; margin: .9rem auto .25rem; }
.thinking-status { align-items: flex-start; display: grid; gap: .15rem; padding: .35rem 0; }.thinking-summary { align-items: center; background: transparent; border: 0; color: var(--byq-text-muted); cursor: pointer; display: flex; font: inherit; gap: .55rem; padding: 0; text-align: left; }.thinking-summary strong { color: var(--byq-text); font-size: 13px; }.thinking-summary > span:last-child, .thinking-status small { color: var(--byq-text-soft); font-size: 11px; }.thinking-spark { align-items: center; display: inline-flex; gap: 3px; height: 16px; }.thinking-spark i { animation: thinking-dot 1.15s ease-in-out infinite; background: var(--byq-brand); border-radius: 50%; display: block; height: 5px; width: 5px; }.thinking-spark i:nth-child(2) { animation-delay: .16s; }.thinking-spark i:nth-child(3) { animation-delay: .32s; }
.composer-wrap { background: linear-gradient(transparent, var(--byq-bg) 22%); padding: 1rem max(1rem, calc((100% - 860px) / 2)) 1.2rem; }.agent-composer { align-items: center; background: var(--byq-surface); border: 1px solid var(--byq-border); border-radius: 18px; box-shadow: var(--byq-shadow-sm); display: flex; gap: .65rem; padding: .65rem .7rem .65rem .9rem; }.composer-input { flex: 1; min-width: 0; }.agent-composer :deep(.el-textarea__inner) { box-shadow: none; line-height: 1.55; padding: .35rem 0; resize: none; }.composer-action { align-self: center; flex: 0 0 auto; margin-left: 0; }
.composer-stop { background: var(--byq-text); border-color: var(--byq-text); color: var(--byq-surface); }.stop-square { background: currentColor; border-radius: 2px; display: block; height: 10px; width: 10px; }
@keyframes thinking-dot { 0%, 60%, 100% { opacity: .28; transform: translateY(0); } 30% { opacity: 1; transform: translateY(-3px); } }
.history-tools { display: grid; gap: .75rem; }.history-batch-bar { align-items: center; display: flex; flex-wrap: wrap; gap: .45rem; margin: .75rem 0; }.history-count { color: var(--byq-text-soft); flex: 1; font-size: 11px; min-width: 130px; }.history-catalog { display: grid; gap: .55rem; }.history-item { align-items: center; border: 1px solid var(--byq-border-subtle); border-radius: var(--byq-radius-sm); display: flex; gap: .25rem; padding: .35rem .5rem .35rem .75rem; }.history-item > button { background: transparent; border: 0; cursor: pointer; display: grid; flex: 1; gap: .25rem; min-width: 0; padding: .35rem; text-align: left; }.history-item strong, .history-item span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }.history-item span, .history-item small { color: var(--byq-text-soft); }.conversation-state { margin: 2rem auto; max-width: 860px; }
@media (max-width: 760px) { .conversation-header { align-items: flex-start; padding: .6rem .7rem; }.conversation-header small { display: none; }.conversation-header > div:first-child { min-width: 0; }.conversation-header strong { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }.conversation-canvas { padding: 1.2rem .7rem; }.starter-grid { grid-template-columns: 1fr; }.conversation-message { gap: .4rem; grid-template-columns: minmax(32px, max-content) minmax(0, 1fr); }.message-author { border-radius: 9px; height: 28px; max-width: 72px; min-width: 28px; }.conversation-message.agent .message-author { width: 28px; }.composer-wrap { padding: .75rem .7rem; } }
@media (prefers-reduced-motion: reduce) { .thinking-spark i { animation: none; opacity: 1; } }
</style>
