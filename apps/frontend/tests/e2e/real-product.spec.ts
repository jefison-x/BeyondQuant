import { expect, test, type Locator, type Page } from "@playwright/test";
import { dismissModelSetup } from "./modelSetupDismissal";

test.beforeEach(async ({ page }) => { await dismissModelSetup(page); });
async function openUserDestination(page: Page, label: string) {
  await page.getByTitle(/用户设置/).click();
  await page.getByRole("menuitem", { name: label }).click();
}

async function enterStudyDates(dialog: Locator, dates: string[]) {
  const fields = dialog.locator(".dates input");
  await expect(fields).toHaveCount(dates.length);
  for (const [index, date] of dates.entries()) {
    const field = fields.nth(index);
    await field.fill(date);
    await field.press("Enter");
    await expect(field).toHaveValue(date);
  }
  await expect(dialog.getByTestId("ml-save")).toBeEnabled();
}

async function openStockPoolForm(page: Page) {
  await page.locator(".workspace-actions")
    .getByRole("button", { name: "新建股票池", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "创建版本化股票池" });
  await expect(dialog).toBeVisible();
  return dialog;
}

test("R3 legacy feedback bookmarks return to the conversation", legacyFeedbackBookmarkJourney);

test("ADR-0091 ordinary-user Workspace reset through Gateway Product API", async ({ page, baseURL }) => {
  // Dedicated CI user: previous feedback/research journeys must not leak
  // pending external obligations into the successful-reset precondition.
  const username = "phase17-reset-browser";
  const password = "test-password-123";
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  page.on("request", request => {
    const url = new URL(request.url());
    if (["http:", "https:"].includes(url.protocol) && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);

  const identity = await (await page.request.get("/api/product/auth/me")).json();
  expect(identity.subject).toBe(username);
  expect(identity.role).toBe("user");
  const taskTitle = `Phase13重置验收-${Date.now()}`;
  const created = await page.evaluate(async title => {
    const response = await fetch("/api/product/research/tasks", {
      method: "POST", credentials: "include", headers: { "content-type": "application/json" },
      body: JSON.stringify({ title, objective: "验证工作区重置经 Product API 完成" }),
    });
    if (response.status !== 201) throw new Error(`research create failed: ${response.status}`);
    return response.json();
  }, taskTitle) as { task_id: string };
  expect(created.task_id).toBeTruthy();

  await page.goto("/user/reset");
  await expect(page.getByRole("heading", { name: "重置整个工作区" })).toBeVisible();
  const runtimeResponse = page.waitForResponse(response =>
    response.url().endsWith("/v1/workspaces/current/runtime-reset") && response.request().method() === "POST");
  await page.getByRole("button", { name: "重置运行时" }).click();
  await page.getByRole("button", { name: "确认重置", exact: true }).click();
  expect((await runtimeResponse).status()).toBe(200);
  await expect(page.getByRole("status")).toContainText("运行时已重置");
  const retained = await page.evaluate(async () => {
    const response = await fetch("/api/product/research/tasks", { credentials: "include" });
    if (!response.ok) throw new Error(`research query after runtime reset failed: ${response.status}`);
    return response.json();
  }) as { tasks: Array<{ task_id: string }> };
  expect(retained.tasks.some(task => task.task_id === created.task_id)).toBe(true);

  await page.getByLabel(/输入“重置工作区”以确认/).fill("重置工作区");
  const responsePromise = page.waitForResponse(response =>
    response.url().endsWith("/v1/workspaces/current/reset") && response.request().method() === "POST");
  await page.getByRole("button", { name: "确认重置整个工作区" }).click();
  const response = await responsePromise;
  expect(response.status(), await response.text()).toBe(200);
  const receipt = await response.json();
  expect(receipt.workspace_id).toBe(identity.workspace.workspace_id);
  expect(receipt.archive.retention_days).toBe(7);
  expect(Date.parse(receipt.archive.expires_at) - Date.parse(receipt.archive.created_at)).toBe(7 * 24 * 60 * 60 * 1000);
  expect(receipt.archive.payload_sha256).toMatch(/^[0-9a-f]{64}$/);
  const afterIdentity = await (await page.request.get("/api/product/auth/me")).json();
  expect(afterIdentity).toEqual(identity);
  await expect(page.getByRole("status").last()).toContainText("工作区重置已完成");

  const after = await page.evaluate(async () => {
    const response = await fetch("/api/product/research/tasks", { credentials: "include" });
    if (!response.ok) throw new Error(`research query failed: ${response.status}`);
    return response.json();
  }) as { tasks: Array<{ task_id: string }> };
  expect(after.tasks.some(task => task.task_id === created.task_id)).toBe(false);
  await page.reload();
  await expect(page.getByRole("heading", { name: "重置整个工作区" })).toBeVisible();
  expect([...unexpectedOrigins]).toEqual([]);
});

test("real Product API login and Stock Pool create flow", async ({ page, baseURL }) => {
  const adminUsername = process.env.BYQ_E2E_ADMIN_USERNAME;
  const adminPassword = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!adminUsername || !adminPassword) {
    throw new Error("BYQ_E2E_ADMIN_USERNAME and BYQ_E2E_ADMIN_PASSWORD are required");
  }
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];

  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.protocol === "http:" || url.protocol === "https:") {
      if (url.origin !== origin) unexpectedOrigins.add(url.origin);
    }
  });
  page.on("response", (response) => {
    if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`);
  });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(adminUsername);
  await page.getByLabel("密码").fill(adminPassword);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  await expect(page.getByRole("heading", { name: "小巴投研" })).toBeVisible();

  await page.goto("/stock-pool");
  await expect(page.getByRole("heading", { name: "股票管理" })).toBeVisible();
  const dialog = await openStockPoolForm(page);
  const poolName = `CI股票池-${Date.now()}`;
  await dialog.getByPlaceholder("例如：银行观察池").fill(poolName);
  await dialog.getByPlaceholder("股票池用途或说明").fill("真实 Product API E2E");
  const stockSelect = dialog.getByTestId("stock-pool-create-search");
  const search = stockSelect.getByRole("combobox");
  await stockSelect.click();
  await expect(search).toBeFocused();
  for (const symbol of ["000001.SZ", "600000.SH"]) {
    const [response] = await Promise.all([
      page.waitForResponse((response) => {
        const url = new URL(response.url());
        return response.request().method() === "GET" &&
          url.pathname === "/api/product/data-center/securities" &&
          url.searchParams.get("query") === symbol;
      }, { timeout: 10_000 }),
      search.fill(symbol),
    ]);
    expect(response.status(), `Product stock search for ${symbol}`).toBe(200);
    const catalogue = await response.json() as { securities: Array<{ symbol: string }> };
    expect(catalogue.securities.some((item) => item.symbol === symbol), `Catalogue contains ${symbol}`).toBe(true);
    await page.getByRole("option").filter({ hasText: `（${symbol}）` }).click();
    await expect(dialog.getByRole("row").filter({ hasText: symbol })).toBeVisible();
  }

  const createdResponse = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/product/paper/pools") &&
      response.request().method() === "POST",
  );
  await dialog.getByRole("button", { name: "创建股票池", exact: true }).click();
  const response = await createdResponse;
  expect(response.status()).toBe(201);
  const created = await response.json() as { pool: { pool_id: string; current_snapshot_id: string } };
  const replaceStatus = await page.evaluate(async (pool) => {
    const result = await fetch(`/api/product/paper/pools/${pool.pool_id}/snapshot`, {
      method: "PUT", credentials: "include", headers: { "content-type": "application/json" },
      body: JSON.stringify({ expected_current_snapshot_id: pool.current_snapshot_id,
        symbols: ["000001.SZ", "300750.SZ"], idempotency_key: crypto.randomUUID() }),
    });
    return result.status;
  }, created.pool);
  expect(replaceStatus).toBe(200);
  await page.goto(`/stock-pool?pool=${created.pool.pool_id}`);
  await expect(page.getByText(poolName, { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("row", { name: "数据就绪度 已就绪" })).toBeVisible();
  await page.getByRole("tab", { name: "成员与权重" }).click();
  await expect(page.getByText("000001.SZ", { exact: true }).first()).toBeVisible();
  await page.getByRole("tab", { name: "历史版本" }).click();
  await page.getByRole("button", { name: "比较最近两个快照" }).click();
  await expect(page.getByTestId("stock-pool-snapshot-diff")).toContainText("新增");
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) {
    await page.screenshot({ path: `${evidenceDir}/01-stock-pool-closure-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: `${evidenceDir}/02-stock-pool-closure-mobile.png`, fullPage: true });
  }

  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

