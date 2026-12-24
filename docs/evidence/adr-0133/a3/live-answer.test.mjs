import assert from 'node:assert/strict';
import test from 'node:test';
import {matches} from './live-answer.mjs';

const etf = {id:'etf', values:[-1,2,-20]};
const answer = 'ETF −1%，基准 +2%，份额从 500 万份到 480 万份，减少 20 万份。';
test('accepts the actual seeded daily and interval changes', () => {
  assert.ok(matches(answer + '先增加10万份，再减少30万份。', etf));
  assert.ok(matches('−1% +2% −20 万份', etf));
});
test('a correct table cannot mask a conflicting summary or unit conversion', () => {
  for (const claim of ['减少2,000 万份', '即2亿份', '增加20万份']) {
    assert.equal(matches(claim + '。' + answer, etf), false);
  }
  assert.equal(matches('−1% +2% −20%', etf), false);
});

test('rejects a closing price repeated as the low or quoted per fund unit', () => {
  const close = {id:'close', values:[11.25]};
  const answer = '收盘价为 11.25 元。';
  assert.ok(matches(answer + '开盘价 10、最高价 12、最低价 9。', close));
  assert.equal(matches(answer + '最低价 11.25。', close), false);
  assert.equal(matches(answer + '即每份 11.25 元。', close), false);
});
