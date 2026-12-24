import {chromium} from 'playwright';
import assert from 'node:assert/strict';
const [phase, link] = process.argv.slice(2);
const origin='http://127.0.0.1:5173';
const browser=await chromium.launch({executablePath:'/opt/google/chrome/chrome',args:['--no-sandbox','--disable-background-networking']});
try {
  const page=await browser.newPage();
  const foreign=[];
  page.on('request',r=>{const u=new URL(r.url()); if (/^https?:$/.test(u.protocol) && u.origin!==origin) foreign.push(u.origin);});
  const login=await page.request.post(origin+'/api/auth/login',{data:{username:'qualification-browser',password:'test-password-123'}});
  assert.equal(login.status(),200,await login.text());
  const answer=text=>page.locator('.conversation-message.agent .message-body').filter({hasText:text});
  if (phase==='first') {
    await page.goto(origin+'/agent');
    await page.getByPlaceholder('向小巴描述你的投研问题…').fill('研究对象为合成组合 QX-431，基准日为 20261008。');
    await page.getByRole('button',{name:'发送',exact:true}).click();
    await answer('记录基准值 387.25，版本 R17。').waitFor({timeout:60000});
    await page.waitForURL(/session=/,{timeout:30000});
    console.log('SESSION_LINK='+new URL(page.url()).pathname+new URL(page.url()).search);
  } else {
    assert.match(link,/^\/agent\?session=conversation_[0-9a-f]{32}$/);
    await page.goto(origin+link);
    await answer('记录基准值 387.25，版本 R17。').waitFor({timeout:30000});
    await page.getByPlaceholder('向小巴描述你的投研问题…').fill('继续');
    const response=page.waitForResponse(r=>r.url().includes('/turns')&&r.request().method()==='POST',{timeout:60000});
    await page.getByRole('button',{name:'发送',exact:true}).click();
    const result=await response; assert.equal(result.status(),202,await result.text());
    await answer('第二期合成值 399.71，版本 R18。').waitFor({timeout:60000});
    await page.reload();
    await answer('第二期合成值 399.71，版本 R18。').waitFor({timeout:30000});
    assert.equal(await answer('记录基准值 387.25，版本 R17。').count(),1);
    assert.equal(await answer('第二期合成值 399.71，版本 R18。').count(),1);
    console.log('BROWSER PASS: reopened history, continued, and reloaded one R17 and one R18 answer');
  }
  assert.deepEqual(foreign,[]);
} finally { await browser.close(); }
