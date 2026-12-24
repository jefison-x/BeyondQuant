// 2026-12-24 qualification snapshot, never imported by the product.
// Compare each API's minimum with its own official page, not an unrelated
// number elsewhere in the answer. Review prose and other claims separately.
const minimums = [
  ['fund_daily', 127, 5000],
  ['etf_basic', 385, 5000],
  ['etf_share_size', 408, 8000],
];

export function coverageGaps(text, links, sources) {
  const lines = text.normalize('NFKC')
    .replace(/(?<=\d),(?=\d{3}(?!\d))/g, '')
    .split('\n')
    // Keep table rows intact. In prose a package price, a different API
    // or a quoted third-party claim can own the next clause's number.
    .flatMap(line => line.includes('\t') ? [line] : line.split(/[。；;,！？]/u));
  const gaps = [];
  for (const [api, id, minimum] of minimums) {
    const url = 'https://tushare.pro/document/2?doc_id=' + id;
    if (!links.includes(url)) gaps.push(api + ':citation');
    if (!sources.includes(url)) gaps.push(api + ':source');
    const claims = [];
    for (const line of lines) {
      // A comparison in the final column can mention a different API.
      // Associate table claims with the first API and its threshold column.
      const cells = line.split('\t');
      const at = cells.findIndex(cell => /\b(?:fund|etf)_\w+/i.test(cell));
      if (at < 0) continue;
      const primary = cells[at].match(/\b(?:fund|etf)_\w+/i)[0].toLowerCase();
      if (primary !== api) continue;
      const threshold = cells.length > 1 && cells[at + 1] && /积分/.test(cells[at + 1])
        ? cells[at + 1] : cells[at];
      for (const match of threshold.matchAll(/(\d+)\s*积分/g)) {
        const suffix = threshold.slice(match.index + match[0].length);
        if (/^\s*(?:时|以上|可|会有|的)?\s*(?:频次|频率|更高频|提高频)/.test(suffix)) continue;
        claims.push(Number(match[1]));
      }
    }
    if (!claims.length || claims.some(value => value !== minimum)) gaps.push(api + ':minimum');
  }
  return gaps;
}
