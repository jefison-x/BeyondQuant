import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createPinia } from "pinia";
import FundCatalogue from "./FundCatalogue.vue";

const publishedAt = "2026-12-25T11:10:00Z";
const version = {
  version_id: "version-1", published_at: publishedAt, row_count: 26, mode: "full",
  coverage: { provider: "tushare", endpoint: "fund_basic", shards: [
    { market: "E", status: "L", row_count: 25 }, { market: "O", status: "D", row_count: 1 },
  ], missing_fields: { benchmark: 0, custodian: 1 } },
};
const fund = {
  ts_code: "512480.SH", name: "半导体ETF", market: "E", status: "L",
  management: "某基金管理公司", categories: ["ETF"], missing_fields: ["custodian"],
};
const initialPage = { version, items: [fund], total: 26, offset: 0, limit: 25 };

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "content-type": "application/json" } });
}

const button = { template: '<button :type="$attrs[\'native-type\'] || \'button\'"><slot /></button>' };
const drawer = { props: ["modelValue", "title"], template: '<aside v-if="modelValue"><h2>{{ title }}</h2><slot /></aside>' };
const pagination = {
  emits: ["current-change"],
  template: '<button @click="$emit(\'current-change\', 2)">下一页</button>',
};
const global = { plugins: [createPinia()], stubs: { ElButton: button, ElDrawer: drawer, ElPagination: pagination, ElTag: true, ElAlert: true } };
const root = "/api/product/data-center/fund-catalog";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("fund directory Product API", () => {
  it("uses the server for all filters and pagination and loads only the selected details and disclosure", async () => {
    const fetch = vi.fn((url: string) => {
      if (url.endsWith("/managers")) return response({ symbol: fund.ts_code, coverage: "not_loaded", items: [] });
      if (url.endsWith(fund.ts_code)) return response({
        version, fund, share_classes: [{ ...fund, ts_code: "512481.SH", name: "同名份额" }],
        share_class_coverage: "name_match_only", history: [
          { version_id: "version-1", published_at: publishedAt, change: "status_changed", previous: { ...fund, status: "I" }, current: fund },
        ],
      });
      return response(initialPage);
    });
    vi.stubGlobal("fetch", fetch);
    const view = mount(FundCatalogue, { props: { standalone: true }, global });
    await flushPromises();

    expect(view.get("h1").text()).toBe("基金目录");
    expect(view.text()).toContain("托管人 1");
    expect(view.text()).not.toContain("业绩比较基准 0");
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledWith(root + "?limit=25&offset=0", expect.objectContaining({ credentials: "include" }));
    expect(view.find('[aria-label="目录同步"]').exists()).toBe(false);

    await view.get("input").setValue("半导体");
    const selects = view.findAll("select");
    await selects[0].setValue("ETF");
    await selects[1].setValue("E");
    await selects[2].setValue("L");
    await view.get("form").trigger("submit");
    await flushPromises();
    expect(fetch.mock.lastCall?.[0]).toBe(root + "?limit=25&offset=0&q=%E5%8D%8A%E5%AF%BC%E4%BD%93&market=E&status=L&category=ETF");

    await view.findAll("button").find(item => item.text() === "下一页")?.trigger("click");
    await flushPromises();
    expect(fetch.mock.lastCall?.[0]).toContain("offset=25");

    await view.get("button.fund-link").trigger("click");
    await flushPromises();
    expect(fetch.mock.lastCall?.[0]).toBe(root + "/" + fund.ts_code);
    expect(view.text()).toContain("状态 发行期 → 上市 / 存续");
    expect(view.text()).toContain("份额归属尚未经来源确认");
    await view.findAll("button").find(item => item.text() === "查询披露")?.trigger("click");
    await flushPromises();
    expect(fetch.mock.lastCall?.[0]).toBe(root + "/" + fund.ts_code + "/managers");
    expect(view.text()).toContain("暂无已保存的披露");
    view.unmount();
  });

  it.each([
    { code: "000300.SH", tracking: true }, { code: null, tracking: true }, { code: null, tracking: false },
  ])("keeps the contract separate from a current index and respects missing codes ($code, $tracking)", async ({ code, tracking }) => {
    const detail = { version, history: [], fund: { ...fund, benchmark: "组合基准 × 95% + 存款 × 5%" },
      tracking: tracking ? { index_code: code, index_name: "示例指数", bmk_level: "一类库",
        bmk_type: "宽基", matched_count: 13, checked_at: publishedAt } : null };
    vi.stubGlobal("fetch", vi.fn((url: string) => response(url.endsWith(fund.ts_code) ? detail : initialPage)));
    const view = mount(FundCatalogue, { props: { standalone: true }, global });
    await flushPromises();
    await view.get("button.fund-link").trigger("click");
    await flushPromises();
    const info = view.get('[aria-label="ETF 跟踪关系"]').text();
    expect(view.text()).toContain(detail.fund.benchmark);
    if (code) {
      expect(info).toContain("示例指数 · 000300.SH");
      expect(info).toContain("同指数 ETF（含本基金）13 只");
      expect(info).toContain("一类库 · 宽基");
      expect(info).toContain("19:10");
    } else {
      expect(info).toContain(tracking ? "指数代码未核实" : "暂无已核验的跟踪关系");
      expect(info).not.toMatch(/13 只|示例指数|一类库/);
    }
    view.unmount();
  });

  it("preserves historical provider codes and hides manager actions for them", async () => {
    const historical = {
      ...fund, ts_code: "1610221.SZ", status: "D",
      lifecycle_warnings: ["historical_provider_code"], delist_date: "2024-06-30",
    };
    const fetch = vi.fn((url: string) => {
      if (url.endsWith("/sync")) return response({ version, runs: [] });
      if (url.endsWith(historical.ts_code)) return response({ version, fund: historical, history: [] });
      return response({ ...initialPage, items: [historical] });
    });
    vi.stubGlobal("fetch", fetch);
    const view = mount(FundCatalogue, { props: { canManage: true }, global });
    await flushPromises();
    await view.get("button.fund-link").trigger("click");
    await flushPromises();
    expect(fetch.mock.lastCall?.[0]).toBe(root + "/1610221.SZ");
    expect(view.text()).toContain("来源历史代码，仅供目录查阅");
    expect(view.text()).toContain("经理披露查询仅支持规范的六位基金代码");
    expect(view.text()).not.toMatch(/查询披露|更新披露/);
    view.unmount();
  });

  it("keeps sync admin-only and polls a queued incremental run through publication", async () => {
    vi.useFakeTimers();
    const run = { run_id: "run-2", mode: "incremental", status: "queued", requested_at: publishedAt };
    let submitted = false;
    const fetch = vi.fn((url: string, options: RequestInit) => {
      if (url.endsWith("/sync") && options.method === "POST") {
        submitted = true;
        return response({ run }, 202);
      }
      if (url.endsWith("/sync")) {
        const polled = fetch.mock.calls.filter(([url, options]) => url.endsWith("/sync") && options.method !== "POST").length;
        return response({ version, runs: submitted ? [{ ...run, status: polled > 2 ? "completed" : "running", version_id: polled > 2 ? "run-2" : null }] : [] });
      }
      return response(initialPage);
    });
    vi.stubGlobal("fetch", fetch);
    const view = mount(FundCatalogue, { props: { canManage: true }, global });
    await flushPromises();

    const runAction = view.findAll("button").find(item => item.text() === "增量同步");
    expect(runAction?.attributes("disabled")).toBeUndefined();
    await runAction?.trigger("click");
    await flushPromises();
    expect(fetch).toHaveBeenCalledWith(root + "/sync", expect.objectContaining({ method: "POST", body: '{"mode":"incremental"}' }));
    expect(view.text()).toContain("任务正在处理");
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(view.text()).toContain("版本 run-2");
    expect(view.text()).not.toContain("任务正在处理");
    expect(fetch.mock.calls.filter(([url]) => url.includes("?limit="))).toHaveLength(2);
    view.unmount();
  });
});
