import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import Panel from "./ResearchDataPreparationPanel.vue";
import {
  createConversationResearchPreparation,
  getConversationResearchPreparation,
  listConversationResearchPreparations,
  queryDataReadiness,
  retryConversationResearchPreparation,
  stopConversationResearchContinuation,
} from "@/api/dataCenter";
import type { ConversationResearchPreparationReceipt } from "@/api/dataCenter";

vi.mock("@/api/dataCenter", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/api/dataCenter")>(),
  createConversationResearchPreparation: vi.fn(),
  getConversationResearchPreparation: vi.fn(),
  listConversationResearchPreparations: vi.fn(),
  queryDataReadiness: vi.fn(),
  retryConversationResearchPreparation: vi.fn(),
  stopConversationResearchContinuation: vi.fn(),
}));

const scope = {
  symbols: ["600036.SH"], start_date: "20260101", end_date: "20260331", use_case: "research" as const,
  data_requirements: {},
};

const readiness = (verdict: "limited" | "usable", checkedScope = scope) => ({
  schema_version: "data-readiness-product.v1" as const,
  verdict,
  scope: {
    symbol_count: checkedScope.symbols.length,
    symbols: [...checkedScope.symbols],
    start_date: checkedScope.start_date,
    end_date: checkedScope.end_date,
    use_case: "research" as const,
  },
  summary: { required_sessions: 60, ready_items: verdict === "usable" ? 60 : 50, missing_items: verdict === "usable" ? 0 : 10, calendar_complete: true },
  datasets: verdict === "usable" ? [] : [{ label: "估值数据", state: "missing" as const, missing_count: 10 }],
  issues: [], issues_truncated: false, checked_against: "persisted_byq" as const,
});

const receipt = (
  status: string,
  requestId: string | null = "datademand_1",
  receiptScope = scope,
  autoStatus?: NonNullable<ConversationResearchPreparationReceipt["auto_continuation"]>["status"],
): ConversationResearchPreparationReceipt => ({
  request_id: requestId, status, scope: receiptScope,
  ...(autoStatus ? { auto_continuation: { status: autoStatus } } : {}),
});

const setPageVisibility = (visibilityState: DocumentVisibilityState) => {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: visibilityState });
};

const wrapperFor = (enabled = true) => mount(Panel, { props: {
  conversationId: "conversation-private", ownerKey: "owner-private", enabled, canContinue: true,
} });

async function openManualTools(wrapper: ReturnType<typeof wrapperFor>) {
  expect(wrapper.vm.openManualTools()).toBe(true);
  await wrapper.vm.$nextTick();
}