test("Phase 97 real backtest readable name persists and remains separate from ID", async ({ page, baseURL }) => {
  const username = process.env.BYQ_E2E_ADMIN_USERNAME;
  const password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (["http:", "https:"].includes(url.protocol) && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });
  page.on("response", response => {
    if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`);
  });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);

  const suffix = Date.now();
  const readableName = `真实回测目录验收-${suffix}`;
  const created = await page.evaluate(async ({ suffix: identity, name }) => {
    async function command(path: string, body: Record<string, unknown>) {
      const response = await fetch(`/api/product${path}`, {
        method: "POST", credentials: "include", headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(`${path} failed: ${response.status} ${await response.text()}`);
      return response.json();
    }
    const task = await command("/research/tasks", {
      title: `Phase 97 回测-${identity}`, objective: "验证可读名称与技术身份分离",
    });
    const trace = `phase97-${identity}`;
    const draft = await command("/strategies/validate", {
      task_id: task.task_id,
      strategy: {
        strategy_id: `Phase97Strategy${identity}`,
        name: "Phase 97 动量策略",
        category: "momentum",
        description: "real Product API browser evidence",
        parameters: { lookback: 20 },
        parameter_schema: { lookback: { type: "integer", minimum: 1 } },
        source_type: "python_script",
        script: "class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}",
      },
      trace_id: trace, idempotency_key: `phase97-draft-${identity}`,
    });
    const version = await command("/strategies/versions", {
      task_id: task.task_id, draft_artifact_id: draft.artifact.artifact_id,
      trace_id: trace, idempotency_key: `phase97-version-${identity}`,
    });
    const approval = await command("/strategies/approvals", {
      task_id: task.task_id, strategy_version_artifact_id: version.artifact.artifact_id,
      decision: "approved", trace_id: trace, idempotency_key: `phase97-approval-${identity}`,
    });
    const backtest = await command("/backtests", {
      name,
      task_id: task.task_id,
      strategy_version_artifact_id: version.artifact.artifact_id,
      approval_artifact_id: approval.artifact.artifact_id,
      trace_id: trace,
      idempotency_key: `phase97-backtest-${identity}`,
      universe: {
        universe_id: "phase97-fixture", version_id: "phase97-v1",
        membership_fingerprint: "49500131961e37a6c97ea664574407d3497371ad68e5b725b95b21dc8706d603",
        symbols: ["000001.SZ"],
      },
      bars: [
        { symbol: "000001.SZ", trade_date: "2026-01-05", open: 10, high: 10, low: 10, close: 10 },
        { symbol: "000001.SZ", trade_date: "2026-01-06", open: 10, high: 10, low: 10, close: 10 },
      ],
      signals: [{ symbol: "000001.SZ", trade_date: "2026-01-05", side: "buy", quantity: 100 }],
      execution: { initial_capital: 2000, commission_rate: 0, stamp_tax_rate: 0, lot_size: 100 },
    });
    const query = await fetch(`/api/product/backtests?query=${encodeURIComponent(name)}&limit=20&offset=0`, {
      credentials: "include",
    });
    if (!query.ok) throw new Error(`catalog query failed: ${query.status}`);
    return { job: backtest.job, catalog: await query.json() };
  }, { suffix, name: readableName }) as {
    job: { job_id: string; name: string };
    catalog: { total: number; backtests: Array<{ job_id: string; name: string }> };
  };

  expect(created.job.name).toBe(readableName);
  expect(created.catalog.total).toBe(1);
  expect(created.catalog.backtests[0]).toMatchObject({ job_id: created.job.job_id, name: readableName });
  await page.goto(`/backtest?job=${encodeURIComponent(created.job.job_id)}`);
  await expect(page.getByText(readableName, { exact: true }).first()).toBeVisible();
  await expect(page.getByText("回测 ID", { exact: true }).first()).toBeVisible();
  await page.getByRole("tab", { name: "技术详情" }).click();
  await expect(page.getByRole("tabpanel", { name: "技术详情" }).getByText(created.job.job_id, { exact: true })).toBeVisible();
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/97-backtest-readable-name-desktop.png`, fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".mobile-list").getByText(readableName, { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/97-backtest-readable-name-mobile.png`, fullPage: true });
  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

test("Phase 74 real LightGBM training to frozen-signal backtest journey", async ({ page, baseURL }) => {
  test.setTimeout(240_000);
  const username = process.env.BYQ_E2E_ADMIN_USERNAME, password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>(), serverErrors: string[] = [];
  page.on("request", request => { const url = new URL(request.url()); if (["http:", "https:"].includes(url.protocol) && url.origin !== origin) unexpectedOrigins.add(url.origin); });
  page.on("response", response => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });
  await page.goto("/login"); await page.getByLabel("用户名").fill(username); await page.getByLabel("密码").fill(password); await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  const poolName = `Phase 74 ML 冻结池-${Date.now()}`;
  const poolStatus = await page.evaluate(async name => (await fetch("/api/product/paper/pools", { method: "POST", credentials: "include", headers: { "content-type": "application/json" }, body: JSON.stringify({ idempotency_key: `phase74-pool-${Date.now()}`, name, pool_type: "custom", description: "真实浏览器 LightGBM 闭环", symbols: ["000001.SZ", "600000.SH"] }) })).status, poolName);
  expect(poolStatus).toBe(201);
  await page.goto("/model-research");
  await expect(page.getByRole("heading", { name: "模型研究目录与实验进程" })).toBeVisible();
  await page.getByRole("button", { name: "新建模型研究" }).first().click();
  const dialog = page.getByRole("dialog", { name: "新建模型研究" });
  const studyName = `LightGBM 收益排序-${Date.now()}`;
  await dialog.getByLabel("研究名称", { exact: true }).fill(studyName);
  await dialog.getByTestId("ml-reference-pool").click();
  await page.getByRole("option", { name: `${poolName} · 2只`, exact: true }).click();
  await enterStudyDates(dialog, ["2026-01-01", "2026-02-19", "2026-02-20", "2026-03-11", "2026-03-12", "2026-03-30"]);
  const createdResponse = page.waitForResponse(response => response.url().endsWith("/api/product/ml/strategies/versions") && response.request().method() === "POST");
  await page.getByTestId("ml-save").click();
  const saved = await createdResponse;
  expect(saved.status(), await saved.text()).toBe(201);
  const created = (await saved.json()).artifact;
  await expect(dialog).toBeHidden();
  await expect(page.locator(".research-detail").getByRole("heading", { name: studyName, exact: true })).toBeVisible();
  await expect(page.getByTestId("ml-train")).toBeEnabled();
  expect(created.task_id).toMatch(/^task_[0-9a-f]{32}$/);
  expect(created.artifact_id).toMatch(/^artifact_[0-9a-f]{32}$/);
  const requestedResponse = page.waitForResponse(response => response.url().endsWith("/api/product/research/approval-requests") && response.request().method() === "POST");
  await page.getByTestId("ml-train").click(); await page.getByLabel("确认训练范围").getByRole("button", { name: "开始训练" }).click();
  const requested = await requestedResponse;
  expect(requested.status()).toBe(201);
  expect(requested.request().postDataJSON()).toMatchObject({ request_type: "ml_strategy_version", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  const approval = (await requested.json()).request;
  expect(approval).toMatchObject({ request_type: "ml_strategy_version", status: "pending", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  const approvalCard = page.locator(".business-approval-list .request-card").filter({ hasText: approval.request_id });
  await expect(approvalCard).toContainText(created.task_id);
  await expect(approvalCard).toContainText(created.artifact_id);
  const decisionResponse = page.waitForResponse(response => response.url().endsWith(`/api/product/research/approval-requests/${approval.request_id}/decision`) && response.request().method() === "POST");
  await approvalCard.getByRole("button", { name: "批准", exact: true }).click();
  await page.getByPlaceholder("审批理由").fill("确认该冻结模型策略用于本次可信训练");
  const refreshedDetailResponse = page.waitForResponse(async response => {
    if (!response.url().endsWith(`/api/product/ml/studies/${created.artifact_id}`) || response.request().method() !== "GET" || response.status() !== 200) return false;
    const detail = await response.json();
    return detail.study?.artifact_id === created.artifact_id && /^artifact_[0-9a-f]{32}$/.test(String(detail.approval_artifact_id ?? ""));
  });
  await page.getByRole("button", { name: "确认批准" }).click();
  const decision = await decisionResponse;
  expect(decision.status()).toBe(200);
  const decided = (await decision.json()).request;
  expect(decided).toMatchObject({ request_id: approval.request_id, status: "approved", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  expect(decided.domain_artifact_id).toMatch(/^artifact_[0-9a-f]{32}$/);
  expect((await (await refreshedDetailResponse).json()).approval_artifact_id).toBe(decided.domain_artifact_id);
  await expect(page.getByText("按需加载研究详情...")).toHaveCount(0);
  await expect(approvalCard).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("ml-train")).toBeVisible();
  await page.getByTestId("ml-train").click(); await page.getByLabel("确认训练范围").getByRole("button", { name: "开始训练" }).click();
  await expect(page.getByTestId("ml-predict")).toBeVisible({ timeout: 120_000 });
  await expect(page.getByText("训练结果")).toBeVisible();
  await page.getByTestId("ml-predict").click(); await expect(page.getByTestId("ml-backtest")).toBeVisible({ timeout: 120_000 });
  await page.getByRole("tab", { name: "预测结果" }).click();
  await expect(page.getByRole("columnheader", { name: "排名" })).toBeVisible();
  await page.getByTestId("ml-backtest").click(); await expect(page.getByRole("button", { name: "查看完整回测" })).toBeVisible({ timeout: 120_000 });
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) { await page.screenshot({ path: `${evidenceDir}/01-lightgbm-desktop.png`, fullPage: true }); await page.setViewportSize({ width: 390, height: 844 }); await page.screenshot({ path: `${evidenceDir}/02-lightgbm-mobile.png`, fullPage: true }); }
  expect([...unexpectedOrigins]).toEqual([]); expect(serverErrors).toEqual([]);
});

test("Phase 86 real HS300 regime experts to routed frozen-signal backtest journey", async ({ page, baseURL }) => {
  test.setTimeout(360_000);
  const username = process.env.BYQ_E2E_ADMIN_USERNAME, password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>(), serverErrors: string[] = [];
  page.on("request", request => { const url = new URL(request.url()); if (["http:", "https:"].includes(url.protocol) && url.origin !== origin) unexpectedOrigins.add(url.origin); });
  page.on("response", response => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });
  await page.goto("/login"); await page.getByLabel("用户名").fill(username); await page.getByLabel("密码").fill(password); await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  const poolName = `Phase 86 状态专家池-${Date.now()}`;
  const poolStatus = await page.evaluate(async name => (await fetch("/api/product/paper/pools", { method: "POST", credentials: "include", headers: { "content-type": "application/json" }, body: JSON.stringify({ idempotency_key: `phase86-pool-${Date.now()}`, name, pool_type: "custom", description: "真实浏览器沪深300状态专家闭环", symbols: ["000001.SZ", "600000.SH"] }) })).status, poolName);
  expect(poolStatus).toBe(201);
  await page.goto("/model-research");
  await expect(page.getByRole("heading", { name: "模型研究目录与实验进程" })).toBeVisible();
  await page.getByRole("button", { name: "新建模型研究" }).first().click();
  const dialog = page.getByRole("dialog", { name: "新建模型研究" });
  await dialog.getByText("市场状态专家", { exact: true }).click();
  const studyName = `沪深300市场状态专家模型-${Date.now()}`;
  await dialog.getByLabel("研究名称").fill(studyName);
  await dialog.getByTestId("ml-reference-pool").click();
  await page.getByRole("option", { name: `${poolName} · 2只`, exact: true }).click();
  await expect(dialog.getByText("沪深300状态专家", { exact: true })).toBeVisible();
  await expect(dialog.getByTestId("ml-expert-risk_on")).toBeVisible();
  await enterStudyDates(dialog, ["2025-10-01", "2026-02-28", "2026-03-12", "2026-03-30"]);
  const createdResponse = page.waitForResponse(response => response.url().endsWith("/api/product/ml/strategies/versions") && response.request().method() === "POST");
  await page.getByTestId("ml-save").click();
  const saved = await createdResponse;
  expect(saved.status(), await saved.text()).toBe(201);
  const created = (await saved.json()).artifact;
  await expect(dialog).toBeHidden();
  await expect(page.locator(".research-detail").getByRole("heading", { name: studyName, exact: true })).toBeVisible();
  await expect(page.getByTestId("ml-train")).toBeEnabled();
  expect(created.task_id).toMatch(/^task_[0-9a-f]{32}$/);
  expect(created.artifact_id).toMatch(/^artifact_[0-9a-f]{32}$/);
  const requestedResponse = page.waitForResponse(response => response.url().endsWith("/api/product/research/approval-requests") && response.request().method() === "POST");
  await page.getByTestId("ml-train").click();
  await page.getByLabel("确认训练范围").getByRole("button", { name: "开始训练" }).click();
  const requested = await requestedResponse;
  expect(requested.status()).toBe(201);
  expect(requested.request().postDataJSON()).toMatchObject({ request_type: "ml_strategy_version", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  const approval = (await requested.json()).request;
  expect(approval).toMatchObject({ request_type: "ml_strategy_version", status: "pending", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  const approvalCard = page.locator(".business-approval-list .request-card").filter({ hasText: approval.request_id });
  await expect(approvalCard).toContainText(created.task_id);
  await expect(approvalCard).toContainText(created.artifact_id);
  const decisionResponse = page.waitForResponse(response => response.url().endsWith(`/api/product/research/approval-requests/${approval.request_id}/decision`) && response.request().method() === "POST");
  await approvalCard.getByRole("button", { name: "批准", exact: true }).click();
  await page.getByPlaceholder("审批理由").fill("确认该冻结状态专家模型用于本次可信训练");
  const refreshedDetailResponse = page.waitForResponse(async response => {
    if (!response.url().endsWith(`/api/product/ml/studies/${created.artifact_id}`) || response.request().method() !== "GET" || response.status() !== 200) return false;
    const detail = await response.json();
    return detail.study?.artifact_id === created.artifact_id && /^artifact_[0-9a-f]{32}$/.test(String(detail.approval_artifact_id ?? ""));
  });
  await page.getByRole("button", { name: "确认批准" }).click();
  const decision = await decisionResponse;
  expect(decision.status()).toBe(200);
  const decided = (await decision.json()).request;
  expect(decided).toMatchObject({ request_id: approval.request_id, status: "approved", task_id: created.task_id, ml_strategy_artifact_id: created.artifact_id });
  expect(decided.domain_artifact_id).toMatch(/^artifact_[0-9a-f]{32}$/);
  expect((await (await refreshedDetailResponse).json()).approval_artifact_id).toBe(decided.domain_artifact_id);
  await expect(page.getByText("按需加载研究详情...")).toHaveCount(0);
  await expect(approvalCard).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("ml-train")).toBeVisible();
  await page.getByTestId("ml-train").click();
  await page.getByLabel("确认训练范围").getByRole("button", { name: "开始训练" }).click();
  await expect(page.getByTestId("ml-predict")).toBeVisible({ timeout: 180_000 });
  await expect(page.getByText("市场状态专家路由")).toBeVisible();
  await expect(page.getByText("训练模型").locator("..")).toContainText("3");
  await page.getByTestId("ml-predict").click();
  await expect(page.getByTestId("ml-backtest")).toBeVisible({ timeout: 180_000 });
  await page.getByRole("tab", { name: "预测结果" }).click();
  await expect(page.getByRole("columnheader", { name: "市场状态" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "使用专家" })).toBeVisible();
  await page.getByTestId("ml-backtest").click();
  await expect(page.getByRole("button", { name: "查看完整回测" })).toBeVisible({ timeout: 180_000 });
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) { await page.screenshot({ path: `${evidenceDir}/03-regime-experts-desktop.png`, fullPage: true }); await page.setViewportSize({ width: 390, height: 844 }); await page.screenshot({ path: `${evidenceDir}/04-regime-experts-mobile.png`, fullPage: true }); }
  expect([...unexpectedOrigins]).toEqual([]); expect(serverErrors).toEqual([]);
});

test("real Product API index pool materializes validated point-in-time weights", async ({ page, baseURL }) => {
  const username = process.env.BYQ_E2E_ADMIN_USERNAME;
  const password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if ((url.protocol === "http:" || url.protocol === "https:") && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });
  page.on("response", (response) => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  await page.goto("/stock-pool");
  const dialog = await openStockPoolForm(page);
  await dialog.getByText("指数型股票池", { exact: true }).click();
  await dialog.locator(".el-select").click();
  await expect(page.getByRole("option")).toHaveCount(6);
  await expect(page.getByRole("option", { name: /上证50/ })).toBeEnabled();
  await expect(page.getByRole("option", { name: /中证500/ })).toBeEnabled();
  await expect(page.getByRole("option", { name: /中证1000/ })).toBeEnabled();
  await page.getByRole("option", { name: /沪深300/ }).click();
  const poolName = `CI指数池-${Date.now()}`;
  await dialog.getByPlaceholder("例如：银行观察池").fill(poolName);
  const createdResponse = page.waitForResponse((response) =>
    response.url().endsWith("/api/product/paper/index-pools") && response.request().method() === "POST",
  );
  await dialog.getByRole("button", { name: "创建并生成快照" }).click();
  const response = await createdResponse;
  expect(response.status()).toBe(202);
  const created = await response.json() as { pool: { pool_id: string } };

  await expect.poll(async () => page.evaluate(async (poolId) => {
    const result = await fetch(`/api/product/paper/pools/${poolId}/materializations`, { credentials: "include" });
    if (!result.ok) return `http-${result.status}`;
    return (await result.json()).runs?.[0]?.status ?? "missing";
  }, created.pool.pool_id), { timeout: 30_000 }).toBe("succeeded");

  await page.goto(`/stock-pool?pool=${created.pool.pool_id}`);
  await expect(page.getByText(poolName, { exact: true }).first()).toBeVisible();
  await page.getByRole("tab", { name: "成员与权重" }).click();
  await expect(page.getByText("000001.SZ", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("600000.SH", { exact: true }).first()).toBeVisible();
  await page.getByRole("tab", { name: "历史版本" }).click();
  await expect(
    page.getByRole("tabpanel", { name: "历史版本" }).getByText("succeeded", { exact: true }).first(),
  ).toBeVisible();
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) {
    await page.screenshot({ path: `${evidenceDir}/01-index-pool-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: `${evidenceDir}/02-index-pool-mobile.png`, fullPage: true });
  }
  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

test("real Product API dynamic pool previews and materializes a closed rule", async ({ page, baseURL }) => {
  const username = process.env.BYQ_E2E_ADMIN_USERNAME;
  const password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if ((url.protocol === "http:" || url.protocol === "https:") && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });
  page.on("response", (response) => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  await page.goto("/stock-pool");
  const dialog = await openStockPoolForm(page);
  await dialog.getByText("动态股票池", { exact: true }).click();
  const poolName = `CI动态池-${Date.now()}`;
  await dialog.getByPlaceholder("例如：银行观察池").fill(poolName);
  const topN = dialog.getByTestId("dynamic-create-top-n").getByRole("spinbutton");
  await topN.fill("2");
  await topN.press("Tab");
  const cutoff = dialog.getByPlaceholder("默认使用当前日期前最新完整交易日");
  await cutoff.fill("2026-08-28");
  await cutoff.press("Enter");
  const previewResponse = page.waitForResponse((response) =>
    response.url().endsWith("/api/product/paper/dynamic-pools/preview") && response.request().method() === "POST",
  );
  await dialog.getByTestId("dynamic-preview").click();
  expect((await previewResponse).status()).toBe(200);
  const preview = dialog.getByTestId("dynamic-preview-result");
  await expect(preview).toContainText("符合 2 只");
  await expect(preview).toContainText("2026-08-28");
  const createResponse = page.waitForResponse((response) =>
    response.url().endsWith("/api/product/paper/dynamic-pools") && response.request().method() === "POST",
  );
  await dialog.getByRole("button", { name: "创建并生成快照" }).click();
  const response = await createResponse;
  expect(response.status()).toBe(202);
  const created = await response.json() as { pool: { pool_id: string } };
  await expect.poll(async () => page.evaluate(async (poolId) => {
    const result = await fetch(`/api/product/paper/pools/${poolId}/materializations`, { credentials: "include" });
    return result.ok ? (await result.json()).runs?.[0]?.status ?? "missing" : `http-${result.status}`;
  }, created.pool.pool_id), { timeout: 30_000 }).toBe("succeeded");
  await page.goto(`/stock-pool?pool=${created.pool.pool_id}`);
  await expect(page.getByText(poolName, { exact: true }).first()).toBeVisible();
  await expect(page.getByText("规则 v1 已保存", { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "成员与权重" }).click();
  await expect(page.getByText("300750.SZ", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("000001.SZ", { exact: true }).first()).toBeVisible();
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) {
    await page.screenshot({ path: `${evidenceDir}/03-dynamic-pool-desktop.png`, fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: `${evidenceDir}/04-dynamic-pool-mobile.png`, fullPage: true });
  }
  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

test("real Product API Paper Trading settlement, risk, detail, and bundle flow", async ({ page, baseURL }) => {
  const adminUsername = process.env.BYQ_E2E_ADMIN_USERNAME;
  const adminPassword = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!adminUsername || !adminPassword) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if ((url.protocol === "http:" || url.protocol === "https:") && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });
  page.on("response", (response) => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(adminUsername);
  await page.getByLabel("密码").fill(adminPassword);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);

  const suffix = Date.now();
  const pool = await page.evaluate(async (name) => {
    const response = await fetch("/api/product/paper/pools", {
      method: "POST", credentials: "include", headers: { "content-type": "application/json" },
      body: JSON.stringify({ idempotency_key: `paper-pool-${Date.now()}`, name, symbols: ["000001.SZ"], pool_type: "custom" }),
    });
    if (!response.ok) throw new Error(`pool create failed: ${response.status}`);
    return (await response.json()).pool;
  }, `纸面交易池-${suffix}`) as { pool_id: string; name: string };

  await page.goto("/paper-trading");
  await expect(page.getByRole("heading", { name: "模拟账户与交易监督" })).toBeVisible();
  await page.getByTestId("paper-account-name").fill(`纸面账户-${suffix}`);
  const createdAccount = page.waitForResponse((response) => response.url().endsWith("/api/product/paper/accounts") && response.request().method() === "POST");
  await page.getByRole("button", { name: "新建账户" }).click();
  expect((await createdAccount).status()).toBe(201);
  await expect(page.getByText(`纸面账户-${suffix}`, { exact: true })).toBeVisible();

  const accountId = await page.getByText(`纸面账户-${suffix}`, { exact: true }).locator("..").locator("small").textContent();
  if (!accountId) throw new Error("created paper account id missing");
  const firstOrderStatus = await page.evaluate(async ({ accountId: id, poolId: selectedPool }) => {
    const response = await fetch("/api/product/paper/orders", {
      method: "POST", credentials: "include", headers: { "content-type": "application/json" },
      body: JSON.stringify({ account_id: id, pool_id: selectedPool, symbol: "000001.SZ",
        side: "buy", quantity: 100, price: 10, trade_date: "20240102", idempotency_key: crypto.randomUUID() }),
    });
    return response.status;
  }, { accountId, poolId: pool.pool_id });
  expect(firstOrderStatus).toBe(201);
  await page.reload();

  await page.getByRole("tab", { name: "持仓" }).click();
  await expect(page.getByText("000001.SZ", { exact: true }).first()).toBeVisible();
  await page.getByRole("button", { name: "日终结算" }).click();
  const dialog = page.getByRole("dialog", { name: "手动日终结算" });
  await dialog.getByPlaceholder("YYYYMMDD").fill("20240103");
  await dialog.locator(".el-input-number input").fill("10.5");
  const settled = page.waitForResponse((response) => response.url().includes("/settlements") && response.request().method() === "POST");
  await dialog.getByRole("button", { name: "确认结算" }).click();
  expect((await settled).status()).toBe(201);
  await expect(page.getByRole("tab", { name: "结算快照" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("tabpanel", { name: "结算快照" }).getByText("20240103", { exact: true })).toBeVisible();

  await page.getByRole("tab", { name: "订单与成交" }).click();
  await page.getByText("已成交", { exact: true }).first().click();
  await expect(page.getByRole("dialog", { name: "订单审计详情" })).toBeVisible();
  await expect(page.getByText("paper-execution-v2", { exact: false })).toBeVisible();
  await page.getByRole("dialog", { name: "订单审计详情" }).locator(".el-dialog__headerbtn").click();

  await page.getByRole("tab", { name: "风险与迁移" }).click();
  const riskPanel = page.locator(".risk-panel").first();
  await riskPanel.locator(".el-input-number input").fill("500");
  const controlsSaved = page.waitForResponse((response) => response.url().endsWith("/controls") && response.request().method() === "PUT");
  await riskPanel.getByRole("button", { name: "保存风险控制" }).click();
  expect((await controlsSaved).status()).toBe(200);

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 JSON" }).click();
  const download = await downloadPromise;
  const downloadPath = await download.path();
  if (!downloadPath) throw new Error("paper account bundle download path missing");
  const imported = page.waitForResponse((response) => response.url().endsWith("/api/product/paper/accounts/import") && response.request().method() === "POST");
  await page.getByTestId("paper-import-input").setInputFiles(downloadPath);
  const importedResponse = await imported;
  expect(importedResponse.status(), await importedResponse.text()).toBe(201);
  await expect(page.getByText(new RegExp(`纸面账户-${suffix} · 导入`)).first()).toBeVisible();

  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

test("real Product API My Space credential, binding, policy, and asset import flow", async ({ page, baseURL }) => {
  const username = process.env.BYQ_E2E_ADMIN_USERNAME;
  const password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if ((url.protocol === "http:" || url.protocol === "https:") && url.origin !== origin) unexpectedOrigins.add(url.origin);
  });
  page.on("response", (response) => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);

  const suffix = Date.now();
  const result = await page.evaluate(async (id) => {
    async function request(path: string, init: RequestInit = {}) {
      const response = await fetch(`/api/product${path}`, {
        ...init, credentials: "include",
        headers: { ...(init.body ? { "content-type": "application/json" } : {}), ...(init.headers ?? {}) },
      });
      const text = await response.text();
      if (!response.ok) throw new Error(`${path} failed: ${response.status} ${text}`);
      return { body: JSON.parse(text), text };
    }
    const secret = `sk-phase37-browser-${id}`;
    const created = await request("/settings/models/credentials", { method: "POST", body: JSON.stringify({ provider: "deepseek", label: `E2E凭据-${id}`, secret, idempotency_key: `e2e-credential-${id}` }) });
    if (created.text.includes(secret) || created.text.includes("ciphertext")) throw new Error("credential response leaked secret material");
    const credential = created.body.credential;
    const profile = (await request("/settings/models/profiles", { method: "POST", body: JSON.stringify({ credential_id: credential.credential_id, key_name: `e2e-${id}`, display_name: `E2E档案-${id}`, provider: "deepseek", model: "deepseek-v4-flash", temperature: 0.2, reasoning_enabled: false }) })).body.profile;
    const settings = (await request("/settings/models")).body;
    const binding = settings.bindings.find((item: { agent_id: string }) => item.agent_id === "byq-product");
    await request("/settings/models/bindings/byq-product", { method: "PUT", body: JSON.stringify({ profile_id: profile.profile_id, expected_version: binding?.version ?? 0 }) });
    await request("/settings/agent-policy/rules", { method: "POST", body: JSON.stringify({ request_id: `e2e-policy-rule-${id}`, name: `E2E拒绝回测-${id}`, description: "real browser evidence", action: "byq_backtest_run", agent_id: "*", decision_mode: "auto_deny", risk_level: "high", priority: 10, enabled: true }) });
    await request("/paper/pools", { method: "POST", body: JSON.stringify({ idempotency_key: `e2e-asset-pool-${id}`, name: `E2E资产池-${id}`, symbols: ["000001.SZ"], pool_type: "custom" }) });
    const bundle = (await request("/settings/assets/export")).body;
    const imported = (await request("/settings/assets/import", { method: "POST", body: JSON.stringify(bundle) })).body;
    return { bundleVersion: bundle.schema_version, imported, credentialLabel: credential.label };
  }, suffix) as { bundleVersion: string; imported: { imported: { pools: number }; source_owner_reused: boolean }; credentialLabel: string };

  expect(result.bundleVersion).toBe("byq-workspace-assets-v2");
  expect(result.imported.imported.pools).toBeGreaterThanOrEqual(1);
  expect(result.imported.source_owner_reused).toBe(false);

  await openUserDestination(page, "模型配置");
  await expect(page).toHaveURL(`${origin}/user/models`);
  await expect(page.getByText(result.credentialLabel, { exact: true })).toBeVisible();
  await expect(page.getByText(`E2E档案-${suffix}`, { exact: true })).toBeVisible();
  const evidenceDir = process.env.BYQ_E2E_EVIDENCE_DIR;
  if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/01-model-settings.png`, fullPage: true });
  await openUserDestination(page, "智能助手偏好");
  await expect(page).toHaveURL(`${origin}/user/agent-policy`);
  await expect(page.getByText(`E2E拒绝回测-${suffix}`, { exact: true })).toBeVisible();
  if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/02-agent-policy.png`, fullPage: true });
  await openUserDestination(page, "资产管理");
  await expect(page).toHaveURL(`${origin}/user/assets`);
  await expect(page.getByText(`E2E资产池-${suffix}`, { exact: true }).first()).toBeVisible();
  if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/03-assets-import.png`, fullPage: true });

  await openUserDestination(page, "系统设置");
  await expect(page).toHaveURL(new RegExp(`${origin}/settings/system/overview`));
  await expect(page.getByRole("dialog").getByRole("heading", { name: "系统概览" })).toBeVisible();
  const settingsNavigation = page.getByRole("navigation", { name: "系统设置导航" });
  await settingsNavigation.getByRole("button", { name: /数据库/ }).click();
  await expect(page.getByRole("dialog").getByText("byq_domain", { exact: true })).toBeVisible();
  await settingsNavigation.getByRole("button", { name: /Plugin Center/ }).click();
  await expect(page.getByText("dsh-v0.3.0-rc.4", { exact: true })).toBeVisible();

  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
});

async function legacyFeedbackBookmarkJourney({ page, baseURL }: { page: Page; baseURL?: string }) {
  const username = process.env.BYQ_E2E_ADMIN_USERNAME;
  const password = process.env.BYQ_E2E_ADMIN_PASSWORD;
  if (!username || !password) throw new Error("BYQ_E2E admin credentials are required");
  const origin = new URL(baseURL ?? "http://127.0.0.1:18080").origin;
  const unexpectedOrigins = new Set<string>();
  const serverErrors: string[] = [];
  const consoleErrors: string[] = [];
  const feedbackRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (["http:", "https:"].includes(url.protocol) && url.origin !== origin) unexpectedOrigins.add(url.origin);
    if (url.pathname.startsWith("/api/product/feedback")) feedbackRequests.push(`${request.method()} ${url.pathname}`);
  });
  page.on("response", (response) => { if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`); });

  await page.goto("/login");
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "进入" }).click();
  await expect(page).toHaveURL(`${origin}/agent`);
  page.on("console", (entry) => { if (entry.type() === "error") consoleErrors.push(entry.text()); });
  for (const legacyPath of ["/feedback", "/settings/system/feedback", "/admin/feedback"]) {
    await page.goto(legacyPath);
    await expect(page).toHaveURL(`${origin}/agent`);
    await expect(page.getByRole("heading", { name: "小巴投研" })).toBeVisible();
  }

  await page.goto("/settings/system/overview");
  await expect(page.getByRole("navigation", { name: "系统设置导航" }).getByText("反馈审核", { exact: true })).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/feedback");
  await expect(page).toHaveURL(`${origin}/agent`);
  await expect(page.getByRole("heading", { name: "小巴投研" })).toBeVisible();
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(1);
  expect([...unexpectedOrigins]).toEqual([]);
  expect(serverErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(feedbackRequests).toEqual([]);
}

