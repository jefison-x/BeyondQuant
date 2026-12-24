import {chromium} from 'playwright';
import assert from 'node:assert/strict';

const cases = process.env.FUND_CASES ? [
  {id:'nav', question:'请查 015915.OF 在 2026-12-01 至 2026-12-03 的单位净值最大回撤。', values:[-10]},
  {id:'etf', question:'请比较 512480.SH 与沪深300在 2026-12-01 至 2026-12-03 的行情和 ETF 份额变化。', values:[-1,2,-20]},
] : [
  {id:'close', question:'请查询 600036.SH 在 2024-11-18 的日线收盘价，并注明日期和数据来源。', values:[11.25], date:'2024-11-18'},
  {id:'compare', question:'请查询 600036.SH 在 2024-11-18 和 2024-11-19 的收盘价，计算后一天相对前一天的涨幅。', values:[11.25,12.75,13.33]},
  {id:'compare-symbols', question:'请查询 600036.SH 和 000001.SZ 在 2024-11-18 的收盘价，报告两者差额。', values:[11.25,9.5,1.75]},
];

function matches(text, test) {
  const normalized = text.normalize('NFKC').replace(/(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日/g,
    (_, y, m, d)=>y+'-'+m.padStart(2,'0')+'-'+d.padStart(2,'0'))
    .replace(/(\d{4})\/(\d{2})\/(\d{2})/g,'$1-$2-$3').replaceAll(',','');
  const nums = [...normalized.matchAll(/(?<![\d.])-?\d+(?:\.\d+)?(?![\d.])/g)].map(m=>Number(m[0]));
  return test.values.every(v=>nums.some(n=>Math.abs(n-v)<0.011))
    && (!test.date || normalized.includes(test.date) || normalized.includes(test.date.replaceAll('-','')));
}

const browser = await chromium.launch({executablePath:'/opt/google/chrome/chrome',
  args:['--no-sandbox','--disable-background-networking']});
try {
  const page = await browser.newPage();
  const login = await page.request.post('http://127.0.0.1:5173/api/auth/login',
    {data:{username:'live-research',password:'test-password-123'}});
  assert.equal(login.status(),200);
  for (const test of cases) {
    const start = Date.now();
    let conversation = null, correct = false, submitted = false, failure = null;
    console.log('LIVE_START '+test.id);
    try {
      await page.goto('http://127.0.0.1:5173/agent?new='+test.id+'-'+start);
      await page.locator('.composer-input textarea').fill(test.question);
      const response = page.waitForResponse(r=>r.request().method()==='POST' && r.url().endsWith('/turns'));
      await page.locator('.agent-composer').getByText('发送',{exact:true}).click();
      const sent = await response;
      submitted = sent.status() === 202;
      if (!submitted) { const body = await sent.json().catch(()=>({}));
        failure = 'http-'+sent.status()+'-'+(typeof body.code === 'string' && /^[a-z_]+$/.test(body.code) ? body.code : 'unclassified'); throw new Error('submission'); }
      await page.waitForURL(/session=conversation_[a-f0-9]{32}$/, {timeout:60000});
      conversation = new URL(page.url()).searchParams.get('session');
      const answer = page.locator('.conversation-message.agent .message-body').last();
      await answer.waitFor({timeout:process.env.FUND_CASES ? 45000 : 180000});
      await page.locator('.composer-input textarea').waitFor({state:'visible'});
      await page.waitForFunction(()=>!document.querySelector('.composer-input textarea')?.disabled,
        null,{timeout:180000});
      // A fresh read after reload must contain the final persisted answer.
      await page.reload();
      await answer.waitFor({timeout:60000});
      correct = matches(await answer.innerText(), test);
      if (process.env.FUND_CASES) {
        assert.equal(await page.locator('.conversation-message.agent .message-body').count(), 1);
        assert.equal(new URL(page.url()).searchParams.get('session'), conversation);
        assert.ok(await page.locator('.composer-input textarea').isEnabled());
        correct &&= /版本 [a-f0-9]{64}/.test(await answer.innerText());
      }
      if (!correct) failure = 'answer-mismatch';
    } catch (error) {
      correct = false;
      failure ??= error.name === 'TimeoutError' ? 'timeout' : 'browser-or-run-failure';
    }
    console.log('LIVE_RESULT '+JSON.stringify({id:test.id, conversation, submitted, correct,
      failure, elapsed_ms:Date.now()-start}));
  }
} finally {
  await browser.close();
}
