import { createPinia, setActivePinia } from "pinia";
import { flushPromises, shallowMount } from "@vue/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent } from "vue";
import ElementPlus, { ElMessageBox } from "element-plus";
import { AgentRequestError } from "@/api/agent";
import AgentView from "./AgentView.vue";
import { useAgentStore } from "@/stores/agent";
import { useAuthStore } from "@/stores/auth";

const submitTurn = vi.fn();
const cancelSession = vi.fn();
const resumeSession = vi.fn();
const getAgentSession = vi.fn();
const getAgentRetryDraft = vi.fn();
const createAgentSession = vi.fn();
const deleteAgentSession = vi.fn();
const listAgentSessions = vi.fn();
const updateAgentSession = vi.fn();
const continueApproval = vi.fn();
const streamWorkflowEvents = vi.fn();
const routerHarness = vi.hoisted(() => ({
  route: { path: "/agent", query: {} as Record<string, unknown> },
  proxy: null as any,
  replace: vi.fn(),
  push: vi.fn(),
}));

vi.mock("@/api/research", () => ({ continueApproval: (...args: unknown[]) => continueApproval(...args) }));

vi.mock("vue-router", async () => {
  const { reactive } = await import("vue");
  routerHarness.replace.mockImplementation((location: { path: string; query?: Record<string, unknown> }) => {
    routerHarness.route.path = location.path;
    routerHarness.route.query = location.query ?? {};
    routerHarness.proxy.path = location.path;
    routerHarness.proxy.query = { ...routerHarness.route.query };
    return Promise.resolve();
  });
  return {
    useRoute: () => {
      routerHarness.proxy = reactive({ path: routerHarness.route.path, query: { ...routerHarness.route.query } });
      return routerHarness.proxy;
    },
    useRouter: () => ({ replace: routerHarness.replace, push: routerHarness.push }),
  };
});

vi.mock("@/api/agent", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/api/agent")>(),
  cancelSession: (...args: unknown[]) => cancelSession(...args),
  createAgentSession: (...args: unknown[]) => createAgentSession(...args),
  deleteAgentSession: (...args: unknown[]) => deleteAgentSession(...args),
  getAgentSession: (...args: unknown[]) => getAgentSession(...args),
  getAgentRetryDraft: (...args: unknown[]) => getAgentRetryDraft(...args),
  listAgentSessions: (...args: unknown[]) => listAgentSessions(...args),
  resumeSession: (...args: unknown[]) => resumeSession(...args),
  streamWorkflowEvents: (...args: unknown[]) => streamWorkflowEvents(...args),
  submitTurn: (...args: unknown[]) => submitTurn(...args),
  updateAgentSession: (...args: unknown[]) => updateAgentSession(...args),
}));

