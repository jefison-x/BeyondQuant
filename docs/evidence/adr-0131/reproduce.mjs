// Run from /opt/dsh-runtime in a disconnected official ACP image via node --input-type=module.
import assert from 'node:assert/strict'
import { translate } from './packages/llm/llm-deepseek/lib/types/translate.js'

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
  message: 'DeepSeek Messages stream: tool input is invalid JSON',
})
console.log('Baseline reproduced. No tool dispatched.')
