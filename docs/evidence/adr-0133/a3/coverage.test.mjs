import assert from 'node:assert/strict';
import test from 'node:test';
import {coverageGaps} from './coverage.mjs';

const sources = [127, 385, 408].map(id=>'https://tushare.pro/document/2?doc_id='+id);
const text = 'fund_daily 至少5,000积分，单次5000行，8000积分频次更高\netf_basic 5000 积分\netf_share_size 8000积分，最多5000条';

test('check thresholds by API, with separate row limits and higher frequency tiers', () => {
  assert.deepEqual(coverageGaps(text, sources, sources), []);
  for (const wrong of [text.replace('5,000积分','2000积分'),text+'\nfund_daily 2000积分']) {
    assert.deepEqual(coverageGaps(wrong, sources, sources), ['fund_daily:minimum']);
  }
  assert.deepEqual(coverageGaps(text.replace('8000积分，最多','5000积分，最多'),sources,sources),
    ['etf_share_size:minimum']);
});

test('links alone do not prove an official source was returned by search', () => {
  assert.deepEqual(coverageGaps(text,sources,sources.slice(1)),['fund_daily:source']);
  assert.deepEqual(coverageGaps(text,sources.slice(1),sources),['fund_daily:citation']);
});

test('a different API in a comparison column does not own the row threshold', () => {
  const unrelated = '基金列表\tfund_basic\t2000 积分\t不同于 etf_basic';
  assert.deepEqual(coverageGaps(text+'\n'+unrelated, sources, sources), []);
  assert.deepEqual(coverageGaps(text+'\netf_basic\t8000 积分\t高频档',sources,sources),
    ['etf_basic:minimum']);
});

test('bind prose to named APIs within clauses, including a later contradiction', () => {
  const prose = '5000 积分档不够，etf_share_size 要求8,000积分；etf_basic 最低5,000积分。转载称8,000积分';
  assert.deepEqual(coverageGaps(text+'\n'+prose, sources, sources), []);
  assert.deepEqual(coverageGaps(text+'\n'+prose+'，etf_basic 最低8000积分', sources, sources),
    ['etf_basic:minimum']);
});