describe("AgentView", () => {
  beforeEach(() => {
    routerHarness.route.path = "/agent";
    routerHarness.route.query = {};
    routerHarness.proxy = null;
    routerHarness.replace.mockClear();
    routerHarness.push.mockClear();
    continueApproval.mockReset();
    streamWorkflowEvents.mockReset();
    streamWorkflowEvents.mockImplementation(() => new Promise<void>(() => undefined));
    setActivePinia(createPinia());
    useAuthStore().setUser({
      subject: "alice",
      display_name: "量化小周",
      workspace: {
        contract: "personal-workspace.v1",
        workspace_id: "workspace-alice",
        kind: "personal",
        display_name: "Alice 的个人工作区",
        role: "owner",
      },
    });
    submitTurn.mockReset();
    submitTurn.mockResolvedValue({ status: "accepted" });
    cancelSession.mockReset();
    cancelSession.mockResolvedValue({ status: "cancelled" });
    resumeSession.mockReset();
    resumeSession.mockResolvedValue({ status: "ready" });
    getAgentSession.mockReset();
    getAgentRetryDraft.mockReset();
    getAgentSession.mockResolvedValue({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "测试会话" },
      messages: [{ message_id: "message-1", sequence: 1, role: "user", content: "已有问题", created_at: "2026-08-28T00:00:00Z" }],
      events: [],
    });
    createAgentSession.mockReset();
    createAgentSession.mockResolvedValue({ session_id: "session-1", trace_id: "trace-1", title: "测试会话" });
    deleteAgentSession.mockReset();
    deleteAgentSession.mockResolvedValue({ status: "deleted" });
    listAgentSessions.mockReset();
    listAgentSessions.mockResolvedValue({
      sessions: [{ session_id: "session-1", trace_id: "trace-1", title: "测试会话" }],
      total: 1,
    });
    updateAgentSession.mockReset();
    updateAgentSession.mockResolvedValue({ session: {} });
  });

  it("shows one temporary waiting status and retires it on completion", async () => {
    const refreshAfterAgentResult = vi.fn();
    const preparationPanelStub = defineComponent({
      setup(_props, { expose }) {
        expose({ refreshAfterAgentResult });
        return () => null;
      },
    });
    const wrapper = shallowMount(AgentView, { global: {
      plugins: [ElementPlus], stubs: { ResearchDataPreparationPanel: preparationPanelStub },
    } });
    await flushPromises();
    const view = wrapper.vm as any;
    const emit = (sequence: number, kind: string, payload: object) => view.handleEvent({
      session_id: "session-1", trace_id: "trace-1", sequence, kind, payload,
      timestamp: "2026-08-28T00:00:01Z", source: "runtime-adapter",
    }, 1);
    emit(1, "session.started", { run_id: "run-1" });
    emit(2, "agent.activity", { schema_version: "workflow-activity.v1",
      activity_id: "step", state: "started", label: "核对行情", phase: "tool" });
    emit(3, "session.waiting", { run_id: "run-1", elapsed_seconds: 60, last_activity_seconds: 30 });
    await flushPromises();
    expect(wrapper.findAll('.timeline [role="status"]')).toHaveLength(1);
    expect(wrapper.get(".thinking-summary").text()).toContain("等待处理");
    expect(wrapper.text()).not.toContain("最近可信活动");
    emit(4, "session.result", { run_id: "run-1" });
    expect(refreshAfterAgentResult).toHaveBeenCalledTimes(1);
    emit(5, "agent.activity", { schema_version: "workflow-activity.v1",
      activity_id: "step", state: "progress", label: "核对行情", phase: "tool" });
    await flushPromises();
    expect(wrapper.find('.timeline [role="status"]').exists()).toBe(false);
    expect(view.activeActivityCount).toBe(0);
    expect(submitTurn).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  async function mountConnectionFailure(code = "model-initial-connection-failed") {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as any;
    const event = { trace_id: "trace-1", session_id: "session-1", source: "runtime-adapter",
      timestamp: "2026-08-28T00:00:02Z" };
    view.handleEvent({ ...event, sequence: 1, kind: "session.started", payload: { run_id: "run-1" } }, 1);
    view.handleEvent({ ...event, sequence: 2, kind: "session.failed",
      payload: { run_id: "run-1", code, retryable: false } }, 1);
    getAgentRetryDraft.mockResolvedValue({ terminal_sequence: 2, content: "已有问题" });
    await flushPromises();
    return { wrapper, view, event };
  }

  it("confirms and revalidates the original question in this session before a single retry", async () => {
    const { wrapper } = await mountConnectionFailure();
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never);
    try {
      expect(submitTurn).not.toHaveBeenCalled();
      const button = wrapper.get('[data-testid="retry-in-session"]');
      await Promise.all([button.trigger("click"), button.trigger("click")]);
      await flushPromises();
      expect(confirm).toHaveBeenCalledTimes(1);
      expect(confirm.mock.calls[0][0]).toContain("已有问题");
      expect(getAgentRetryDraft).toHaveBeenCalledTimes(2);
      expect(resumeSession).toHaveBeenCalledTimes(1);
      expect(submitTurn).toHaveBeenCalledTimes(1);
      expect(submitTurn).toHaveBeenCalledWith("session-1", "已有问题", "", 2);
      expect(createAgentSession).not.toHaveBeenCalled();
      expect(wrapper.find('[data-testid="retry-in-session"]').exists()).toBe(false);
    } finally { confirm.mockRestore(); wrapper.unmount(); }
  });

  it.each([true, false])("prevents repeated submits and rolls back only a known rejection (%s)", async rejected => {
    const { wrapper } = await mountConnectionFailure();
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never);
    submitTurn.mockRejectedValueOnce(rejected
      ? new AgentRequestError("已过期", 409, "agent_retry_draft_unavailable")
      : new AgentRequestError("回执未知", 502, "prompt_outcome_unknown"));
    try {
      await wrapper.get('[data-testid="retry-in-session"]').trigger("click");
      await flushPromises();
      expect(submitTurn).toHaveBeenCalledTimes(1);
      expect(useAgentStore().messages.filter(item => item.role === "user")).toHaveLength(rejected ? 1 : 2);
      expect(wrapper.find('[data-testid="retry-in-session"]').exists()).toBe(false);
    } finally { confirm.mockRestore(); wrapper.unmount(); }
  });

  it.each(["cancel", "stale", "switch", "changed", "busy"])("blocks an unsafe retry on %s", async (mode) => {
    const { wrapper, view, event } = await mountConnectionFailure();
    const confirm = vi.spyOn(ElMessageBox, "confirm").mockImplementation(async () => {
      if (mode === "cancel") throw "cancel";
      if (mode === "stale") view.handleEvent({ ...event, sequence: 3, kind: "session.started", payload: { run_id: "later" } }, 1);
      if (mode === "switch") view.startNewSession();
      if (mode === "changed") getAgentRetryDraft.mockResolvedValue({ terminal_sequence: 2, content: "不同的问题" });
      if (mode === "busy") view.prompt = "新草稿";
      return "confirm" as never;
    });
    try {
      await wrapper.get('[data-testid="retry-in-session"]').trigger("click");
      await flushPromises();
      expect(submitTurn).not.toHaveBeenCalled();
      expect(resumeSession).not.toHaveBeenCalled();
      if (mode === "busy") expect(view.prompt).toBe("新草稿");
    } finally { confirm.mockRestore(); wrapper.unmount(); }
  });

  it.each(["model-connection-failed", "model-balance-insufficient", "model-service-unavailable",
    "model-service-rate-limited", "runtime-transport-failed"])("never offers same-session retry for %s", async code => {
    const { wrapper } = await mountConnectionFailure(code);
    expect(wrapper.find('[data-testid="retry-in-session"]').exists()).toBe(false);
    expect(submitTurn).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("prepares a fresh draft from a confirmed provider failure without submitting", async () => {
    const now = "2026-11-23T00:00:00Z";
    getAgentSession.mockResolvedValue({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "测试会话" },
      messages: [{ message_id: "message-1", sequence: 1, role: "user", content: "比较这两只股票", created_at: now }],
      events: [
        { session_id: "session-1", trace_id: "trace-1", sequence: 1, timestamp: now, kind: "session.started",
          source: "runtime-adapter", payload: { run_id: "run-1" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 2, timestamp: now, kind: "session.failed",
          source: "runtime-adapter", payload: { run_id: "run-1", code: "model-service-unavailable", retryable: false } },
      ],
    });
    getAgentRetryDraft.mockResolvedValue({ terminal_sequence: 2, content: "比较这两只股票" });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(wrapper.get(".run-failure details:not([open])").text()).toContain("诊断编号");
    expect(wrapper.get(".run-failure summary").text()).toContain("暂时不可用");
    expect(wrapper.get(".run-failure summary").text()).not.toContain("trace-1");
    vi.stubGlobal("crypto", { getRandomValues: (bytes: Uint8Array) => bytes.fill(37) });
    try {
      await wrapper.get('[data-testid="research-retry-draft"]').trigger("click");
      await flushPromises();
    } finally {
      vi.unstubAllGlobals();
    }
    expect(getAgentRetryDraft).toHaveBeenCalledWith("session-1", 2, "");
    expect(routerHarness.route.query.new).toBeTruthy();
    expect(JSON.stringify(routerHarness.route.query)).not.toContain("比较这两只股票");
    expect(wrapper.getComponent({ name: "ElInput" }).props("modelValue")).toBe("比较这两只股票");
    expect(submitTurn).not.toHaveBeenCalled();
    expect(createAgentSession).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("stops unknown approval continuation instead of retrying a write", async () => {
    continueApproval.mockResolvedValue({ approval: { continuation_status: "outcome_unknown" } });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const vm = wrapper.vm as any;
    await vm.retryApprovalContinuation("approval-synthetic");
    expect(continueApproval).toHaveBeenCalledTimes(1);
    expect(vm.error).toContain("不会自动重发");
    expect(vm.approvalContinuationTimer).toBeNull();
    wrapper.unmount();
  });

  it("bounds approval polling even when the service keeps returning queued", async () => {
    continueApproval.mockResolvedValue({ approval: { continuation_status: "queued" } });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const vm = wrapper.vm as any;
    for (let attempt = 0; attempt < 10; attempt++) await vm.retryApprovalContinuation("approval-synthetic");
    expect(continueApproval).toHaveBeenCalledTimes(8);
    expect(vm.error).toContain("核对次数已用尽");
    wrapper.unmount();
  });

  it("ignores approval acknowledgements after the view is unmounted", async () => {
    let resolveReceipt: (value: unknown) => void = () => undefined;
    continueApproval.mockReturnValue(new Promise(resolve => { resolveReceipt = resolve; }));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const vm = wrapper.vm as any;
    const pending = vm.retryApprovalContinuation("approval-synthetic");
    wrapper.unmount();
    resolveReceipt({ approval: { continuation_status: "outcome_unknown" } });
    await pending;
    expect(vm.error).not.toContain("续接结果尚未确认");
    expect(vm.approvalContinuationTimer).toBeNull();
  });

  it("shows the personalized nickname and sends with Ctrl+Enter", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(wrapper.find(".conversation-message.user .message-author").text()).toBe("量化小周");

    (wrapper.vm as unknown as { prompt: string }).prompt = "快捷发送";
    const event = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, isComposing: true, cancelable: true });
    (wrapper.vm as unknown as { handleComposerKeydown: (event: KeyboardEvent) => void }).handleComposerKeydown(event);
    await flushPromises();

    expect(event.defaultPrevented).toBe(true);
    expect(submitTurn).toHaveBeenCalledWith("session-1", "快捷发送", "");
    expect(wrapper.find(".assistant-processing").exists()).toBe(true);
    expect(wrapper.find(".composer-stop").attributes("aria-label")).toBe("停止本轮");
    expect(wrapper.text()).not.toContain("Ctrl + Enter 发送");
    expect(wrapper.text()).not.toContain("关键执行仍需 BYQ 审批");
  });

  it("soft cancel waits for the matching discarded result, then accepts an explicit turn on the same session", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      prompt: string; send: () => Promise<void>; stopCurrentRun: () => Promise<void>;
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };
    view.prompt = "第一轮";
    await view.send();
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 2,
      timestamp: "2026-08-28T00:00:01Z", kind: "session.started", source: "runtime-adapter",
      payload: { run_id: "run-old" } }, 1);
    await view.stopCurrentRun();
    expect(cancelSession).toHaveBeenCalledWith("session-1", "soft", "");
    expect((wrapper.vm as any).error).toContain("只停止当前回复");
    expect((wrapper.vm as any).error).toContain("独立后台任务可能稍后接续");
    expect((wrapper.vm as any).error).toContain("可在智能助手偏好中关闭后续自动接续");
    expect((wrapper.vm as any).terminalSessionId).toBe("");
    expect(streamWorkflowEvents).toHaveBeenCalled();
    expect(resumeSession).not.toHaveBeenCalled();
    view.prompt = "继续";
    await view.send();
    expect(submitTurn).toHaveBeenCalledTimes(1);
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 3,
      timestamp: "2026-08-28T00:00:02Z", kind: "session.cancelled", source: "runtime-adapter",
      payload: { mode: "soft", run_id: "run-old" } }, 1);
    await view.send();
    expect(submitTurn).toHaveBeenCalledTimes(1);
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 4,
      timestamp: "2026-08-28T00:00:03Z", kind: "session.result.discarded", source: "runtime-adapter",
      payload: { reason: "soft-cancelled", run_id: "run-old" } }, 1);
    expect((wrapper.vm as any).error).toBe("");
    view.prompt = "明确的新指令";
    await view.send();
    expect(submitTurn).toHaveBeenLastCalledWith("session-1", "明确的新指令", "");
    expect(submitTurn).toHaveBeenCalledTimes(2);
    expect(resumeSession).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("reports settled when matching cancellation events arrive before the cancel response", async () => {
    let resolveCancel: (value: unknown) => void = () => undefined;
    cancelSession.mockReturnValueOnce(new Promise(resolve => { resolveCancel = resolve; }));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      prompt: string; send: () => Promise<void>; stopCurrentRun: () => Promise<void>;
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };
    view.prompt = "本轮请求";
    await view.send();
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 2,
      timestamp: "2026-08-28T00:00:01Z", kind: "session.started", source: "runtime-adapter",
      payload: { run_id: "run-race" } }, 1);
    const pendingCancel = view.stopCurrentRun();
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 3,
      timestamp: "2026-08-28T00:00:02Z", kind: "session.cancelled", source: "runtime-adapter",
      payload: { mode: "soft", run_id: "run-race" } }, 1);
    view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 4,
      timestamp: "2026-08-28T00:00:03Z", kind: "session.result.discarded", source: "runtime-adapter",
      payload: { reason: "soft-cancelled", run_id: "run-race" } }, 1);
    resolveCancel({ status: "cancelled" });
    await pendingCancel;
    expect((wrapper.vm as any).softCancelPending).toBe(false);
    expect((wrapper.vm as any).stopping).toBe(false);
    expect((wrapper.vm as any).error).toContain("本轮已结算");
    expect((wrapper.vm as any).terminalSessionId).toBe("");
    wrapper.unmount();
  });

  it("replays an unsettled soft cancel as an input gate on the same conversation", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "继续中的取消" },
      messages: [],
      events: [
        { session_id: "session-1", trace_id: "trace-1", sequence: 2, timestamp: "2026-08-28T00:00:01Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-replayed" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 3, timestamp: "2026-08-28T00:00:02Z",
          kind: "session.cancelled", source: "runtime-adapter", payload: { mode: "soft", run_id: "run-replayed" } },
      ],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "后续指令";
    await view.send();
    expect(submitTurn).not.toHaveBeenCalled();
    expect(wrapper.vm).toMatchObject({ softCancelPending: true, terminalSessionId: "" });
    expect(streamWorkflowEvents).toHaveBeenCalled();
    wrapper.unmount();
  });

  it("replays a settled soft cancel as ready for an explicit turn on the same conversation", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "已结算的取消" },
      messages: [],
      events: [
        { session_id: "session-1", trace_id: "trace-1", sequence: 2, timestamp: "2026-08-28T00:00:01Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-settled" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 3, timestamp: "2026-08-28T00:00:02Z",
          kind: "session.cancelled", source: "runtime-adapter", payload: { mode: "soft", run_id: "run-settled" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 4, timestamp: "2026-08-28T00:00:03Z",
          kind: "session.result.discarded", source: "runtime-adapter", payload: { reason: "soft-cancelled", run_id: "run-settled" } },
      ],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect((wrapper.vm as any).softCancelPending).toBe(false);
    expect((wrapper.vm as any).error).toBe("");
    expect(wrapper.find(".composer-stop").exists()).toBe(false);
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "同一会话的新指令";
    await view.send();
    expect(submitTurn).toHaveBeenCalledWith("session-1", "同一会话的新指令", "");
    expect(resumeSession).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("keeps a replayed newer run active when an older run's discard arrives late", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "迟到的旧轮结果" },
      messages: [],
      events: [
        { session_id: "session-1", trace_id: "trace-1", sequence: 2, timestamp: "2026-08-28T00:00:01Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-old" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 3, timestamp: "2026-08-28T00:00:02Z",
          kind: "session.cancelled", source: "runtime-adapter", payload: { mode: "soft", run_id: "run-old" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 4, timestamp: "2026-08-28T00:00:03Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-current" } },
        { session_id: "session-1", trace_id: "trace-1", sequence: 5, timestamp: "2026-08-28T00:00:04Z",
          kind: "session.result.discarded", source: "runtime-adapter", payload: { reason: "soft-cancelled", run_id: "run-old" } },
      ],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "不能打断当前轮";
    await view.send();
    expect(submitTurn).not.toHaveBeenCalled();
    expect((wrapper.vm as any).softCancelPending).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(true);
    wrapper.unmount();
  });

  it("keeps input gated when the soft-cancel request outcome is unknown", async () => {
    cancelSession.mockRejectedValueOnce(new Error("request outcome unknown"));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void>; stopCurrentRun: () => Promise<void> };
    view.prompt = "原始输入";
    await view.send();
    await view.stopCurrentRun();
    view.prompt = "不可自动继续";
    await view.send();
    expect(cancelSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledTimes(1);
    expect((wrapper.vm as any).terminalSessionId).toBe("");
    expect((wrapper.vm as any).softCancelPending).toBe(true);
    wrapper.unmount();
  });

  it("keeps released conversation history while refusing another turn", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "旧会话" },
      messages: [{ message_id: "m1", sequence: 1, role: "user", content: "旧消息", created_at: "2026-08-28T00:00:00Z" }],
      events: [
        { session_id: "session-1", trace_id: "trace-1", sequence: 2,
          timestamp: "2026-08-28T00:00:01Z", kind: "session.started", source: "runtime-adapter", payload: {} },
        { session_id: "session-1", trace_id: "trace-1", sequence: 3,
          timestamp: "2026-08-28T00:00:02Z", kind: "session.closed", source: "runtime-adapter", payload: { reason: "released" } },
      ],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(wrapper.text()).toContain("旧消息");
    expect(wrapper.text()).toContain("请新建会话继续");
    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(false);
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "继续";
    await view.send();
    expect(submitTurn).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("请新建会话继续");
    wrapper.unmount();
  });

  it("stops reconnecting after the Product API reports an ended session", async () => {
    streamWorkflowEvents.mockRejectedValue(new AgentRequestError("ended", 409, "agent_session_interrupted"));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(streamWorkflowEvents).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("请新建会话继续");
    wrapper.unmount();
  });

  it("reopens only the interrupted stream on a newer reattachment and ignores saved output replay", async () => {
    streamWorkflowEvents.mockRejectedValueOnce(new AgentRequestError("ended", 409, "agent_session_interrupted"));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as any;
    const agent = useAgentStore();
    expect(view.terminalSessionId).toBe("session-1");
    const event = { session_id: "session-1", trace_id: "trace-1", source: "runtime-adapter",
      timestamp: "2026-08-28T00:00:01Z", sequence: 2, kind: "session.reattached", payload: {} };
    view.handleEvent({ ...event, session_id: "other" }, 1);
    expect(view.terminalSessionId).toBe("session-1");
    await view.refreshDurableHistory("session-1", 1, {
      conversation: { session_id: "session-1", trace_id: "trace-1" },
      events: [event, { ...event, sequence: 4, kind: "session.result" }],
      messages: [
        { message_id: "message-1", sequence: 1, role: "user", content: "已有问题", created_at: event.timestamp },
        { message_id: "message-2", sequence: 2, role: "assistant", workflow_sequence: 3,
          content: "自动回答", created_at: event.timestamp },
      ],
    });
    await flushPromises();
    expect(view.terminalSessionId).toBe("");
    expect(streamWorkflowEvents).toHaveBeenCalledTimes(2);
    view.handleEvent({ ...event, sequence: 3, kind: "agent.output.delta", payload: { delta: "自动回答" } }, 1);
    expect(agent.messages.map(m => m.text)).toEqual(["已有问题", "自动回答"]);
    view.handleEvent({ ...event, sequence: 5, kind: "session.cancelled", payload: { mode: "hard" } }, 1);
    view.handleEvent({ ...event, sequence: 6 }, 1);
    expect(view.terminalSessionId).toBe("session-1");
    wrapper.unmount();
  });

  it("opens an isolated conversation as read-only with its history", async () => {
    getAgentSession.mockResolvedValue({
      conversation: { session_id: "session-1", trace_id: "trace-1", execution_state: "isolated" },
      messages: [{ message_id: "message-1", sequence: 1, role: "user", content: "历史问题",
        created_at: "2026-11-23T00:00:00Z" }],
      events: [],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void>;
      sessionContinuationBlocked: boolean };
    expect(view.sessionContinuationBlocked).toBe(true);
    expect(wrapper.text()).toContain("历史问题");
    expect(wrapper.text()).toContain("此会话已隔离");
    view.prompt = "新问题";
    await view.send();
    expect(submitTurn).not.toHaveBeenCalled();
    expect(resumeSession).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("keeps a saved busy message without offering an automatic resend", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    submitTurn.mockRejectedValueOnce(new AgentRequestError(
      "消息已保存。工作区有其他轮次正在执行，请稍后手动操作。", 409, "agent_workspace_busy",
    ));
    view.prompt = "新的问题";
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("");
    expect(submitTurn).toHaveBeenCalledTimes(1);
    expect(useAgentStore().messages.some(message => message.text === "新的问题")).toBe(true);
    expect(wrapper.text()).toContain("消息已保存");
    wrapper.unmount();
  });

  it("does not resend after a turn is rejected because its session ended", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    submitTurn.mockRejectedValueOnce(new AgentRequestError("ended", 409, "agent_session_interrupted"));
    view.prompt = "旧会话请求";
    await view.send();
    view.prompt = "再次发送";
    await view.send();
    expect(submitTurn).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("请新建会话继续");
    wrapper.unmount();
  });

  it("falls back to 我 when no nickname is available", async () => {
    const auth = useAuthStore();
    auth.setUser({ ...auth.user!, display_name: "" });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(wrapper.find(".conversation-message.user .message-author").text()).toBe("我");
  });

  it.each(["chat_maintenance", "prompt_not_saved"])("retains %s input without a phantom run or duplicate bubble", async (code) => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    const agent = useAgentStore();
    const before = [...agent.messages];
    view.prompt = "维护后继续这个问题";
    submitTurn.mockRejectedValueOnce(new AgentRequestError("输入已保留，请稍后重试。", 503, code));
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("维护后继续这个问题");
    expect(agent.messages).toEqual(before);
    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(false);
    expect(wrapper.text()).toContain("输入已保留");
    await view.send();
    expect(agent.messages.filter(message => message.text === "维护后继续这个问题")).toHaveLength(1);
    expect(view.prompt).toBe("");
    wrapper.unmount();
  });

  it("keeps an unconfirmed original message and never automatically submits it again", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "核对这个原始研究问题";
    submitTurn.mockRejectedValueOnce(Object.assign(new Error("请先核对原会话，勿重复发送。"), {
      status: 502, code: "prompt_outcome_unknown",
    }));
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("核对这个原始研究问题");
    expect(useAgentStore().messages.filter(message => message.text === "核对这个原始研究问题")).toHaveLength(1);
    expect(submitTurn).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("勿重复发送");
    wrapper.unmount();
  });

  it("unlocks a failed run, explains the failure, and resumes before retry", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      prompt: string;
      send: () => Promise<void>;
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };

    view.prompt = "第一次请求";
    await view.send();
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 2,
      timestamp: "2026-08-28T00:00:02Z", kind: "session.failed", source: "runtime-adapter",
      payload: { code: "runtime-no-progress-timeout", retryable: true },
    }, 1);
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 3,
      timestamp: "2026-08-28T00:00:03Z", kind: "session.ready", source: "runtime-adapter",
      payload: { status: "ready" },
    }, 1);
    await flushPromises();

    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".run-failure").text()).toContain("没有形成可展示的结论");
    expect(wrapper.find(".run-failure").text()).toContain("避免持续占用");

    view.prompt = "重试请求";
    await view.send();
    expect(resumeSession).toHaveBeenCalledWith("session-1", "");
    expect(submitTurn).toHaveBeenLastCalledWith("session-1", "重试请求", "");
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 4,
      timestamp: "2026-08-28T00:00:04Z", kind: "session.started", source: "runtime-adapter", payload: {},
    }, 1);
    await flushPromises();
    expect(wrapper.find(".run-failure").text()).toContain("没有形成可展示的结论");
    expect(wrapper.find(".run-failure").text()).toContain("后续已发起新一轮");
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 5,
      timestamp: "2026-08-28T00:00:05Z", kind: "session.result", source: "runtime-adapter", payload: {},
    }, 1);
    await flushPromises();
    expect(wrapper.findAll(".run-failure")).toHaveLength(1);
    expect(useAgentStore().messages.every(message => !message.text.includes("没有形成可展示的结论"))).toBe(true);
    wrapper.unmount();
  });

  it("preserves input and stops repeated resumes when safe recovery is blocked", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as any;
    view.prompt = "第一次请求";
    await view.send();
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 2,
      timestamp: "2026-08-28T00:00:02Z", kind: "session.failed", source: "runtime-adapter",
      payload: { code: "runtime-transport-failed", retryable: false },
    }, 1);
    resumeSession.mockRejectedValue(new AgentRequestError(
      "private internal text", 409, "agent_session_recovery_blocked",
    ));
    view.prompt = "用户新的明确指令";
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("用户新的明确指令");
    expect(view.sessionContinuationBlocked).toBe(true);
    expect(wrapper.text()).toContain("无法安全接续");
    expect(wrapper.text()).toContain("核实已提交业务");
    expect(wrapper.text()).not.toContain("private internal text");
    expect(useAgentStore().messages.some(message => message.text === "用户新的明确指令")).toBe(false);
    await view.send();
    expect(resumeSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("permits an explicit new instruction after a known budget exhaustion without a failed-run resume", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      prompt: string;
      send: () => Promise<void>;
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };

    view.prompt = "第一次请求";
    await view.send();
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 2,
      timestamp: "2026-08-28T00:00:02Z", kind: "session.failed", source: "runtime-adapter",
      payload: { code: "budget-exhausted", retryable: false },
    }, 1);
    await flushPromises();

    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(false);

    view.prompt = "第二次明确指令";
    await view.send();
    expect(resumeSession).not.toHaveBeenCalled();
    expect(submitTurn).toHaveBeenLastCalledWith("session-1", "第二次明确指令", "");
    expect(wrapper.text()).not.toContain("请新建会话继续");
    wrapper.unmount();
  });

  it.each([true, false])("restores trimmed table boundaries with trace %s", async (trace) => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { replayMessages: (m: unknown[], e: unknown[]) => { text: string }[] };
    const rows = ["| Q1 | 10 |", "| Q2 | 20 |"];
    const messages = rows.map((content, i) => ({ content, message_id: String(i), role: "assistant",
      sequence: i + 1, workflow_sequence: i + 2, created_at: "2026-08-28T00:00:02Z" }));
    const events = [{ sequence: 1, kind: "session.started", payload: { run_id: "one" } },
      ...(trace ? [{ sequence: 3, kind: "agent.output.delta", payload: { delta: "\n" + rows[1] } }] : [])];
    expect(view.replayMessages(messages, events).map(m => m.text)).toEqual([rows.join("\n")]);
    wrapper.unmount();
  });

  it("does not duplicate output when replay overlaps the live stream", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };
    const event = {
      trace_id: "trace-1", session_id: "session-1", sequence: 2,
      timestamp: "2026-08-28T00:00:02Z", kind: "agent.output.delta", source: "runtime-adapter",
      payload: { delta: "唯一输出" },
    };

    view.handleEvent(event, 1);
    view.handleEvent(event, 1);
    await flushPromises();

    const agentMessages = useAgentStore().messages.filter((message) => message.role === "agent");
    expect(agentMessages).toHaveLength(1);
    expect(agentMessages[0].text).toBe("唯一输出");
  });

  it("keeps live output from a new root separate from the prior assistant message", async () => {
    const marker = "BYQ-NEXT-TURN-20261014-READONLY-7F3A";
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "自动接续" },
      messages: [
        { message_id: "m1", sequence: 1, role: "user", content: "已有请求", created_at: "2026-08-28T00:00:00Z" },
        { message_id: "m2", sequence: 2, role: "assistant", content: marker,
          workflow_sequence: 18, created_at: "2026-08-28T00:00:02Z" },
      ],
      events: [
        { trace_id: "trace-1", session_id: "session-1", sequence: 16, timestamp: "2026-08-28T00:00:01Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-prior" } },
        { trace_id: "trace-1", session_id: "session-1", sequence: 24, timestamp: "2026-08-28T00:00:03Z",
          kind: "session.result", source: "runtime-adapter", payload: { run_id: "run-prior" } },
      ],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };

    view.handleEvent({ trace_id: "trace-1", session_id: "session-1", sequence: 25,
      timestamp: "2026-08-28T00:00:04Z", kind: "session.started", source: "runtime-adapter",
      payload: { run_id: "run-background" } }, 1);
    view.handleEvent({ trace_id: "trace-1", session_id: "session-1", sequence: 27,
      timestamp: "2026-08-28T00:00:05Z", kind: "agent.output.delta", source: "runtime-adapter",
      payload: { delta: "后台" } }, 1);
    view.handleEvent({ trace_id: "trace-1", session_id: "session-1", sequence: 29,
      timestamp: "2026-08-28T00:00:06Z", kind: "agent.output.delta", source: "runtime-adapter",
      payload: { delta: "接续回答" } }, 1);
    await flushPromises();

    expect(useAgentStore().messages.filter(message => message.role === "agent").map(message => message.text))
      .toEqual([marker, "后台接续回答"]);
    expect(wrapper.findAll(".conversation-message.agent:not(.assistant-processing)")).toHaveLength(2);
    wrapper.unmount();
  });

  it("removes the standalone processing bubble as soon as the final answer starts", async () => {
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      prompt: string;
      send: () => Promise<void>;
      handleEvent: (event: Record<string, unknown>, generation: number) => void;
    };

    view.prompt = "检查回答收口";
    await view.send();
    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 2,
      timestamp: "2026-08-28T00:00:01Z", kind: "session.started", source: "runtime-adapter", payload: {},
    }, 1);
    expect(wrapper.find(".assistant-processing").exists()).toBe(true);

    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 3,
      timestamp: "2026-08-28T00:00:02Z", kind: "agent.output.delta", source: "runtime-adapter",
      payload: { delta: "这是最终回答" },
    }, 1);
    await flushPromises();

    expect(useAgentStore().messages.at(-1)?.text).toBe("这是最终回答");
    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(true);

    view.handleEvent({
      trace_id: "trace-1", session_id: "session-1", sequence: 4,
      timestamp: "2026-08-28T00:00:03Z", kind: "session.result", source: "runtime-adapter",
      payload: { finish_reason: "completed" },
    }, 1);
    await flushPromises();

    expect(wrapper.find(".assistant-processing").exists()).toBe(false);
    expect(wrapper.find(".composer-stop").exists()).toBe(false);
  });

  it("replays persisted assistant output without duplicating its workflow event", async () => {
    getAgentSession.mockResolvedValue({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "可靠回答" },
      messages: [
        { message_id: "m1", sequence: 1, role: "user", content: "问题", created_at: "2026-08-28T00:00:00Z" },
        { message_id: "m2", sequence: 2, role: "assistant", content: "数据库回答", workflow_sequence: 7, created_at: "2026-08-28T00:00:02Z" },
      ],
      events: [{
        trace_id: "trace-1", session_id: "session-1", sequence: 7,
        timestamp: "2026-08-28T00:00:02Z", kind: "agent.output.delta", source: "runtime-adapter",
        payload: { delta: "数据库回答" },
      }],
    });

    shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();

    const messages = useAgentStore().messages;
    expect(messages.map((message) => [message.role, message.text])).toEqual([
      ["user", "问题"], ["agent", "数据库回答"],
    ]);
  });

  it("replays assistant rows grouped by their started run without merging roots", async () => {
    const marker = "BYQ-NEXT-TURN-20261014-READONLY-7F3A";
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "自动接续历史" },
      messages: [
        { message_id: "m1", sequence: 1, role: "user", content: "已有请求", created_at: "2026-08-28T00:00:00Z" },
        { message_id: "m2", sequence: 2, role: "assistant", content: marker,
          workflow_sequence: 18, created_at: "2026-08-28T00:00:02Z" },
        { message_id: "m3", sequence: 3, role: "assistant", content: "后台",
          workflow_sequence: 27, created_at: "2026-08-28T00:00:04Z" },
        { message_id: "m4", sequence: 4, role: "assistant", content: "接续",
          workflow_sequence: 29, created_at: "2026-08-28T00:00:05Z" },
        { message_id: "m5", sequence: 5, role: "assistant", content: "回答",
          workflow_sequence: 30, created_at: "2026-08-28T00:00:06Z" },
        { message_id: "m6", sequence: 6, role: "assistant", content: "已经",
          workflow_sequence: 35, created_at: "2026-08-28T00:00:07Z" },
        { message_id: "m7", sequence: 7, role: "assistant", content: "完成",
          workflow_sequence: 36, created_at: "2026-08-28T00:00:08Z" },
      ],
      events: [
        { trace_id: "trace-1", session_id: "session-1", sequence: 16, timestamp: "2026-08-28T00:00:01Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-prior" } },
        { trace_id: "trace-1", session_id: "session-1", sequence: 24, timestamp: "2026-08-28T00:00:03Z",
          kind: "session.result", source: "runtime-adapter", payload: { run_id: "run-prior" } },
        { trace_id: "trace-1", session_id: "session-1", sequence: 25, timestamp: "2026-08-28T00:00:03Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-background" } },
        { trace_id: "trace-1", session_id: "session-1", sequence: 39, timestamp: "2026-08-28T00:00:07Z",
          kind: "session.result", source: "runtime-adapter", payload: { run_id: "run-background" } },
      ],
    });

    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();

    expect(useAgentStore().messages.map((message) => [message.role, message.text])).toEqual([
      ["user", "已有请求"], ["agent", marker], ["agent", "后台接续回答已经完成"],
    ]);
    expect(wrapper.findAll(".conversation-message.agent:not(.assistant-processing)")).toHaveLength(2);
    wrapper.unmount();
  });

  it("places a late persisted background answer beside its original question after restart", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "离线研究" },
      messages: [
        { message_id: "m1", sequence: 1, role: "user", content: "研究 512480", created_at: "2026-01-01T00:00:00Z" },
        { message_id: "m2", sequence: 2, role: "user", content: "研究 015915", created_at: "2026-07-01T00:00:00Z" },
        { message_id: "m3", sequence: 3, role: "assistant", content: "新研究结果", workflow_sequence: 20,
          reply_to_message_id: "m2", created_at: "2026-07-01T00:00:03Z" },
        { message_id: "m4", sequence: 4, role: "assistant", content: "旧补数结果", workflow_sequence: 12,
          reply_to_message_id: "m1", created_at: "2026-07-02T00:00:00Z" },
      ],
      events: [],
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(useAgentStore().messages.map(message => message.text))
      .toEqual(["研究 512480", "旧补数结果", "研究 015915", "新研究结果"]);
    const displayed = wrapper.find(".timeline").text();
    expect(displayed.indexOf("旧补数结果")).toBeLessThan(displayed.indexOf("研究 015915"));
    wrapper.unmount();
  });

  it("reconciles a late background answer without dropping newer inputs or answers", async () => {
    const first = { message_id: "m1", sequence: 1, role: "user", content: "旧问题", created_at: "2026-01-01T00:00:00Z" };
    const second = { message_id: "m2", sequence: 2, role: "user", content: "新问题", created_at: "2026-07-01T00:00:00Z" };
    const answer = { message_id: "m3", sequence: 3, role: "assistant", content: "新答案",
      reply_to_message_id: "m2", created_at: "2026-07-01T00:00:01Z" };
    const oldAnswer = { message_id: "m4", sequence: 4, role: "assistant", content: "旧答案",
      reply_to_message_id: "m1", created_at: "2026-07-02T00:00:00Z" };
    const conversation = { session_id: "session-1", trace_id: "trace-1" };
    getAgentSession.mockResolvedValueOnce({ conversation, messages: [first, second, answer], events: [] });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as any;
    getAgentSession.mockResolvedValueOnce({ conversation, messages: [first], events: [] });
    await view.refreshDurableHistory("session-1", 1);
    expect(useAgentStore().messages.map(message => message.text)).toEqual(["旧问题", "新问题", "新答案"]);
    getAgentSession.mockResolvedValueOnce({ conversation: { ...conversation, trace_id: "other" },
      messages: [first, second, answer, oldAnswer], events: [] });
    await view.refreshDurableHistory("session-1", 1);
    expect(useAgentStore().messages.map(message => message.text)).toEqual(["旧问题", "新问题", "新答案"]);
    getAgentSession.mockResolvedValueOnce({ conversation, messages: [first, second, answer, oldAnswer], events: [] });
    await view.refreshDurableHistory("session-1", 1);
    expect(useAgentStore().messages.map(message => message.text)).toEqual(["旧问题", "旧答案", "新问题", "新答案"]);
    wrapper.unmount();
  });

  it.each(["session.result", "session.failed", "session.result.discarded"])(
    "keeps the newer run active after a late %s on replay and live delivery", async (kind) => {
      const event = (sequence: number, kind: string, payload: Record<string, unknown>) => ({
        session_id: "session-1", trace_id: "trace-1", sequence, timestamp: "2026-07-01T00:00:00Z",
        kind, source: "runtime-adapter", payload,
      });
      getAgentSession.mockResolvedValueOnce({
        conversation: { session_id: "session-1", trace_id: "trace-1", title: "离线重启" },
        messages: [],
        events: [event(1, "session.started", { run_id: "old" }),
          event(2, "session.started", { run_id: "new" }), event(3, kind, { run_id: "old" })],
      });
      const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
      await flushPromises();
      expect((wrapper.vm as any).activeRunId).toBe("new");
      const view = wrapper.vm as any;
      view.handleEvent(event(4, kind, { run_id: "old" }), 1);
      expect(view.activeRunId).toBe("new");
      view.handleEvent(event(5, "session.result", { run_id: "new" }), 1);
      expect(view.activeRunId).toBe("");
      wrapper.unmount();
    },
  );

  it("does not merge replayed assistant output when its run boundary is unknown", async () => {
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "未知运行边界" },
      messages: [
        { message_id: "m1", sequence: 1, role: "assistant", content: "片段一",
          workflow_sequence: 7, created_at: "2026-08-28T00:00:01Z" },
        { message_id: "m2", sequence: 2, role: "assistant", content: "片段二",
          workflow_sequence: 8, created_at: "2026-08-28T00:00:02Z" },
      ],
      events: [
        { trace_id: "trace-1", session_id: "session-1", sequence: 2, timestamp: "2026-08-28T00:00:00Z",
          kind: "session.started", source: "runtime-adapter", payload: { run_id: "run-prior" } },
        { trace_id: "trace-1", session_id: "session-1", sequence: 4, timestamp: "2026-08-28T00:00:00Z",
          kind: "session.result", source: "runtime-adapter", payload: { run_id: "run-prior" } },
      ],
    });

    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();

    expect(useAgentStore().messages.filter(message => message.role === "agent").map(message => message.text))
      .toEqual(["片段一", "片段二"]);
    expect(wrapper.findAll(".conversation-message.agent:not(.assistant-processing)")).toHaveLength(2);
    wrapper.unmount();
  });

  it("keeps a new empty conversation local until the first message is sent", async () => {
    listAgentSessions.mockResolvedValueOnce({ sessions: [], total: 0 });
    routerHarness.route.query = { new: "true" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();

    expect(useAgentStore().activeSessionId).toBe("");
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("发送第一条消息后保存");

    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "第一次提问";
    await view.send();
    await flushPromises();

    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledWith("session-1", "第一次提问", "");
    expect(getAgentSession).toHaveBeenCalledTimes(1);
    expect(routerHarness.replace).toHaveBeenCalledWith({ path: "/agent", query: { session: "session-1" } });
    expect(routerHarness.route.query).toEqual({ session: "session-1" });
    expect(submitTurn).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it.each(["resume", "create", "submit", "reject", "cancel"] as const)("ignores a late %s after switching conversations", async (stage) => {
    if (stage === "create") routerHarness.route.query = { new: "first" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as any;
    if (stage === "resume") {
      view.handleEvent({ trace_id: "trace-1", session_id: "session-1", sequence: 2,
        timestamp: "2026-08-28T00:00:02Z", kind: "session.failed", source: "runtime-adapter",
        payload: { code: "runtime-transport-failed", retryable: false } }, 1);
    }
    let finish!: () => void;
    if (stage === "cancel") {
      view.handleEvent({ session_id: "session-1", trace_id: "trace-1", sequence: 2,
        timestamp: "2026-08-28T00:00:01Z", kind: "session.started", source: "runtime-adapter",
        payload: { run_id: "run-old" } }, 1);
    }
    const request = { create: createAgentSession, resume: resumeSession, submit: submitTurn,
      reject: submitTurn, cancel: cancelSession }[stage]!;
    request.mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = () => stage === "reject" ? reject(new Error("旧请求失败")) : resolve({ session_id: "session-1" });
    }));
    view.prompt = "只属于旧会话的问题";
    const sending = stage === "cancel" ? view.stopCurrentRun() : view.send();
    await flushPromises();
    expect(request).toHaveBeenCalledTimes(1);
    getAgentSession.mockResolvedValueOnce({
      conversation: { session_id: "session-2", trace_id: "trace-2" }, messages: [], events: [],
    });
    routerHarness.proxy.query = { session: "session-2" };
    await flushPromises();
    view.prompt = "另一项研究";
    finish();
    await sending;
    expect(useAgentStore().activeSessionId).toBe("session-2");
    expect(useAgentStore().messages).toEqual([]);
    expect(view.prompt).toBe("另一项研究");
    expect(view.error).toBe("");
    expect(submitTurn).toHaveBeenCalledTimes(stage === "submit" || stage === "reject" ? 1 : 0);
    wrapper.unmount();
  });

  it("honors a newer history link while the first conversation is still loading", async () => {
    routerHarness.route.query = { session: "session-1" };
    let finish!: (replay: unknown) => void;
    getAgentSession.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce({
        conversation: { session_id: "session-2", trace_id: "trace-2" }, messages: [], events: [],
      });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    routerHarness.proxy.query = { session: "session-2" };
    await flushPromises();
    finish({ conversation: { session_id: "session-1", trace_id: "trace-1" }, messages: [], events: [] });
    await flushPromises();
    expect(useAgentStore().activeSessionId).toBe("session-2");
    expect(streamWorkflowEvents).toHaveBeenCalledTimes(1);
    expect(streamWorkflowEvents.mock.calls[0]?.[0]).toBe("session-2");
    expect(submitTurn).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("lets a new-conversation route supersede a delayed initial session replay", async () => {
    let releaseReplay: (value: any) => void = () => undefined;
    getAgentSession.mockReturnValueOnce(new Promise(resolve => { releaseReplay = resolve; }));
    createAgentSession.mockResolvedValue({ session_id: "session-2", trace_id: "trace-2", title: "新会话" });

    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect(getAgentSession).toHaveBeenCalledWith("session-1", "");
    expect((wrapper.vm as any).loading).toBe(true);

    routerHarness.proxy.query = { new: "new-intent" };
    await flushPromises();
    expect((wrapper.vm as any).loading).toBe(false);
    expect(useAgentStore().activeSessionId).toBe("");
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();

    releaseReplay({
      conversation: { session_id: "session-1", trace_id: "trace-1", title: "旧会话" },
      messages: [{ message_id: "old-message", sequence: 1, role: "user", content: "旧问题", created_at: "2026-08-28T00:00:00Z" }],
      events: [],
    });
    await flushPromises();
    expect(useAgentStore().activeSessionId).toBe("");
    expect(useAgentStore().messages).toEqual([]);

    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "新研究问题";
    await view.send();
    await flushPromises();
    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledWith("session-2", "新研究问题", "");
    expect(submitTurn).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("keeps the new-conversation draft when the initial session catalog resolves late", async () => {
    let releaseCatalog: (value: any) => void = () => undefined;
    listAgentSessions.mockReturnValueOnce(new Promise(resolve => { releaseCatalog = resolve; }));

    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    expect((wrapper.vm as any).initialized).toBe(false);

    routerHarness.proxy.query = { new: "new-intent" };
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; error: string; initialized: boolean };
    view.prompt = "新对话里尚未发送的研究草稿";
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();

    releaseCatalog({ sessions: [{ session_id: "session-1", trace_id: "trace-1", title: "旧会话" }], total: 1 });
    await flushPromises();

    expect(view.prompt).toBe("新对话里尚未发送的研究草稿");
    expect(view.error).toBe("");
    expect(useAgentStore().activeSessionId).toBe("");
    expect(getAgentSession).not.toHaveBeenCalled();
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("preserves input typed before the initial catalog resolves on a new-conversation URL", async () => {
    let releaseCatalog!: (value: { sessions: []; total: number }) => void;
    listAgentSessions.mockReturnValueOnce(new Promise(resolve => { releaseCatalog = resolve; }));
    routerHarness.route.query = { new: "true" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });

    const composer = wrapper.getComponent({ name: "ElInput" });
    composer.vm.$emit("update:modelValue", "初始化时输入的研究问题");
    await flushPromises();
    expect(composer.props("modelValue")).toBe("初始化时输入的研究问题");
    expect(wrapper.get(".agent-composer .composer-action").attributes("disabled")).toBeDefined();
    await (wrapper.vm as unknown as { send: () => Promise<void> }).send();
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();

    releaseCatalog({ sessions: [], total: 0 });
    await flushPromises();
    expect(composer.props("modelValue")).toBe("初始化时输入的研究问题");
    await wrapper.get(".agent-composer .composer-action").trigger("click");
    await flushPromises();

    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledExactlyOnceWith("session-1", "初始化时输入的研究问题", "");
    wrapper.unmount();
  });

  it.each(["stock", "screen", "idea", "compare"])("prepares the %s example without creating a conversation or sending", async (id) => {
    routerHarness.route.query = { new: "true" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    await wrapper.get(`[data-testid="research-starter-${id}"]`).trigger("click");
    await flushPromises();

    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    expect(view.prompt.length).toBeGreaterThan(30);
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();
    expect(useAgentStore().activeSessionId).toBe("");
    expect(wrapper.text()).toContain("可修改股票和条件后发送");

    view.prompt = "我修改后的研究范围，只查看已有数据";
    await wrapper.get("form.agent-composer").trigger("submit");
    await flushPromises();
    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).toHaveBeenCalledExactlyOnceWith("session-1", "我修改后的研究范围，只查看已有数据", "");
    wrapper.unmount();
  });

  it("preserves an existing draft when selecting an example and allows selection after clearing", async () => {
    routerHarness.route.query = { new: "true", draft: "保留股票池传入的研究问题" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const button = wrapper.get('[data-testid="research-starter-stock"]');
    expect(button.attributes("disabled")).toBeDefined();
    await button.trigger("click");
    const view = wrapper.vm as unknown as { prompt: string };
    expect(view.prompt).toBe("保留股票池传入的研究问题");
    view.prompt = "";
    await flushPromises();
    expect(button.attributes("disabled")).toBeUndefined();
    await button.trigger("click");
    expect(view.prompt).toContain("招商银行");
    expect(submitTurn).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("reloads an existing conversation from its exact CID without creating or sending", async () => {
    routerHarness.route.query = { session: "session-1" };
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();

    expect(useAgentStore().activeSessionId).toBe("session-1");
    expect(getAgentSession).toHaveBeenCalledTimes(1);
    expect(createAgentSession).not.toHaveBeenCalled();
    expect(submitTurn).not.toHaveBeenCalled();
    expect(routerHarness.replace).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("shows first-session maintenance rejection and preserves the draft without retry", async () => {
    listAgentSessions.mockResolvedValueOnce({ sessions: [], total: 0 });
    createAgentSession.mockRejectedValueOnce(new AgentRequestError("小巴正在维护，请稍后重试。", 503, "chat_maintenance"));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "保留这条首次提问";
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("保留这条首次提问");
    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("小巴正在维护，请稍后重试。");
    wrapper.unmount();
  });

  it("shows an unknown first-session creation outcome without automatically creating again", async () => {
    listAgentSessions.mockResolvedValueOnce({ sessions: [], total: 0 });
    createAgentSession.mockRejectedValueOnce(new Error("创建会话结果未知，请核对后再操作。"));
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as { prompt: string; send: () => Promise<void> };
    view.prompt = "不要丢失这条问题";
    await view.send();
    await flushPromises();
    expect(view.prompt).toBe("不要丢失这条问题");
    expect(createAgentSession).toHaveBeenCalledTimes(1);
    expect(submitTurn).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("创建会话结果未知，请核对后再操作。");
    wrapper.unmount();
  });

  it("permanently deletes a selected history conversation and opens a blank draft", async () => {
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never);
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const session = useAgentStore().sessions[0];
    listAgentSessions.mockResolvedValue({ sessions: [], total: 0 });

    await (wrapper.vm as unknown as {
      deleteHistorySession: (item: typeof session) => Promise<void>;
    }).deleteHistorySession(session);

    expect(deleteAgentSession).toHaveBeenCalledWith("session-1", "");
    expect(useAgentStore().activeSessionId).toBe("");
    expect(useAgentStore().sessions).toEqual([]);
  });

  it("batch archives selected history conversations", async () => {
    vi.spyOn(ElMessageBox, "confirm").mockResolvedValue("confirm" as never);
    listAgentSessions.mockResolvedValue({
      sessions: [
        { session_id: "session-1", trace_id: "trace-1", title: "会话一" },
        { session_id: "session-2", trace_id: "trace-2", title: "会话二" },
      ],
      total: 2,
    });
    const wrapper = shallowMount(AgentView, { global: { plugins: [ElementPlus] } });
    await flushPromises();
    const view = wrapper.vm as unknown as {
      showHistory: () => Promise<void>;
      toggleAllHistory: (selected: boolean) => void;
      batchArchiveHistory: () => Promise<void>;
    };
    await view.showHistory();
    view.toggleAllHistory(true);
    await view.batchArchiveHistory();

    expect(updateAgentSession).toHaveBeenCalledTimes(2);
    expect(updateAgentSession).toHaveBeenCalledWith("session-1", { status: "archived" }, "");
    expect(updateAgentSession).toHaveBeenCalledWith("session-2", { status: "archived" }, "");
  });
});
