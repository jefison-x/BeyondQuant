import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createPinia } from "pinia";
import { useAuthStore } from "@/stores/auth";
import MacroDatabase from "./MacroDatabase.vue";

const path = "/api/product/data-center/macro";
const fields = { inc_month: "当月增量", stock_yoy_pct: "存量同比" };
const dataset = { endpoint: "sf_month", symbol: "SOCIAL_FINANCING", name: "社会融资规模", fields,
  baseline_metrics: ["stock_yoy_pct"], quality_tier: "structured", contract_version: "data.v2", formula_version: "calc.v1",
  versions: [{ stored_at: "2026-01-03T01:00:00Z", data_version: "a".repeat(64) }] };
const schedule = { enabled: false, interval_hours: 24, last_status: null, next_run_at: null };
const snapshot = { state: "ready", fields, data_version: "a".repeat(64), total_rows: 45, next_offset: 40,
  rows: [{ month: "202501", stock_yoy_pct: 0, inc_month: null }],
  integrity: { status: "partial", missing_count: 1, missing_sample: ["20250228"], valid_counts: { stock_yoy_pct: 43 } } };

function setup(admin = false, legacy = false) {
  const pinia = createPinia();
  useAuthStore(pinia).$patch({ user: { role: admin ? "admin" : "user" } });
  const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (url === path) return response(legacy
      ? { datasets: [{ endpoint: "nbs_gdp", fields: { v: "季度值" } }] }
      : { datasets: [dataset, { ...dataset, endpoint: "other", symbol: "EVENT", quality_tier: "auxiliary", baseline_metrics: [] }], schedule });
    if (url === path + "/schedule") return response({ ...schedule, ...JSON.parse(String(init.body)) });
    if (url.startsWith(path + "/history?")) return response(snapshot);
    throw Error("unexpected request");
  });
  vi.stubGlobal("fetch", fetch);
  const wrapper = mount(MacroDatabase, { global: {
    plugins: [pinia], directives: { loading: {} },
    stubs: { ElButton: { template: '<button :type="$attrs[\'native-type\'] || \'button\'"><slot /></button>' } },
  } });
  return { wrapper, fetch };
}

afterEach(() => vi.unstubAllGlobals());

describe("macro Product API", () => {
  it("reads the old catalog without requiring a schedule or new query keys", async () => {
    const { wrapper, fetch } = setup(true, true);
    await flushPromises();
    expect(fetch.mock.calls.at(-1)?.[0]).toBe(path + "/history?endpoint=nbs_gdp&offset=0");
    expect(wrapper.find("[name=scheduled]").exists()).toBe(false);
    expect(wrapper.find("tbody").exists()).toBe(true);
    wrapper.unmount();
  });

  it("pins selected metrics, version and opt-in base periods across page requests", async () => {
    const { wrapper, fetch } = setup();
    await flushPromises();
    expect(wrapper.find("[name=scheduled]").exists()).toBe(false);
    expect(wrapper.text()).toContain("data.v2");
    expect(wrapper.text()).toContain("calc.v1");
    await wrapper.get("[name=metric]").setValue("stock_yoy_pct");
    await wrapper.get("[name=version]").setValue("a".repeat(64));
    await wrapper.get("[name=include_baseline]").setValue(true);
    await wrapper.get("article form").trigger("submit");
    await flushPromises();
    expect(wrapper.text()).toContain("起始和截止日期");
    const dates = wrapper.findAll('input[type="date"]');
    await dates[0].setValue("2025-01-01");
    await dates[1].setValue("2025-12-31");
    await wrapper.get("article form").trigger("submit");
    await flushPromises();
    expect(wrapper.get("thead").text()).not.toContain("当月增量");
    expect(wrapper.get("tbody td").text()).toBe("0");
    expect(wrapper.text()).toContain("20250228");
    expect(wrapper.text()).toContain("有效 43");
    await wrapper.get("footer button:last-child").trigger("click");
    await flushPromises();
    for (const [idx,offset] of [[-2,"0"],[-1,"40"]] as const) {
      const query = new URL(fetch.mock.calls.at(idx)![0],"https://example.test").searchParams;
      expect(Object.fromEntries(query)).toEqual({ endpoint:"sf_month", metric:"stock_yoy_pct",
        start:"20250101", end:"20251231", include_baseline:"true", data_version:"a".repeat(64), offset });
    }
    await wrapper.get("aside button:last-child").trigger("click");
    await flushPromises();
    expect(fetch.mock.calls.at(-1)?.[0]).toBe(path + "/history?endpoint=other&offset=0&start=20250101&end=20251231");
    expect(wrapper.text()).toContain("辅助");
    wrapper.unmount();
  });

  it("keeps the original version on the way back to the first page", async () => {
    const { wrapper, fetch } = setup();
    await flushPromises();
    await wrapper.get("footer button:last-child").trigger("click");
    await flushPromises();
    await wrapper.get("footer button:first-child").trigger("click");
    await flushPromises();
    expect(fetch.mock.calls.at(-1)?.[0]).toBe(path + "/history?endpoint=sf_month&offset=0&data_version=" + "a".repeat(64));
    wrapper.unmount();
  });

  it("protects the form from outdated responses when the selected field changes", async () => {
    const { wrapper, fetch } = setup();
    await flushPromises();
    let resolve!: (value: Response) => void;
    const pending = new Promise<Response>(done => { resolve = done; });
    fetch.mockImplementationOnce(() => pending);
    await wrapper.get("article form").trigger("submit");
    await wrapper.get("[name=metric]").setValue("inc_month");
    resolve(new Response(JSON.stringify(snapshot)));
    await flushPromises();
    expect(wrapper.find("tbody").exists()).toBe(false);
    expect(wrapper.find("[name=include_baseline]").exists()).toBe(false);
    wrapper.unmount();
  });

  it("keeps auxiliary events separate, with visible conflicts and no substituted zero", async () => {
    const { wrapper, fetch } = setup();
    await flushPromises();
    fetch.mockImplementationOnce(async () => new Response(JSON.stringify({ ...snapshot, rows: [{
      period_end: "20261001", events: [{ title:"贷款增速", value:null, unit:"%", conflict:true }],
    }] })));
    await wrapper.get("aside button:last-child").trigger("click");
    await flushPromises();
    expect(wrapper.get("details").text()).toContain("贷款增速 —");
    expect(wrapper.get("details").text()).toContain("口径冲突");
    expect(wrapper.get("tbody th").text()).toBe("20261001");
    wrapper.unmount();
  });

  it("submits schedule edits only after explicit admin confirmation", async () => {
    const { wrapper, fetch } = setup(true);
    await flushPromises();
    await wrapper.get("[name=scheduled]").setValue(true);
    await wrapper.get("[name=interval_hours]").setValue("12");
    expect(fetch.mock.calls.some(([url]) => url.endsWith("schedule"))).toBe(false);
    await wrapper.get("form.schedule").trigger("submit");
    await flushPromises();
    const [url, init] = fetch.mock.calls.at(-1)!;
    expect(url).toBe(path + "/schedule");
    expect(init).toMatchObject({ method:"POST", credentials:"include" });
    expect(JSON.parse(String(init.body))).toEqual({ enabled:true, interval_hours:12 });
    expect(wrapper.text()).toContain("计划已保存");
    wrapper.unmount();
  });
});