for (const viewport of ['desktop', 'mobile'] as const) {
  test(`User Agent settings real Product API persistence and owner isolation (${viewport})`, async ({ page, browser, baseURL }, testInfo) => {
    await page.setViewportSize(viewport === 'desktop' ? { width: 1440, height: 1000 } : { width: 390, height: 844 });
    const unexpected = new Set<string>();
    const errors: string[] = [];
    const origin = new URL(baseURL!).origin;
    page.on('request', request => {
      const url = new URL(request.url());
      if (['http:', 'https:'].includes(url.protocol) && url.origin !== origin) unexpected.add(url.origin);
      if (url.origin === origin && (/^\/(?:internal|mcp)\//.test(url.pathname)
        || (url.pathname.startsWith('/v1/') && !/^\/v1\/(?:agent|workflows)\//.test(url.pathname)))) unexpected.add(url.pathname);
    });
    page.on('pageerror', error => errors.push(error.message));
    await page.goto('/login');
    await page.getByLabel('用户名').fill(process.env.BYQ_USER_OPTIONS_USERNAME ?? `f6-browser-${viewport}`);
    await page.getByLabel('密码').fill(process.env.BYQ_USER_OPTIONS_PASSWORD ?? 'test-password-123');
    await page.getByRole('button', { name: '进入' }).click();
    await expect(page).toHaveURL(/\/agent$/);
    const identity = await (await page.request.get('/api/product/auth/me')).json();
    const optionsPath = `/api/product/settings/agent-execution-options`;
    const initialResponse = await page.request.get(optionsPath);
    expect(initialResponse.status()).toBe(200);
    const initial = await initialResponse.json();
    expect(initial).toMatchObject({ schema_version: 'agent-execution-options.v1', scope: 'user',
      owner_principal: identity.subject,
      options: { auto_continue: true } });
    expect(Object.entries(initial.options).filter(([key]) => key !== 'auto_continue').every(([, value]) => value === null)).toBe(true);
    await page.goto('/user/agent-policy');
    const settings = page.locator('.runtime-settings');
    await expect(settings).toContainText('本账号所有会话');
    await expect(settings.getByRole('combobox')).toHaveCount(0);
    const autoContinue = settings.getByRole('switch', { name: '允许自动接续' });
    await expect(autoContinue).toBeChecked();
    await settings.locator('.setting-value .el-switch').click();
    await expect(autoContinue).not.toBeChecked();
    const saved = page.waitForResponse(response => response.url().endsWith(optionsPath) && response.request().method() === 'PUT');
    await settings.getByRole('button', { name: '保存参数' }).click();
    const response = await saved;
    expect(response.status()).toBe(200);
    expect(response.request().postDataJSON()).toEqual({ schema_version: 'agent-execution-options.v1',
      expected_revision: initial.revision, options: { ...initial.options, auto_continue: false } });
    const updated = await response.json();
    expect(updated).toMatchObject({ scope: 'user', owner_principal: identity.subject, revision: initial.revision + 1,
      options: { ...initial.options, auto_continue: false } });
    await page.reload();
    await expect(settings.getByRole('switch', { name: '允许自动接续' })).not.toBeChecked();
    expect((await (await page.request.get(optionsPath)).json()).revision).toBe(updated.revision);
    await expect(settings.getByRole('button', { name: '保存单次请求许可' })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await settings.screenshot({ path: testInfo.outputPath(`f6-auto-continuation-${viewport}.png`) });
    const other = await browser.newContext({ baseURL });
    try {
      const otherPage = await other.newPage();
      await otherPage.goto('/login');
      await otherPage.getByLabel('用户名').fill(process.env.BYQ_USER_OPTIONS_PEER_USERNAME ?? `f6-browser-${viewport === 'desktop' ? 'mobile' : 'desktop'}`);
      await otherPage.getByLabel('密码').fill(process.env.BYQ_USER_OPTIONS_PEER_PASSWORD ?? 'test-password-123');
      await otherPage.getByRole('button', { name: '进入' }).click();
      await expect(otherPage).toHaveURL(/\/agent$/);
      const otherOptions = await otherPage.request.get(optionsPath);
      expect(otherOptions.status()).toBe(200);
      const otherSettings = await otherOptions.json();
      expect(otherSettings.owner_principal).not.toBe(identity.subject);
      expect(otherSettings).toMatchObject({ scope: 'user', options: { auto_continue: true } });
      expect((await (await page.request.get(optionsPath)).json()).options.auto_continue).toBe(false);
    } finally { await other.close(); }
    // ADR-0132 applies only to subsequent events. Re-enable automatic
    // continuation with an explicit limit and verify the saved revision.
    await settings.locator('.setting-value .el-switch').click();
    await expect(autoContinue).toBeChecked();
    const limit = settings.getByRole('textbox', { name: '自动接续次数上限，单位次' });
    await expect(limit).toHaveValue('');
    await limit.fill('1');
    const savingLimit = page.waitForResponse(r => r.url().endsWith(optionsPath) && r.request().method() === 'PUT');
    await settings.getByRole('button', { name: '保存参数' }).click();
    const limitResponse = await savingLimit;
    expect(limitResponse.status()).toBe(200);
    const limited = await limitResponse.json();
    expect(limited).toMatchObject({ revision: updated.revision + 1,
      options: { ...initial.options, max_continuations: 1 } });
    await page.reload();
    await expect(limit).toHaveValue('1');
    await expect(autoContinue).toBeChecked();
    const restored = await page.request.put(optionsPath, {
      headers: { Origin: origin },
      data: { schema_version: 'agent-execution-options.v1', expected_revision: limited.revision, options: initial.options },
    });
    expect(restored.status()).toBe(200);
    expect((await restored.json()).options).toEqual(initial.options);
    expect([...unexpected]).toEqual([]);
    expect(errors).toEqual([]);
  });
}

for (const viewport of ['desktop','mobile'] as const) {
  test(`F2 real original receipt visibility and owner isolation (${viewport})`,async ({page,browser,baseURL},testInfo) => {
    await page.setViewportSize(viewport==='desktop'?{width:1440,height:1000}:{width:390,height:844});
    const errors:string[]=[];
    let historicalConversation='';
    const origin=new URL(baseURL!).origin;
    page.on('pageerror',error=>errors.push(error.message));
    page.on('request',request=>{
      const url=new URL(request.url());
      if (['http:','https:'].includes(url.protocol) && url.origin!==origin) errors.push('foreign origin');
      if (/^\/(internal|mcp)\//.test(url.pathname)) errors.push('internal request');
    });
    page.on('response',response=>{
      if(response.status()<500)return;
      const path=new URL(response.url()).pathname;
      const family=path.startsWith('/api/auth/')?'auth':path.startsWith('/api/product/research/')?'research':
        path.startsWith('/api/product/')?'product':path.startsWith('/v1/agent/sessions')?'agent-sessions':
        path.startsWith('/v1/workflows/')?'workflow-stream':
        path.startsWith('/v1/product/conversations/')?'conversations':path.startsWith('/v1/product/')?'v1-product':
        path.startsWith('/api/agent/')?'api-agent':path.startsWith('/agent')?'agent-page':
        path.startsWith('/assets/')?'asset':path.startsWith('/v1/')?'v1-other':
        path.startsWith('/api/')?'api-other':'other';
      // The F2 fixture has a durable catalog receipt and no live Adapter
      // session. Its historical view cannot attach a real-time event stream.
      if(response.status()===503 && historicalConversation &&
        path===`/v1/workflows/${encodeURIComponent(historicalConversation)}/events`)return;
      errors.push(`${response.status()} ${response.request().method()} ${response.request().resourceType()} ${family}`);
    });
    await page.goto('/login');
    await page.getByLabel('用户名').fill('f2-browser-'+viewport);
    await page.getByLabel('密码').fill('test-password-123');
    await page.getByRole('button',{name:'进入'}).click();
    await expect(page).toHaveURL(/\/agent$/);
    const sessions=await page.request.get('/v1/agent/sessions');
    expect(sessions.ok()).toBeTruthy();
    const body=await sessions.json();
    const conversation=body.sessions[0].session_id;
    historicalConversation=conversation;
    const receiptsResponse=await page.request.get('/api/product/research/submission-watches?conversation_id='+encodeURIComponent(conversation));
    expect(receiptsResponse.status()).toBe(200);
    const receipts=await receiptsResponse.json();
    expect(receipts).toMatchObject({schema_version:'research-receipt-list.v1',conversation_id:conversation});
    const confirmed=receipts.receipts.find((row:Record<string,unknown>)=>row.status==='confirmed');
    const unknown=receipts.receipts.find((row:Record<string,unknown>)=>row.status==='needs_attention');
    expect(confirmed?.watch_id).toBeTruthy();
    expect(confirmed?.entity_id).toBeTruthy();
    expect(unknown?.watch_id).toBeTruthy();
    expect(unknown?.entity_id).toBeNull();
    const taskResponse=await page.request.get('/api/product/research/tasks/'+encodeURIComponent(confirmed.entity_id));
    expect(taskResponse.status()).toBe(200);
    expect(await taskResponse.json()).toMatchObject({task_id:confirmed.entity_id,owner_principal:'f2-browser-'+viewport});
    await page.goto('/agent?session='+encodeURIComponent(conversation));
    const panel=page.getByRole('region',{name:'研究提交回执待确认'});
    await expect(panel).toContainText('结果仍未确认');
    await expect(panel).toContainText('不代表研究或计算任务已完成');
    await expect(panel).not.toContainText('已确认创建');
    await page.reload();
    await expect(panel).toContainText('结果仍未确认');
    await expect(panel).not.toContainText('已确认创建');
    expect((await (await page.request.get('/api/product/research/submission-watches?conversation_id='+encodeURIComponent(conversation))).json()).receipts).toEqual(receipts.receipts);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await panel.screenshot({path:testInfo.outputPath('f2-receipts-'+viewport+'.png')});
    const other=await browser.newContext({baseURL});
    try {
      await other.request.post('/api/auth/login',{data:{username:'f2-browser-'+(viewport==='desktop'?'mobile':'desktop'),password:'test-password-123'}});
      const denied=await other.request.get('/api/product/research/submission-watches?conversation_id='+encodeURIComponent(conversation));
      expect([403,404]).toContain(denied.status());
      expect(await denied.text()).not.toContain('f2-original');
    } finally {await other.close();}
    expect(errors).toEqual([]);
  });
}
