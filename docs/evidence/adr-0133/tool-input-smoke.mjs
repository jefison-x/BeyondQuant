import assert from 'node:assert/strict'
import {registerHooks} from 'node:module'
const map={'brand':'util/brand/src/index.ts','error':'util/error/src/index.ts','llm':'llm/llm/src/index.ts'}
registerHooks({load(u,c,n){if(u.endsWith('llm/llm/src/index.ts')){const s=String(n(u,c).source);return {format:'module-typescript',shortCircuit:true,source:"import {HarnessError} from '@deepseek-ai/dsh-error'\n"+s.match(/export class LlmError[^]*?\n}/)[0]}}return n(u,c)},resolve(s,c,n){const path=map[s.replace('@deepseek-ai/dsh-','')];return path?{shortCircuit:true,url:new URL('file:///upstream/packages/'+path).href}:n(s,c)}})
const {translate}=await import('./packages/llm/llm-deepseek/src/translate.ts')

async function decode(parts) {
  const events = [
    {type: 'message_start', message: {usage: {input_tokens: 3}}},
    {type: 'content_block_start', index: 0, content_block: {
      type: 'tool_use', name: 'web_search', id: 'test', input: {},
    }},
    ...parts.map(partial_json => ({
      type: 'content_block_delta', index: 0, delta: {type: 'input_json_delta', partial_json},
    })),
    {type: 'content_block_stop', index: 0},
    {type: 'message_delta', delta: {stop_reason: 'tool_use'}, usage: {output_tokens: 7}},
    {type: 'message_stop'},
  ]
  const chunks = []
  for await (const chunk of translate(events, 'deepseek-flash')) chunks.push(chunk.type)
  return chunks.at(-1)
}
assert.equal(await decode(['{"q":', '"ETF"}']), 'finish')
await assert.rejects(decode(['{"q":', '"ETF",}']), {
  code: "INVALID_TOOL_ARGUMENTS",
})
for (const invalid of ['null', '[]', '42', '"ETF"']) {
  await assert.rejects(decode([invalid]), {code: 'INVALID_TOOL_ARGUMENTS'})
}
console.log('RC4 INVALID_TOOL_ARGUMENTS verified. No tool dispatched.')
