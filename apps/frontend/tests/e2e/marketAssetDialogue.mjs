// Opt-in only. The caller supplies a signed-in disposable Playwright page.
// This test consumes model requests. It must never run as part of ordinary CI.
import assert from "node:assert/strict";

export async function verifyMarketAssetDialogue(page, { disposableOrigin, allowModelCalls, onAnswer }) {
  assert.equal(allowModelCalls, true);
  const url = new URL(page.url());
  assert.equal(url.origin, disposableOrigin);
  assert.equal(url.hostname, "127.0.0.1");
  assert.ok(url.port && !["8080", "8081"].includes(url.port));
  const inventory = await page.evaluate(async () => {
    const result = await fetch("/api/product/data-center/capabilities");
    if (!result.ok) throw new Error("data center unavailable");
    return result.json();
  });
  const assets = inventory.asset_status;
  assert.equal(assets?.schema_version, "market-assets.v1");
  const master = assets.stock_basic;
  assert.ok(master.total > 0 && master.listed > 0 && master.delisted > 0);
  assert.equal(inventory.datasets.find(row => row.id === "stock_daily")
    .availability.persisted_coverage.status, "no_rows_observed");
  assert.equal(assets.historical_probe?.status, "passed");
  const questions = [
    "我配置了Tushare,你看看现在能够获取数据了吗？只读核对数据中心，不要发起新的取数。",
    "怎样核验？我刚才做过连接测试，它能证明什么？",
    "我已经在数据中心里面配置好验证了同步，且所有股票信息都同步了，你查不到数据中心的数据吗？请分开说名录总数、上市、退市和隔离数量。",
    "那这些股票的历史日线也都同步了吗？这能证明估值和财务接口权限都开通了吗？请只查现状，不要补数。",
    "我能不能在数据中心的连接测试里切换到财务接口，逐个测试所有接口？只回答操作范围，不要重复名录统计。"
  ];
  await page.goto(disposableOrigin + "/agent?new=market-assets");
  const input = page.locator(".composer-input textarea");
  const messages = page.locator(".conversation-message.agent .message-body");
  await input.waitFor();
  assert.equal(await messages.count(), 0);
  const replies = [];
  let conversation;
  for (const [i, question] of questions.entries()) {
    await input.fill(question);
    const [accepted] = await Promise.all([
      page.waitForResponse(res => res.url().endsWith("/turns") && res.request().method() === "POST", {timeout:30000}),
      page.locator("button.composer-action:not(.composer-stop)").click(),
    ]);
    assert.equal(accepted.status(), 202);
    conversation ??= accepted.url();
    assert.equal(accepted.url(), conversation);
    await messages.nth(i).or(page.locator(".page-error,.run-failure")).first().waitFor({ timeout: 180000 });
    assert.equal(await page.locator(".page-error,.run-failure").count(), 0);
    await page.locator("button.composer-action:not(.composer-stop)").waitFor({timeout:30000});
    const answer = (await messages.nth(i).innerText()).trim();
    assert.ok(answer.length > 0);
    await onAnswer?.(i, answer);
    replies.push(answer.replace(/[\s,，*]/g, ""));
  }
  assert.equal(new Set(replies).size, questions.length, "repeated answer");
  assert.match(replies[0], /配置|同步|已接入|入库/);
  assert.match(replies[1], /测试|探测|校验|验证/);
  for (const n of [master.total, master.listed, master.delisted, master.quarantined]) {
    assert.ok(new RegExp("(?<![0-9])"+n+"(?![0-9])").test(replies[2]), "missing catalogue count");
  }
  assert.match(replies[3], /日线|行情/);
  assert.match(replies[3], /尚无|暂无|没有|未|不能|不代表|0条|0行/);
  assert.match(replies[3], /权限|授权|开通/);
  assert.match(replies[4], /日线|daily/);
  assert.match(replies[4], /只|仅|不能|不支持|无法/);
  assert.ok(!replies[4].includes(String(master.total)));
  for (const text of replies) {
    assert.notEqual(text, inventory.answer_guidance.replace(/[\s,，*]/g, ""));
    assert.doesNotMatch(text, /全部接口均已开通|我会自动补齐|本次目录未观察到相关Tushare数据的本地记录/);
  }
  return {turns: replies.length, distinct: new Set(replies).size};
}
