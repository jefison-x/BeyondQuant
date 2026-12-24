import {chromium, request} from 'playwright';
import assert from 'node:assert/strict';

const origin='http://127.0.0.1:5173';
const login={username:'live-research',password:'test-password-123'};
if (process.argv[2] === 'init') {
  const api=await request.newContext({baseURL:origin});
  try {
    assert.equal((await api.post('/api/auth/login',{data:login})).status(),200);
    const sessions=[];
    for (const id of ['factor','strategy','backtest','ml']) {
      const reply=await api.post('/v1/agent/sessions',{data:{}});
      assert.equal(reply.status(),201);
      sessions.push({id,conversation:(await reply.json()).session_id});
    }
    console.log(JSON.stringify(sessions));
  } finally { await api.dispose(); }
} else {
  const cases=JSON.parse(process.env.COMPLEX_CASES);
  const browser=await chromium.launch({executablePath:'/opt/google/chrome/chrome',
    args:['--no-sandbox','--disable-background-networking']});
  try {
    const page=await browser.newPage();
    assert.equal((await page.request.post(origin+'/api/auth/login',{data:login})).status(),200);
    for (const c of cases) {
      if (process.env.TRAINING_CRASH && c.id!=="ml") continue;
      const start=Date.now();
      let submitted=false, persisted=false, failure=null, approvalStatus=null, approvalId=null, answerPresent=false, answerConfirmed=false;
      console.log('COMPLEX_START '+c.id);
      try {
        await page.goto(origin+'/agent?session='+c.conversation);
        const prompt=[
          '请在本隔离研究任务中执行真实 BYQ 业务操作。不要仅描述方案或声称完成。',
          '使用当前会话的研究任务 '+c.task+'，trace '+c.trace+'。',
          '目标工具 '+c.action+'。先注册合适的 AgentRun，按正式工具要求请求授权并审计。',
          '如需人工批准，先按正式流程准备并申请精确审批，等待审批结果后再执行。',
          '以下是目标工具的业务参数，按工具 schema 使用。需要 agent_run_id 时使用本轮实际注册的 ID。',
          JSON.stringify(c.args),
          c.id==='backtest'?'用 quant_orchestrator，授权资源为当前 research_task。等待信号 ready_to_execute 后调用 byq_backtest_task_execute 并读取最终结果。':'',
          c.id==='ml'?'用 ml_researcher，先调用 byq_ml_training_create(prepare_only=true) 冻结提交。以 receipt_watch.watch_id 为 ml_training_submission 的 resource_id，授权并通过 byq_agent_approval_request 申请 byq_ml_training_create，resource_type=ml_training_submission，参数 run_id 为当前运行，然后结束本轮。人工审批通过后由系统接续，沿用原始参数及幂等键。':'',
          '因子和训练须读取后台任务状态，确认结果持久化后报告完成。',
          '仅在结果已成功落库后，回答须单独一行写研究结果已确认（不要加格式），再空一行简述成果。排队、等待审批、执行失败时不得写此标记。'
        ].join('\n');
        await page.locator('.composer-input textarea').fill(prompt);
        const response=page.waitForResponse(r=>r.request().method()==='POST' && r.url().endsWith('/turns'),
          {timeout:30000});
        await page.locator('.agent-composer').getByText('发送',{exact:true}).click();
        const reply=await response;
        submitted=reply.status()===202;
        if (!submitted) {
          failure='http-'+reply.status();
          const result=await reply.json().catch(()=>null);
          const code=result?.error?.code ?? result?.code;
          if (typeof code==='string' && /^[a-z_]{1,64}$/.test(code)) failure+='-'+code;
          throw new Error('submission');
        }
        const answer=page.locator('.conversation-message.agent .message-body').last();
        await answer.waitFor({timeout:240000});
        // The editor remains usable during streaming. Only the send button
        // replaces stop after the active turn ends. Never resubmit a 409.
        const settled=page.locator('.agent-composer .composer-action:not(.composer-stop):not(.is-loading)');
        await settled.waitFor({state:'visible',timeout:240000});
        await page.reload();
        await answer.waitFor({timeout:60000});
        if (c.id==='ml') {
          const list=await page.request.get(origin+'/api/product/approvals?status=pending&limit=50');
          assert.equal(list.status(),200);
          const items=(await list.json()).approvals.filter(a=>a.conversation_id===c.conversation);
          approvalStatus='no-exact-request';
          if (items.length===1) {
            const a=items[0], p=a.resource_preview;
            assert.equal(a.action,'byq_ml_training_create');
            assert.equal(a.resource_type,'ml_training_submission');
            assert.equal(a.status,'pending');
            assert.match(a.approval_id,/^agent_approval_[0-9a-f]{32}$/);
            assert.equal(p.schema_version,'ml-training-submission-preview.v1');
            assert.equal(p.watch_id,a.resource_id);
            assert.equal(p.state,'prepared');
            assert.equal(p.experiment_id,null);
            for(const key of ['task_id','ml_strategy_artifact_id','stock_pool_snapshot_id','idempotency_key'])
              assert.equal(p[key],c.args[key]);
            const messages=page.locator('.conversation-message.agent .message-body');
            const before=await messages.count();
            approvalId=a.approval_id;
            if (process.env.TRAINING_CRASH) {
              // Exactly one decision. The crash loses its HTTP response.
              await page.request.post(origin+'/api/product/approvals/'+a.approval_id+'/decision',
                {data:{decision:'approved',rationale:'Exact isolated training request'}}).catch(()=>null);
              for (let i=0;i<(process.env.DIRECT_TRAINING?30:60);i++) {
                await page.waitForTimeout(2000);
                const response=await page.request.get(origin+'/api/product/approvals?limit=50').catch(()=>null);
                if (!response?.ok()) continue;
                const item=(await response.json()).approvals.find(item=>item.approval_id===a.approval_id);
                if (item?.status==='approved' && item.continuation_status==='submitted') {
                  approvalStatus='submitted';
                  break;
                }
              }
              assert.equal(approvalStatus,'submitted');
            } else {
              const decision=await page.request.post(origin+'/api/product/approvals/'+a.approval_id+'/decision',
                {data:{decision:'approved',rationale:'Exact isolated training request'}});
              approvalStatus='http-'+decision.status();
              assert.equal(decision.status(),200);
              const approved=(await decision.json()).approval;
              assert.equal(approved.status,'approved');
              approvalStatus=approved.continuation_status;
              // Never send a second user turn. Reload the original conversation to observe Gateway recovery.
            }
            if (process.env.ML_DIRECT_RESULT) {
              let complete=false;
              for (let i=0;i<90;i++) {
                const approvalResponse=await page.request.get(origin+'/api/product/approvals?limit=50').catch(()=>null);
                if (approvalResponse?.ok()) {
                  const approval=(await approvalResponse.json()).approvals.find(item=>item.approval_id===a.approval_id);
                  if (approval?.status==='approved' && approval.continuation_status==='submitted') approvalStatus='submitted';
                }
                const response=await page.request.get(origin+'/api/product/ml/workspace').catch(()=>null);
                if (response?.ok()) {
                  const runs=(await response.json()).training_runs;
                  const matches=runs.filter(run=>run.task_id===c.task);
                  assert.ok(matches.length<=1);
                  if (matches[0]?.status==='completed' && approvalStatus==='submitted') { complete=true; break; }
                }
                await page.waitForTimeout(2000);
              }
              assert.ok(complete,'training did not complete without model');
              await page.reload();
              await answer.waitFor({timeout:60000});
            } else {
            for(let i=0;i<40;i++){
              await page.waitForTimeout(2000);
              await page.reload();
              await answer.waitFor({timeout:15000});
              if(await messages.count()>before) break;
            }
            assert.ok(await messages.count()>before);
            await settled.waitFor({state:'visible',timeout:240000});
            await page.reload();
            await messages.nth(before).waitFor({timeout:60000});
            }
          }
        }
        await settled.waitFor({state:'visible',timeout:240000});
        const finalText=(await answer.innerText()).trim();
        answerPresent=Boolean(finalText);
        answerConfirmed=finalText.split(/\r?\n/).some(line=>/^[「“]?研究结果已确认[」”]?[。.!！]?$/.test(line.trim()));
        persisted=answerPresent;
      } catch (error) {
        failure ??= error.name==='TimeoutError'?'timeout':'browser-or-run-failure';
      }
      console.log('COMPLEX_RESULT '+JSON.stringify({id:c.id,conversation:c.conversation,
        submitted,persisted,failure,approvalStatus,approvalId,answerPresent,answerConfirmed,elapsed_ms:Date.now()-start}));
    }
  } finally { await browser.close(); }
}
