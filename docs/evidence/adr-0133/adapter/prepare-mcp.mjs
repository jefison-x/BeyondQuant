// Candidate copy only. Forward the durable ingress receipt through the existing
// private proof transport so withdrawal can be checked at business read time.
import {cpSync,readFileSync,writeFileSync} from 'node:fs';
import assert from 'node:assert/strict';
cpSync('/source','/app/src',{recursive:true});
const path='/app/src/server.ts';
let text=readFileSync(path,'utf8');
function replace(old, next) {
  assert.equal(text.split(old).length,2,'review MCP contract change');
  text=text.replace(old,next);
}
replace('auth.kind === "acp-agent" && (name === "byq_backtest_task_create"',
        'auth.kind === "acp-agent" && (["byq_research_get","byq_factor_job_get","byq_optimization_get","byq_market_daily","byq_ml_training_get"].includes(name) || name === "byq_backtest_task_create"');
replace("async function byqResearchGet(", `function assignedRead(context: CompleteAgentContext) {
  const auth = context[privateAuth];
  if (auth?.kind !== "acp-agent" || auth.claims.origin !== "subagent")
    return {url: BACKEND_URL, fetcher: trustedBackendFetcher(context)};
  return {url: BACKEND_URL + "/internal/qualification/assigned", fetcher: acpBackendProofFetcher(context)};
}

async function byqResearchGet(`);
for(const key of ['ResearchGet','FactorJobGet','OptimizationGet','MarketDaily','MlTrainingGet']) {
  if(key !== 'ResearchGet')
    replace('(args) => byq'+key+'(args, trustedContext)', '(args, extra) => byq'+key+'(args, admittedReadContext(extra))');
  const start = text.indexOf('async function byq'+key+'(');
  const end = text.indexOf('\n}',start);
  assert.ok(start>=0 && end>start);
  const original = text.slice(start,end);
  assert.equal(original.split('trustedBackendFetcher(context)').length,2);
  replace(original,original.replace('trustedBackendFetcher(context)','fetcher').replace('BACKEND_URL,','url,')
    .replace('return context ? fetchByq',`if (!context) return agentContextUnavailable();
  const {url,fetcher} = assignedRead(context);
  return fetcher ? fetchByq`));
}
writeFileSync(path,text);
