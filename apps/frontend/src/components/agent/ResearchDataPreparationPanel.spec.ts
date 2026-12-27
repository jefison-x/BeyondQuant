import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { normalizeResearchPreparationScope } from "@/researchPreparation";
import Panel from "./ResearchDataPreparationPanel.vue";
import {
  controlResearchPreparation,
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
  controlResearchPreparation: vi.fn(),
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

  it("shows long research progress and sends revision-bound pause to the original conversation", async () => {
    const task: ConversationResearchPreparationReceipt = {
      ...receipt("running", "group", scope, "waiting"),
      scope: { ...scope, symbols: ["SW2021"], asset_type: "industry", capability_id: "sw2021_comparison",
        fields: ["close"], start_date: "20211224", end_date: "20261224" },
      progress: { unit: "sessions", done: 600, total: 1200 }, control: { paused: false, revision: 0 },
    };
    vi.mocked(listConversationResearchPreparations).mockResolvedValue({ preparations: [task] });
    vi.mocked(controlResearchPreparation).mockResolvedValue({ ...task, control: { paused: true, revision: 1 } });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.text()).toContain("50%");
    await wrapper.findAll("button").find(b => b.text() === "暂停取数")!.trigger("click");
    await flushPromises();
    expect(controlResearchPreparation).toHaveBeenCalledWith("conversation-private", "group", "pause", 0);
    expect(wrapper.text()).toContain("恢复取数");
    wrapper.unmount();
  });

  it("keeps a paused subscription reachable after automatic answering stops", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValue({ preparations: [{
      ...receipt("queued", "paused", scope, "cancelled"),
      scope: { ...scope, symbols: ["场内全部"], asset_type: "series", capability_id: "market_series", fields: ["fund_screen"] },
      control: { paused: true, revision: 2 },
    }] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.text()).toContain("恢复取数");
    expect(wrapper.text()).toContain("取消任务");
    wrapper.unmount();
  });

  it("isolates incompatible receipts without making their content actionable", async () => {
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      { ...receipt("running", "private-id", scope, "waiting"), scope: { ...scope, asset_type: "unknown" } },
      { ...receipt("failed", "future", scope), scope_version: "market-scopes.v9", error: "never-render" },
      receipt("running", "future", scope, "waiting"),
      { ...receipt("running", "new-status", scope, "waiting"), status: "unrecognized" },
      receipt("running", "ok", scope, "waiting"),
    ] as ConversationResearchPreparationReceipt[] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain("3 条");
    expect(wrapper.text()).not.toMatch(/private-id|never-render/);
    expect(wrapper.findAll(".automatic-status")).toHaveLength(1);
    expect(wrapper.findAll("button")).toHaveLength(1);
    await wrapper.setProps({conversationId: "second-conversation"});
    await flushPromises();
    expect(wrapper.find('[role="alert"]').exists()).toBe(false);
    wrapper.unmount();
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

  it("discovers both industry scopes as soon as the first answer arrives, without submitting a job", async () => {
    vi.useFakeTimers();
    const industry = { ...scope, symbols: ["SW2021"], asset_type: "industry" as const, start_date: "20260301" };
    const comparison = { ...industry, capability_id: "sw2021_comparison" as const, fields: ["close"] };
    const breadth = { ...industry, capability_id: "sw2021_breadth" as const, start_date: "20260323" };
    vi.mocked(listConversationResearchPreparations)
      .mockResolvedValueOnce({ preparations: [] })
      .mockResolvedValueOnce({ preparations: [
        receipt("completed", "comparison", comparison, "waiting"),
        receipt("queued", "breadth", breadth, "waiting"),
      ] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    wrapper.vm.refreshAfterAgentResult();
    await vi.advanceTimersByTimeAsync(0);
    expect(wrapper.text()).toContain("2 组任务中，1 组数据已就绪");
    const notices = wrapper.findAll(".automatic-status");
    expect(notices).toHaveLength(2);
    expect(notices[0].get(".task-summary").text()).toContain("申万一级与宽基对照");
    expect(notices[0].get(".task-summary").text()).toContain("数据已就绪");
    expect(notices[1].get(".task-summary").text()).toContain("申万一级历史成分与广度");
    expect(notices[1].get(".task-summary").text()).toContain("排队");
    expect(notices[1].get("details").text()).toContain("2026-03-23 至 2026-03-31");
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("distinguishes queued recovery from unresolved execution without resubmitting", async () => {
    vi.useFakeTimers();
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      { ...receipt("completed", "queued", scope),
        auto_continuation: { status: "waiting", wait_reason: "recovery_pending" } },
      { ...receipt("completed", "unknown", scope),
        auto_continuation: { status: "bound", wait_reason: "dispatch_unconfirmed" } },
    ] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.text()).toContain("按顺序续研");
    expect(wrapper.text()).toContain("不会重复派发");
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    expect(retryConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("keeps a single actionable receipt per OTC screening or holdings request", async () => {
    const series = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const };
    const screen = { ...series, symbols: ["生物医药"], fields: ["fund_screen"] };
    const holdings = { ...series, symbols: ["110023.OF"], fields: ["fund_portfolio"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("queued", "screen", screen, "waiting"), receipt("running", "screen", screen, "waiting"),
      receipt("queued", "holdings", holdings, "waiting"),
    ] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    const notices = wrapper.findAll(".automatic-status");
    expect(notices).toHaveLength(2);
    expect(notices[0].text()).toContain("生物医药 · 场内外基金筛选");
    expect(notices[0].text()).toContain("2026-01-01 至 2026-03-31");
    expect(notices[1].text()).toContain("110023.OF · 基金持仓");
    expect(wrapper.text()).not.toMatch(/无法核对|fund_screen|fund_portfolio/);
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("shows the Product API correction once without retrying an unsuccessful screening", async () => {
    const screen = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const,
      symbols: ["生物医药"], fields: ["fund_screen"] };
    const failed = { ...receipt("failed", "screen", screen, "failed"), error: "请核对候选范围或调整主题。" };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [failed, failed] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain("生物医药 · 场内外基金筛选");
    expect(wrapper.text().split(failed.error)).toHaveLength(2);
    expect(retryConversationResearchPreparation).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it.each([
    ["moneyflow", "个股资金流向"], ["margin_detail", "个股融资融券明细"], ["block_trade", "大宗交易"],
    ["top_list", "龙虎榜明细"], ["top_inst", "龙虎榜机构交易"], ["hk_hold", "沪深股通持股"],
    ["stk_holdernumber", "股东人数"], ["top10_holders", "十大股东"], ["pledge_stat", "股权质押统计"],
    ["pledge_detail", "股权质押明细"], ["share_float", "限售解禁"], ["stk_holdertrade", "股东增减持"],
    ["repurchase", "股份回购"],
    ["forecast", "业绩预告"], ["express", "业绩快报"], ["disclosure_date", "财报披露日程"],
    ["fina_mainbz", "主营业务构成"], ["fina_audit", "财报审计意见"],
  ])("renders the verified single-stock %s receipt", async (endpoint, label) => {
    const series = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const,
      fields: [endpoint] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("completed", "income", series, "waiting")],
    });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.get(".task-summary").text()).toContain(label);
    wrapper.unmount();
  });

  it.each([
    ["fund_peer", "510300.SH", "同类基金比较"], ["fund_peer", "110023.OF", "同类基金比较"],
    ["fund_benchmark", "ALL", "基金业绩基准"], ["fund_filing", "创新药", "新发基金申报"],
  ])("presents the %s projection with the exact %s scope", async (endpoint, symbol, label) => {
    const series = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const,
      fields: [endpoint], symbols: [symbol] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("completed", "fund", series, "waiting")],
    });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.get(".task-summary").text()).toContain(symbol + " · " + label);
    wrapper.unmount();
  });

  it.each([
    ["moneyflow_hsgt", "HSGT", "沪深港通资金流向"], ["margin", "SSE", "交易所融资融券汇总"],
    ["margin", "SZSE", "交易所融资融券汇总"], ["margin", "BSE", "交易所融资融券汇总"],
  ])("separates %s market %s from one stock", async (endpoint, symbol, label) => {
    const series = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const,
      fields: [endpoint], symbols: [symbol] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [receipt("completed", "market", series, "waiting")],
    });
    const wrapper = wrapperFor(false);
    await flushPromises();
    expect(wrapper.get(".task-summary").text()).toContain(symbol + " · " + label);
    for (const invalid of [{ symbols: ["600036.SH"] }, { fields: ["moneyflow"] }, { symbols: ["ALL"] }]) {
      expect(normalizeResearchPreparationScope({ ...series, ...invalid }, { allowSeries: true })).toBeNull();
    }
    wrapper.unmount();
  });

  it("distinguishes reports for the same symbol and never treats a delayed dispatch as an unknown or a failure", async () => {
    vi.useFakeTimers();
    const series = { ...scope, asset_type: "series" as const, capability_id: "market_series" as const };
    const income = { ...series, fields: ["income"] };
    const cashflow = { ...series, fields: ["cashflow"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      { ...receipt("completed", "income", income),
        auto_continuation: { status: "waiting", wait_reason: "tool_outcome_unknown" } },
      { ...receipt("completed", "cash", cashflow),
        auto_continuation: { status: "dispatching", wait_reason: "continuation_delayed" } },
    ] });
    const wrapper = wrapperFor(false);
    await flushPromises();
    const [first, second] = wrapper.findAll(".automatic-status");
    expect(first.get(".task-summary").text()).toContain("利润表");
    expect(second.get(".task-summary").text()).toContain("现金流量表");
    expect(first.text()).toContain("上一轮有工具调用结果尚未确认");
    expect(first.text()).not.toContain("续研等待较久");
    expect(second.text()).toContain("续研等待较久");
    expect(second.text()).not.toMatch(/尚未确认|失败|正在原会话自动继续研究/);
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) =>
      receipt("completed", id, id === "income" ? income : cashflow, "succeeded"));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).not.toMatch(/尚未确认|续研等待较久/);
    expect(wrapper.emitted("completed")).toHaveLength(2);
    expect(retryConversationResearchPreparation).not.toHaveBeenCalled();
    expect(createConversationResearchPreparation).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("discloses a failed peer while another scope continues, then clears transient status", async () => {
    vi.useFakeTimers();
    const peer = { ...scope, symbols: ["601398.SH"] };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({ preparations: [
      receipt("completed", "one", scope, "waiting"),
      receipt("running", "two", peer, "waiting"),
    ] });
    vi.mocked(getConversationResearchPreparation).mockImplementation(async (_conversation, id) => id === "one"
      ? receipt("completed", id, scope, "bound")
      : receipt("failed", id, peer, "failed"));
    const wrapper = wrapperFor(false);
    await flushPromises();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(wrapper.text()).toContain("601398.SH");
    expect(wrapper.text()).toContain("该组未完成");
    expect(wrapper.text()).toContain("小巴正在继续研究");
    expect(wrapper.findAll("button")).toHaveLength(0);
    vi.mocked(getConversationResearchPreparation).mockResolvedValue(receipt("completed", "one", scope, "succeeded"));
    await vi.advanceTimersByTimeAsync(3_000);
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

  it.each(["provider", "unexpected-private-marker", undefined])("only attributes confirmed failures to the provider (%s)", async (failure_kind) => {
    const failed = { ...receipt("failed", "provider", scope, "failed"), failure_kind, error: "请稍后核对。" };
    vi.mocked(listConversationResearchPreparations).mockResolvedValueOnce({
      preparations: [failed as ConversationResearchPreparationReceipt],
    });
    const wrapper = wrapperFor();
    await flushPromises();
    expect(wrapper.text()).toContain("补数失败");
    expect(wrapper.text().includes("数据源异常")).toBe(failure_kind === "provider");
    expect(wrapper.text()).not.toContain("unexpected-private-marker");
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
