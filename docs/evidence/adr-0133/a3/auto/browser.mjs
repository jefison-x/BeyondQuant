import { chromium } from 'playwright';
import assert from 'node:assert/strict';

const [username, conversation] = process.argv.slice(2);
assert.ok(username);
assert.match(conversation ?? '', /^conversation_[0-9a-f]{32}$/);
const origin = 'http://127.0.0.1:5173';
const browser = await chromium.launch({
  executablePath: '/opt/google/chrome/chrome',
  args: ['--no-sandbox', '--disable-background-networking'],
});
try {
  const page = await browser.newPage();
  const foreign = [];
  const turns = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (/^https?:$/.test(url.protocol) && url.origin !== origin) foreign.push(url.origin);
    if (request.method() === 'POST' && /\/turns(?:\/|$)/.test(url.pathname)) turns.push(url.pathname);
  });
  page.on('websocket', socket => {
    const url = new URL(socket.url());
    if (url.host !== new URL(origin).host) foreign.push(url.origin);
  });
  const login = await page.request.post(origin + '/api/auth/login', {
    data: { username, password: 'test-password-123' },
  });
  assert.equal(login.status(), 200, await login.text());
  const link = origin + '/agent?session=' + conversation;
  const answer = text => page.locator('.conversation-message.agent .message-body').filter({ hasText: text });
  const repair = process.env.A3_REPAIR === '1';
  const initial = repair ? '已提交日线补数申请。' : '记录基准值 387.25，版本 R17。';
  const continued = repair ? '复读日线确认 600036.SH 在 2024-11-18 的收盘价为 10.00 元。' : '第二期合成值 399.71，版本 R18。';
  const hint = page.locator('.research-preparation .automatic-status[role="status"]');
  const follow = process.env.A3_FOLLOW === '1';
  const question = process.env.A3_MULTI === '--failed' ? '请记录新的研究标的 AB-907。' : '刚才是哪只股票，哪一天？';
  const reply = '招商银行 600036.SH，日期为 2024-11-18。';
  const input = page.locator('.composer-input textarea');
  const draft = '再对比 512480，先不提交';
  const send = async () => {
    await page.locator('.agent-composer button.composer-action:enabled').getByText('发送',{exact:true}).waitFor({timeout:45000});
    const response = page.waitForResponse(r => r.url().endsWith('/turns') && r.request().method()==='POST');
    await page.locator('.agent-composer').getByText('发送',{exact:true}).click();
    const result = await response;
    assert.equal(result.request().postDataJSON().content,question);
    console.log('POST',result.status());
    return result;
  };
  let release, held;
  const gate = new Promise(resolve => { release = resolve; });
  const captured = new Promise(resolve => { held = resolve; });
  if (follow) await page.route('**/conversations/'+conversation+'/research-preparations/*', async route => {
    const response = await route.fetch();
    assert.equal(response.status(),200);
    const receipt = await response.json();
    assert.equal(receipt.auto_continuation.status,'waiting');
    held();
    await gate;
    await route.fulfill({response});
  }, {times:1});
  await page.goto(link);
  await answer(initial).waitFor({ timeout: 60000 });
  assert.equal(await answer(initial).count(), 1);
  const phase=process.argv[4];
  if (phase !== 'reopen') assert.equal(await answer(continued).count(), 0);
  // Data preparation has a specific status panel. SignalJob continuation
  // does not necessarily render it. Only assert disappearance if observed.
  if (repair && phase !== 'reopen') {
    await hint.locator('.task-summary').waitFor({timeout:20000});
    assert.match(await hint.innerText(), /600036/);
    assert.match(await hint.innerText(), /停止自动续研/);
    assert.ok(await hint.getByText('后台正在准备数据；完成后将自动复查并继续原研究。').count() === 1);
  }
  const sawHint = await hint.first().isVisible();
  if (process.env.A3_REQUIRE_HINT === '1') assert.ok(sawHint, 'data-preparation hint missing');
  assert.deepEqual(foreign, []);
  assert.deepEqual(turns, []);
  if (follow) {
    await input.fill(question);
    const rejected = await send();
    assert.equal(rejected.status(),503,await rejected.text());
    assert.match(await rejected.text(), /prompt_not_saved/);
    await page.getByText(question,{exact:true}).waitFor({state:'detached'});
    assert.equal(await input.inputValue(),question);
    await captured;
    console.log('PASS pending receipt held, unavailable Adapter preserved unsent follow-up');
  }
  if (phase === 'leave') {
    await page.close();
    console.log('READY');
  } else {
    if (phase !== 'reopen') console.log('READY');
    await answer(continued).waitFor({ timeout: 120000 });
    assert.equal(await answer(continued).count(), 1);
    if (follow) {
      assert.equal(await input.inputValue(),question);
      const accepted = await send();
      assert.ok(accepted.ok(),await accepted.text());
      await answer(reply).waitFor({timeout:45000});
      await input.fill(draft);
      await hint.first().waitFor({state:'detached',timeout:60000});
      const delivered = page.waitForResponse(r => r.url().includes('/research-preparations/'));
      release();
      assert.equal((await (await delivered).json()).auto_continuation.status,'waiting');
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal(await hint.count(),0);
      console.log('PASS delayed waiting receipt delivered after hint removal');
    }
    if (repair || sawHint) await hint.first().waitFor({ state: 'detached', timeout: 60000 });
    assert.equal(turns.length,follow?2:0);
    const verifyOrder = async () => {
      const messages = await page.locator('.conversation-message .message-body').allTextContents();
      assert.deepEqual(messages.map(t=>t.trim()),['核对招商银行 600036.SH 在 2024-11-18 的收盘价。',initial,continued,question,reply]);
    };
    if (follow) {
      assert.equal(await input.inputValue(),draft);
      await verifyOrder();
    }
    const refreshed = repair && page.waitForResponse(r =>
      new URL(r.url()).pathname.endsWith('/conversations/'+conversation+'/research-preparations')
      && r.status() === 200);
    await page.reload();
    if (repair) {
      const receipts = await (await refreshed).json();
      assert.equal(receipts.preparations.length, 1);
      assert.equal(receipts.preparations[0].auto_continuation.status, 'succeeded');
    }
    await answer(initial).waitFor({ timeout: 30000 });
    await answer(continued).waitFor({ timeout: 30000 });
    assert.equal(await answer(initial).count(), 1);
    assert.equal(await answer(continued).count(), 1);
    if (repair || sawHint) assert.equal(await hint.count(), 0);
    assert.equal(turns.length,follow?2:0);
    assert.deepEqual(foreign, []);
    if (process.argv[5]) {
      assert.match(process.argv[5],/^conversation_[0-9a-f]{32}$/);
      await page.goto(origin+'/agent?session='+process.argv[5]);
      if (process.env.A3_MULTI === '--failed') {
        await page.locator('.conversation-message .message-body').filter({hasText:'独立研究标的 ZY-293。'}).waitFor({timeout:30000});
        assert.equal(await page.locator('.conversation-message.agent .message-body').count(),0);
      } else {
        await answer('独立基准 812.04，版本 S22。').waitFor({timeout:30000});
      }
      assert.equal(await answer(initial).count(),0);
      assert.equal(await answer(continued).count(),0);
      assert.deepEqual(turns, []);
      assert.deepEqual(foreign, []);
      console.log(process.env.A3_MULTI === '--failed' ? 'PASS failed sibling retained question without replay or answer' : 'PASS sibling retained S22 with neither R17 nor R18');
      if (process.env.A3_MULTI === '--failed') {
        await input.fill(question);
        const result = await send();
        assert.equal(result.status(),202);
        const fresh = answer('已记录 AB-907，版本 N01。');
        await fresh.waitFor({timeout:60000});
        await page.reload();
        await fresh.waitFor({timeout:30000});
        assert.equal(await fresh.count(),1);
        assert.equal(await page.locator('.conversation-message .message-body').filter({hasText:'独立研究标的 ZY-293。'}).count(),1);
        assert.equal(turns.length,1);
        assert.deepEqual(foreign,[]);
        console.log('PASS explicit new question in failed conversation answered once after reload');
      }
    }
    if (follow) {
      await answer(reply).waitFor();
      await verifyOrder();
      console.log('PASS manual follow-up, late receipt, draft, order and reload');
    } else if (process.env.A3_MULTI !== '--failed') console.log('BROWSER PASS: automatic answer, no new turn, reload retained both; data hint ' +
      (sawHint ? 'disappeared' : 'not observed'));
  }
} finally {
  await browser.close();
}
