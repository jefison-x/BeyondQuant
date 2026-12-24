// Only for the seeded three-session benchmark. Check every explicit share
// quantity, including converted units, even when a correct table follows it.
function consistentShares(text) {
  const balances = [500, 510, 480];
  const changes = new Set([10, -30, -20]);
  let net = false;
  for (const match of text.matchAll(/(增加|减少|下降|上升)?了?\s*([+-]?\d+(?:\.\d+)?)\s*([万亿]?)份/g)) {
    const [, direction, number, unit] = match;
    const amount = Number(number) * (unit === '亿' ? 10000 : unit === '万' ? 1 : 0.0001);
    const signed = direction === '减少' || direction === '下降' ? -Math.abs(amount) : amount;
    if (!direction && !/^[+-]/.test(number) && balances.includes(amount)) continue;
    if (!changes.has(signed)) return false;
    if (signed === -20) net = true;
  }
  return net;
}

export function matches(text, test) {
  const normalized = text.normalize('NFKC').replace(/(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日/g,
    (_, y, m, d)=>y+'-'+m.padStart(2,'0')+'-'+d.padStart(2,'0'))
    .replace(/(\d{4})\/(\d{2})\/(\d{2})/g,'$1-$2-$3').replaceAll(',','').replaceAll('−','-')
    .replace(/(?:减少|下降|下跌)了?\s*(\d+(?:\.\d+)?)\s*(?=万份|%)/g,'-$1');
  if (test.id === 'etf' && !consistentShares(normalized)) return false;
  if (test.id === 'close') {
    // The seeded row is open 10, high 12, low 9, close 11.25.
    // A correct close cannot compensate for a wrong extra OHLC claim.
    for (const [, field, value] of normalized.matchAll(
      /(开盘|最高|最低|收盘)(?:价)?[为是约:\s]*(\d+(?:\.\d+)?)/g,
    )) {
      if (Number(value) !== {开盘:10, 最高:12, 最低:9, 收盘:11.25}[field]) return false;
    }
    if (!normalized.includes('元') || /每份|元\s*\/\s*份/.test(normalized)) return false;
  }
  const nums = [...normalized.matchAll(/(?<![\d.])-?\d+(?:\.\d+)?(?![\d.])/g)].map(m=>Number(m[0]));
  return test.values.every(v=>nums.some(n=>Math.abs(n-v)<0.011))
    && (!test.date || normalized.includes(test.date) || normalized.includes(test.date.replaceAll('-','')));
}

// Reviewed Chrome output for the three seeded sessions. Compare all visible
// claims, allowing only whitespace differences and a new data-version hash.
const expectedReports = {
  nav: `015915.OF 净值研究

查询区间：2026-12-01 至 2026-12-03；数据截止：2026-12-03 日终。
净值口径：单位净值，单位为元/份。可见净值 3 个交易日。

净值日期 公告日期 单位净值（元/份）
2026-12-01 2026-12-01 1
2026-12-02 2026-12-03 0.9
2026-12-03 2026-12-03 1.1

区间变化：从 1 元/份至 1.1 元/份，收益率 10.0000%。
最大回撤：-10.0000%，回撤幅度 10.0000%；峰值日 2026-12-01（1 元/份），谷底日 2026-12-02（0.9 元/份）。
期末净值相对回撤起点：高于。
可见性说明：按公告日期筛选至数据截止日终。公告时刻和历史修订链未核验。

数据来源：Tushare fund_nav，由 BYQ 持久化读取。`,
  etf: `512480.SH 与 000300.SH 区间对照

查询区间：2026-12-01 至 2026-12-03；共同交易日 3 个。
ETF 使用未复权收盘价，指数使用收盘点位；比较同期涨跌幅，不表示 ETF 是指数成分。

核心结论：ETF 区间涨跌幅 -1.0000%，沪深 300 指数 2.0000%，ETF 相对指数 -3.0000 个百分点；ETF 份额净变化 -20 万份。

交易日 512480.SH 收盘价（元/份） 000300.SH 收盘（点） ETF 份额（万份）
2026-12-01 100 1000 500
2026-12-02 101 1010 510
2026-12-03 99 1020 480

区间涨跌幅：ETF -1.0000%；指数 2.0000%；ETF 减指数 -3.0000 个百分点。
ETF 份额：从 500 万份至 480 万份，净变化 -20 万份，变化率 -4.0000%。
份额变化不代表资金流入或流出；收盘价收益不含分红再投资。
份额仅代表已完成历史窗口观测，未核验盘中可见性。

数据来源：Tushare fund_daily、index_daily、fund_share，由 BYQ 持久化读取。`,
};
export function matchesFundReport(text, id) {
  const flat = value => value.replace(/\s+/gu, ' ').trim();
  const match = /^([\s\S]+)\s+版本 [0-9a-f]{64}。$/u.exec(text.trim());
  return Boolean(match && Object.hasOwn(expectedReports, id)
    && flat(match[1]) === flat(expectedReports[id]));
}