describe("research data preparation panel", () => {
  beforeEach(() => {
    vi.mocked(queryDataReadiness).mockReset();
    vi.mocked(createConversationResearchPreparation).mockReset();
    vi.mocked(getConversationResearchPreparation).mockReset();
    vi.mocked(retryConversationResearchPreparation).mockReset();
    vi.mocked(stopConversationResearchContinuation).mockReset();
    vi.mocked(listConversationResearchPreparations).mockReset().mockResolvedValue({ preparations: [] });
    setPageVisibility("visible");
  });

  afterEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    vi.useRealTimers();
  });

  it("keeps active task summaries compact and exposes dates on demand", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("running", "first", scope, "waiting"),
      receipt("running", "second", { ...scope, symbols: ["601398.SH"] }, "bound"),
    ] });
    const wrapper = wrapperFor();
    await flushPromises();
    const notices = wrapper.findAll(".automatic-status");
    expect(notices).toHaveLength(2);
    expect(wrapper.find(".task-notices").exists()).toBe(true);
    for (const notice of notices) {
      const details = notice.get("details");
      expect(details.attributes("open")).toBeUndefined();
      expect(details.get("summary").text()).toContain("详情");
    }
    expect(notices[0].text()).toContain("600036.SH");
    expect(notices[0].find("button").text()).toBe("停止自动续研");
    wrapper.unmount();
  });

  it("shows a manually requested active task until its terminal receipt", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("queued", "manual", scope)],
    });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(receipt("completed", "manual", scope));
    const wrapper = wrapperFor();
    await flushPromises();
    expect(wrapper.get(".automatic-status").text()).toContain("补数请求已排队");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("removes parallel task notices individually and clears the final notice automatically", async () => {
    vi.useFakeTimers();
    const second = { ...scope, symbols: ["601398.SH"] };
    const third = { ...scope, symbols: ["000001.SH"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("running", "first", scope, "bound"),
      receipt("running", "second", second, "waiting"),
      receipt("running", "third", third, "waiting"),
    ] });
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) => {
      if (id === "first") return receipt("completed", id, scope, "succeeded");
      if (id === "second") return receipt("failed", id, second, "failed");
      return receipt("completed", id, third, "succeeded");
    });
    const wrapper = wrapperFor();
    await flushPromises();
    expect(wrapper.findAll('[role="status"]')).toHaveLength(3);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).not.toContain("自动续研已完成");
    expect(wrapper.text()).not.toContain("601398.SH");
    expect(wrapper.text()).not.toContain("000001.SH");
    await vi.advanceTimersByTimeAsync(5_000);
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    expect(wrapper.emitted("completed")?.map(args => args[0]).sort()).toEqual(["first", "third"]);
    wrapper.unmount();
  });

  it("ignores an earlier progress response after stopping a parallel task", async () => {
    vi.useFakeTimers();
    const second = { ...scope, symbols: ["601398.SH"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("running", "first", scope, "bound"), receipt("running", "second", second, "waiting"),
    ] });
    let resolveOld!: (value: ConversationResearchPreparationReceipt) => void;
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) => {
      if (id === "second") return new Promise((resolve) => { resolveOld = resolve; });
      return receipt("running", "first", scope, "bound");
    });
    vi.mocked(stopConversationResearchContinuation).mockResolvedValueOnce(receipt("completed", "second", second, "cancelled"));
    const wrapper = wrapperFor();
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    await wrapper.get('.automatic-status button').trigger("click");
    expect(wrapper.text()).not.toContain("601398.SH");
    resolveOld(receipt("running", "second", second, "waiting"));
    await flushPromises();
    expect(wrapper.text()).not.toContain("601398.SH");
    wrapper.unmount();
  });

  it("discovers new tasks and never revives a terminal task from a stale list", async () => {
    vi.useFakeTimers();
    const second = { ...scope, symbols: ["601398.SH"] };
    vi.mocked(listConversationResearchPreparations)
      .mockResolvedValueOnce({ preparations: [] })
      .mockResolvedValueOnce({ preparations: [receipt("running", "second", second, "waiting")] })
      .mockResolvedValueOnce({ preparations: [receipt("completed", "second", second, "succeeded")] })
      .mockResolvedValueOnce({ preparations: [receipt("running", "second", second, "waiting")] });
    vi.mocked(getConversationResearchPreparation).mockResolvedValue(receipt("running", "second", second, "waiting"));
    const wrapper = wrapperFor();
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).toContain("601398.SH");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).not.toContain("601398.SH");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).not.toContain("601398.SH");
    wrapper.unmount();
  });

  it("prefers the terminal receipt when one list repeats a request", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("running", "duplicate", scope, "waiting"),
      receipt("completed", "duplicate", scope, "succeeded"),
    ] });
    const wrapper = wrapperFor();
    await flushPromises();
    expect(wrapper.find('[role="status"]').exists()).toBe(false);
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("does not revive a manual task from a stale queued receipt", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations)
      .mockResolvedValueOnce({ preparations: [receipt("completed", "manual", scope)] })
      .mockResolvedValueOnce({ preparations: [receipt("queued", "manual", scope)] });
    const wrapper = wrapperFor();
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    expect(wrapper.vm.openManualTools()).toBe(true);
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).toContain("补数任务已结束");
    expect(wrapper.text()).not.toContain("补数请求已排队");
    expect(wrapper.find(".automatic-status").exists()).toBe(false);
    wrapper.unmount();
  });

  it("updates one parallel task even if another status request remains pending", async () => {
    vi.useFakeTimers();
    const second = { ...scope, symbols: ["601398.SH"] };
    const third = { ...scope, symbols: ["000001.SH"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("running", "first", scope, "bound"),
      receipt("running", "second", second, "waiting"),
      receipt("running", "third", third, "waiting"),
    ] });
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) => {
      if (id === "second") return new Promise(() => {});
      if (id === "third") return receipt("completed", id, third, "succeeded");
      return receipt("running", id, scope, "bound");
    });
    const wrapper = wrapperFor();
    await flushPromises();
    wrapper.vm.refreshAfterAgentResult();
    await vi.advanceTimersByTimeAsync(0);
    expect(wrapper.text()).toContain("601398.SH");
    expect(wrapper.text()).not.toContain("000001.SH");
    wrapper.unmount();
  });

  it("does not apply old task results after switching conversations", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations)
      .mockResolvedValueOnce({ preparations: [receipt("running", "first", scope, "bound"),
        receipt("running", "second", { ...scope, symbols: ["601398.SH"] }, "waiting")] })
      .mockResolvedValueOnce({ preparations: [] });
    let resolveOld!: (value: ConversationResearchPreparationReceipt) => void;
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) => {
      if (id === "second") return new Promise((resolve) => { resolveOld = resolve; });
      return receipt("running", "first", scope, "bound");
    });
    const wrapper = wrapperFor();
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    await wrapper.setProps({ conversationId: "another-conversation" });
    await flushPromises();
    resolveOld(receipt("running", "second", { ...scope, symbols: ["601398.SH"] }, "waiting"));
    await flushPromises();
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("explains an unresolved tool after preparation and clears the hint on cancellation", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [{ ...receipt("completed"), auto_continuation: {
        status: "waiting", wait_reason: "tool_outcome_unknown",
      } }],
    });
    vi.mocked(stopConversationResearchContinuation).mockResolvedValueOnce(
      receipt("completed", "datademand_1", scope, "cancelled"),
    );
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.text()).toContain("上一轮有工具调用结果尚未确认");
    await wrapper.findAll("button").find((button) => button.text() === "停止自动续研")!.trigger("click");
    await flushPromises();
    expect(wrapper.text()).not.toContain("尚未确认");
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    expect(wrapper.emitted("continue")).toBeUndefined();
    wrapper.unmount();
  });

  it("shows and monitors automatic preparation, and stops only the pending exact continuation", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("running", "datademand_auto", scope, "waiting")],
    });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(
      receipt("completed", "datademand_auto", scope, "dispatching"),
    );
    vi.mocked(stopConversationResearchContinuation).mockResolvedValueOnce(
      receipt("completed", "datademand_auto", scope, "cancelled"),
    );
    const wrapper = wrapperFor(false);
    await flushPromises();

    expect(wrapper.text()).toContain("后台正在准备数据；完成后将自动复查并继续原研究。");
    expect(wrapper.vm.openManualTools()).toBe(false);
    expect(wrapper.find(".entry-button").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("仍需重新检查同一范围的数据覆盖");
    expect(wrapper.findAll("button").some((button) => button.text() === "停止自动续研")).toBe(true);
    expect(queryDataReadiness).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    expect(wrapper.emitted("continue")).toBeUndefined();

    await vi.advanceTimersByTimeAsync(30_000);
    await flushPromises();
    expect(getConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_auto");
    expect(wrapper.text()).toContain("正在原会话自动继续研究");

    await wrapper.findAll("button").find((button) => button.text() === "停止自动续研")!.trigger("click");
    await flushPromises();
    expect(stopConversationResearchContinuation).toHaveBeenCalledWith("conversation-private", "datademand_auto");
    expect(wrapper.text()).not.toContain("自动续研已停止");
    expect(wrapper.findAll("button").some((button) => button.text().includes("查看补数详情"))).toBe(true);
    expect(queryDataReadiness).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("refreshes a bound continuation promptly and removes its temporary notice after success", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("completed", "datademand_bound", scope, "bound")],
    });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(
      receipt("completed", "datademand_bound", scope, "succeeded"),
    );
    const wrapper = wrapperFor(false);
    await flushPromises();

    expect(wrapper.find('[role="status"]').text()).toContain("小巴正在继续研究");
    await vi.advanceTimersByTimeAsync(2_999);
    expect(getConversationResearchPreparation).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    await flushPromises();
    expect(getConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_bound");
    expect(wrapper.find('[role="status"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("refreshes waiting continuation state when the original Agent turn finishes", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("running", "datademand_waiting", scope, "waiting")],
    });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(
      receipt("completed", "datademand_waiting", scope, "succeeded"),
    );
    const wrapper = wrapperFor(false);
    await flushPromises();

    expect(wrapper.find('[role="status"]').exists()).toBe(true);
    expect(getConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.vm.refreshAfterAgentResult();
    await vi.advanceTimersByTimeAsync(0);
    await flushPromises();

    expect(getConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_waiting");
    expect(wrapper.find('[role="status"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("labels index valuation preparation separately from index history", async () => {
    const indexValuationScope = {
      asset_type: "index" as const, symbols: ["000905.SH"], start_date: "20211129", end_date: "20261124",
      use_case: "research" as const, data_requirements: { index_valuation: ["pe", "pe_ttm", "pb"] },
    };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("running", "datademand_index_valuation", indexValuationScope, "waiting")],
    });
    const wrapper = wrapperFor();
    await flushPromises();
    expect(wrapper.text()).toContain("指数估值：等待自动续研");
    expect(wrapper.text()).toContain("研究范围：中证500历史估值（市盈率、市盈率 TTM、市净率） · 000905.SH");
    wrapper.unmount();
  });

  it("pauses receipt polling while hidden and leaves bound root cancellation to the chat Stop action", async () => {
    vi.useFakeTimers();
    setPageVisibility("hidden");
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("completed", "datademand_bound", scope, "bound")],
    });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(
      receipt("completed", "datademand_bound", scope, "succeeded"),
    );
    const wrapper = wrapperFor();
    await flushPromises();

    expect(wrapper.text()).toContain("请使用会话下方的“停止本轮”");
    expect(wrapper.findAll("button").some((button) => button.text().includes("停止自动续研"))).toBe(false);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(getConversationResearchPreparation).not.toHaveBeenCalled();

    setPageVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
    await flushPromises();
    expect(getConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_bound");
    expect(wrapper.find('[role="status"]').exists()).toBe(false);
    expect(stopConversationResearchContinuation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("does not show completed notices after reopening or on a fresh receipt", async () => {
    const completed = receipt("completed", "datademand_bound", scope, "succeeded");
    vi.mocked(listConversationResearchPreparations)
      .mockResolvedValueOnce({ preparations: [completed] })
      .mockResolvedValueOnce({ preparations: [completed] })
      .mockResolvedValueOnce({ preparations: [
        receipt("completed", "datademand_next", { ...scope, start_date: "20260105" }, "succeeded"),
        completed,
      ] });
    for (let index = 0; index < 3; index++) {
      const wrapper = wrapperFor();
      await flushPromises();
      expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
      expect(wrapper.find('button[aria-label="关闭自动续研提示"]').exists()).toBe(false);
      wrapper.unmount();
    }
  });

  it("hides manual preparation in an idle conversation until opened explicitly", async () => {
    const wrapper = wrapperFor();
    await flushPromises();

    expect(wrapper.vm.manualToolsAvailable).toBe(true);
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    await openManualTools(wrapper);
    expect(wrapper.find("textarea").exists()).toBe(true);

    await wrapper.get(".entry-button").trigger("click");
    expect(wrapper.find('[aria-label="研究数据准备"]').exists()).toBe(false);
    expect(queryDataReadiness).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("submits only the freshly checked scope after the user explicitly asks for preparation", async () => {
    vi.mocked(queryDataReadiness).mockResolvedValueOnce(readiness("limited"));
    vi.mocked(createConversationResearchPreparation).mockResolvedValueOnce(receipt("queued"));
    const wrapper = wrapperFor();
    await flushPromises();
    await openManualTools(wrapper);
    await wrapper.get("textarea").setValue("600036.SH");
    const dates = wrapper.findAll('input[type="date"]');
    await dates[0]!.setValue("2026-01-01");
    await dates[1]!.setValue("2026-03-31");
    await wrapper.findAll("button.primary-button")[0]!.trigger("click");
    await flushPromises();

    expect(queryDataReadiness).toHaveBeenCalledWith(scope);
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("所选范围部分缺失");
    expect(wrapper.text()).toContain("手动补齐后，可在这里复查并继续研究。");
    expect(wrapper.text()).not.toContain("管理员审核链接");

    await wrapper.findAll("button.primary-button").find((button) => button.text().includes("为当前会话准备缺失数据"))!.trigger("click");
    await flushPromises();
    expect(createConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", scope);
    expect(wrapper.text()).toContain("补数请求已排队");
    expect(wrapper.text()).toContain("datademand_1");
    expect(wrapper.emitted("continue")).toBeUndefined();
    wrapper.unmount();
  });

  it("accepts a sorted backend receipt for an unsorted user symbol selection without reordering submission", async () => {
    const userScope = { ...scope, symbols: ["601398.SH", "600036.SH"] };
    const sortedBackendScope = { ...userScope, symbols: ["600036.SH", "601398.SH"] };
    expect(sortedBackendScope.symbols).not.toEqual(userScope.symbols);
    vi.mocked(queryDataReadiness).mockResolvedValueOnce(readiness("limited", userScope));
    vi.mocked(createConversationResearchPreparation).mockResolvedValueOnce(receipt("queued", "datademand_2", sortedBackendScope));
    const wrapper = wrapperFor();
    await flushPromises();
    await openManualTools(wrapper);
    await wrapper.get("textarea").setValue("601398.SH, 600036.SH");
    const dates = wrapper.findAll('input[type="date"]');
    await dates[0]!.setValue("2026-01-01");
    await dates[1]!.setValue("2026-03-31");
    await wrapper.findAll("button.primary-button")[0]!.trigger("click");
    await flushPromises();

    expect(queryDataReadiness).toHaveBeenCalledWith(userScope);
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    await wrapper.findAll("button.primary-button").find((button) => button.text().includes("为当前会话准备缺失数据"))!.trigger("click");
    await flushPromises();

    expect(createConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", userScope);
    expect(wrapper.text()).toContain("补数请求已排队");
    expect(wrapper.text()).not.toContain("回执与刚才检查的范围不一致");
    wrapper.unmount();
  });

  it("hydrates a prior receipt but requires a fresh coverage readback before offering a draft", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [receipt("completed")] });
    vi.mocked(getConversationResearchPreparation).mockResolvedValueOnce(receipt("completed"));
    vi.mocked(queryDataReadiness).mockResolvedValueOnce(readiness("usable"));
    const wrapper = wrapperFor();
    await flushPromises();
    expect(listConversationResearchPreparations).toHaveBeenCalledWith("conversation-private");
    await openManualTools(wrapper);
    expect(wrapper.get("textarea").element).toHaveProperty("value", "600036.SH");
    expect(wrapper.text()).toContain("补数任务已结束，请复查数据覆盖");
    expect(wrapper.text()).not.toContain("带入续研草稿");
    expect(queryDataReadiness).not.toHaveBeenCalled();

    await wrapper.findAll("button").find((button) => button.text() === "只读刷新准备状态")!.trigger("click");
    await flushPromises();
    expect(getConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_1");

    await wrapper.findAll("button").find((button) => button.text() === "确认范围并检查数据")!.trigger("click");
    await flushPromises();
    expect(queryDataReadiness).toHaveBeenCalledWith(scope);
    expect(wrapper.text()).toContain("带入续研草稿");
    expect(wrapper.emitted("continue")).toBeUndefined();
    await wrapper.findAll("button").find((button) => button.text() === "带入续研草稿")!.trigger("click");
    expect(wrapper.emitted("continue")?.[0]?.[0]).toContain("600036.SH");
    expect(wrapper.emitted("continue")?.[0]?.[0]).toContain("不创建股票池");
    wrapper.unmount();
  });

  it("requires renewed explicit confirmation before retrying a failed exact-scope request", async () => {
    const failed = { ...receipt("failed"), retry_token: "retry-once", error: "供应商暂不可用" };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [failed] });
    vi.mocked(queryDataReadiness).mockResolvedValueOnce(readiness("limited"));
    vi.mocked(retryConversationResearchPreparation).mockResolvedValueOnce(receipt("queued"));
    const wrapper = wrapperFor();
    await flushPromises();
    await openManualTools(wrapper);
    await wrapper.get("button.primary-button").trigger("click");
    await flushPromises();

    expect(wrapper.text()).toContain("补数失败");
    expect(wrapper.text()).toContain("供应商暂不可用");
    const retryButton = wrapper.findAll("button").find((button) => button.text().includes("确认重试此补数请求"))!;
    expect((retryButton.element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get('.retry-box input[type="checkbox"]').setValue(true);
    await retryButton.trigger("click");
    await flushPromises();
    expect(retryConversationResearchPreparation).toHaveBeenCalledWith("conversation-private", "datademand_1", "retry-once");
    expect(wrapper.text()).toContain("补数请求已排队");
    wrapper.unmount();
  });

  it("shows an unpublished-data receipt without treating it as a queued job", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      { ...receipt("not_published", null), error: "当日收盘行情尚未发布" },
    ] });
    vi.mocked(queryDataReadiness).mockResolvedValueOnce(readiness("limited"));
    const wrapper = wrapperFor();
    await flushPromises();
    await openManualTools(wrapper);
    expect(wrapper.text()).toContain("所需行情尚未发布，暂未创建补数任务");
    expect(wrapper.text()).toContain("日历就绪不代表收盘行情已发布");
    expect(wrapper.text()).not.toContain("请求编号");
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();

    await wrapper.findAll("button.primary-button")[0]!.trigger("click");
    await flushPromises();
    expect(wrapper.findAll("button.primary-button").some((button) => button.text().includes("稍后重新检查行情是否已发布"))).toBe(true);
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("rejects a range above the 180-day preparation limit before calling Product API", async () => {
    const wrapper = wrapperFor();
    await flushPromises();
    await openManualTools(wrapper);
    await wrapper.get("textarea").setValue("600036.SH");
    const dates = wrapper.findAll('input[type="date"]');
    await dates[0]!.setValue("2026-01-01");
    await dates[1]!.setValue("2026-07-01");
    await wrapper.get("button.primary-button").trigger("click");
    expect(wrapper.text()).toContain("最多覆盖 180 个自然日");
    expect(queryDataReadiness).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});
