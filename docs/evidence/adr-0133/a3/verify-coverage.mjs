// Run against isolated Chrome and meter logs. No credentials or raw model
// responses are needed, only the visible answer, URLs, and audit counts.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {coverageGaps} from './coverage.mjs';

const cases = process.argv.slice(2);
assert.ok(cases.length, 'Pass one or more public-case paths without .log or .cost');
for (const base of cases) {
  const browser = readFileSync(base + '.log', 'utf8').split('\n');
  const meter = readFileSync(base + '.cost', 'utf8').split('\n');
  function one(prefix) {
    const lines = browser.filter(line => line.startsWith(prefix));
    assert.equal(lines.length, 1, prefix);
    return JSON.parse(lines[0].slice(prefix.length));
  }
  const answer = one('RESULT ');
  assert.equal(answer.id, 'public');
  assert.equal(answer.n, 1);
  assert.ok(browser.includes('INGRESS []'), 'public question invoked a domain operation');
  const sources = meter.filter(line => line.startsWith('SOURCES '))
    .flatMap(line => line.match(/https:\/\/tushare\.pro\/document\/[12]\?doc_id=\d+/g) ?? []);
  const gaps = coverageGaps(answer.text, one('OFFICIAL '), sources);
  console.log('COVERAGE', {elapsed:answer.elapsed, refreshed:answer.total, gaps});
  if (gaps.length) process.exitCode = 1;
}
