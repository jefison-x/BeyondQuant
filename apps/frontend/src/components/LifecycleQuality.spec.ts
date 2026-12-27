import { mount, flushPromises } from "@vue/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import LifecycleQuality from "./LifecycleQuality.vue";

const testMount = () => mount(LifecycleQuality, {
  global: { stubs: {
    ElTag: { template: "<span><slot /></span>" },
    ElButton: { template: '<button :type="nativeType"><slot /></button>', props: ["nativeType"] },
    ElPagination: { template: '<button class="next" @click="$emit(\'current-change\',2)">下一页</button>' },
  } },
});

afterEach(() => vi.unstubAllGlobals());

it("reads the shared Product API, keeps the version and clears stale rows on conflict", async () => {
  const page = { source: "stock_basic", source_version: "source", version: "v", dates: ["20250501"],
    total: 36, conflicts: 1, reviews: 26, matches: 27, offset: 0, items: [
      { code: "000001.SZ", name: "测试", severity: "review", group: "D", dates: { list_date: "20250430" }, reasons: ["missing_end"] },
    ] };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(page)).mockResolvedValueOnce(new Response(null, {status: 409}));
  vi.stubGlobal("fetch", fetch);
  const view = testMount();
  await flushPromises();
  expect(fetch.mock.calls[0][0]).toContain("/api/product/data-center/lifecycle-quality?dataset=stocks");
  expect(view.text()).toContain("缺终止日期");
  expect(view.text()).toContain("2025-04-30");
  await view.get(".next").trigger("click");
  await flushPromises();
  expect(fetch.mock.calls[1][0]).toContain("offset=25&version=v");
  expect(view.text()).toContain("来源已更新");
  expect(view.text()).not.toContain("000001.SZ");
});

it("distinguishes missing sources from empty results and switches dataset", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ version: null })));
  vi.stubGlobal("fetch", fetch);
  const view = testMount();
  await flushPromises();
  expect(view.text()).toContain("尚无可核验的本地快照");
  await view.findAll(".sources button").at(-1)!.trigger("click");
  await flushPromises();
  expect(fetch.mock.calls[1][0]).toContain("dataset=industries");
});
