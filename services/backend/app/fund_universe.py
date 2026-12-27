"""ADR-0146. Screen every matching share class from a single published directory.

Read one market cross-section per open session. The current day's observations
and running statistics are the only price series retained in worker memory.
"""
from collections import Counter
from dataclasses import dataclass
from math import sqrt
import re

from . import data_provider as dp
from .fund_catalog import CATEGORY_LABELS
from .fund_screen import (_CODE, _THEMES, _checkpoint, _label, _tenure, portfolio_summary, screen_lifecycle, screen_selector)
from .market_readiness import _hash
from .research_progress import checkpoint
from .series_history import segments
from .stock_analysis import rounded

_BATCH = 40
_PAGE = 4000


def _universe(query, local):
    market, _, theme, category = screen_selector(query["symbol"])
    keywords = _THEMES.get(theme, (theme,)) if theme else ()
    items, version = local(market)
    if not version:
        raise ValueError("a published fund catalog is required")
    if "coverage" in version:
        counts = [s["row_count"] for s in version["coverage"]["shards"]
                  if s["market"] == market and s["status"] == "L"]
        if counts != [len(items)]:
            raise ValueError("full fund catalog shard count changed")
    seen, candidates = set(), {}
    for item in items:
        code = item.get("ts_code")
        if (not isinstance(code, str) or not _CODE.fullmatch(code) or code in seen
                or item["market"] != market or item["status"] != "L" or code.endswith(".OF") != (market == "O")):
            raise ValueError("fund directory identity mismatch")
        seen.add(code)
        if category and CATEGORY_LABELS[category] not in item["categories"]:
            continue
        if keywords and not any(word in (item.get("name") or "") for word in keywords):
            continue
        gaps = []
        name = _label(item.get("name"))
        if not name:
            gaps.append("名称缺失或无法核验")
        dates, issue = screen_lifecycle(item, query["start_date"], query["end_date"])
        if issue:
            gaps.append(issue)
        candidates[code] = dict(fund_code=code, name=name, **dates, gaps=gaps, lifecycle_issue=issue)
    metadata = dict(lifecycle_policy="v1", lifecycle_exclusions=dict(Counter(
                    r["lifecycle_issue"] for r in candidates.values() if r["lifecycle_issue"])),
                    catalog_source="local", catalog_version=version["version_id"], catalog_rows=len(items),
                    catalog_pages=0, market=market, category=category, keywords=list(keywords),
                    matching_classes=len(candidates), distinct_products=len(candidates),
                    roster_sha256=_hash(candidates))
    return candidates, metadata


def _fetch_section(provider, stop, day, market, basis):
    is_nav = basis == "nav"
    endpoint = "fund_nav" if is_nav else "fund_daily"
    date_field, measure = ("nav_date", "adj_nav") if is_nav else ("trade_date", "close")
    fields = ("ts_code", date_field, measure, "ann_date") if is_nav else ("ts_code", date_field, measure)
    params = {date_field: day, "limit": _PAGE, "offset": 0}
    if is_nav:
        params["market"] = market

    @dp._observe_access(endpoint)
    def fetch(client):
        results, proofs, seen = [], [], set()
        while True:
            _checkpoint(stop)
            keys, rows, proof = client._fetch_bounded_dataset(endpoint, params.copy(), fields, _PAGE)
            proofs.append(proof)
            if rows and (set(keys) != set(fields) or len(keys) != len(fields)):
                raise dp.ProviderProtocolError("invalid fund cross-section schema")
            for raw in rows:
                row = dp._sw_row(keys, raw, fields)
                code = row["ts_code"]
                if (not isinstance(code, str) or not re.fullmatch(r"[0-9]{6,7}\.(?:SH|SZ|OF)", code)
                        or row[date_field] != day or not is_nav and code.endswith(".OF")):
                    raise dp.ProviderProtocolError("fund cross-section identity mismatch")
                ann = dp._optional_provider_date(row["ann_date"], "ann_date") if is_nav else day
                key = (code, ann)
                if key in seen:
                    raise dp.ProviderProtocolError("duplicate fund cross-section observation")
                seen.add(key)
                value = dp._finite_values(row, (measure,))[measure]
                if value is not None and value > 0 and ann and ann >= day:
                    results.append([code, value, ann] if is_nav else [code, value])
            if len(rows) < _PAGE:
                return results, proofs
            params["offset"] += len(rows)

    return fetch(provider())[0]


@dataclass(slots=True)
class _Series:
    count: int = 0
    first_date: str = ""
    last_date: str = ""
    first: float = 0
    last: float = 0
    peak: float = 0
    drawdown: float = 0
    mean: float = 0
    m2: float = 0

    def add(self, day, value):
        if not self.count:
            self.first_date, self.first = day, value
        else:
            change = value / self.last - 1
            delta = change - self.mean
            self.mean += delta / self.count
            self.m2 += delta * (change - self.mean)
        self.count += 1
        self.last, self.last_date = value, day
        self.peak = max(self.peak, value)
        self.drawdown = min(self.drawdown, value / self.peak - 1)

    def summary(self, basis, expected):
        if self.count < 2:
            return None
        sigma = sqrt(max(self.m2, 0) / (self.count - 2)) if self.count > 2 else None
        sharpe = (rounded(self.mean * sqrt(252) / sigma)
                  if self.count == expected and sigma and sigma > 1e-14 else None)
        field = "close" if basis == "price" else "adj_nav"
        return dict(count=self.count, first_date=self.first_date, last_date=self.last_date,
                    return_pct=rounded(100 * (self.last / self.first - 1)),
                    max_drawdown_pct=rounded(self.drawdown * 100),
                    observed_volatility_pct=rounded(sigma * 100) if sigma is not None else None,
                    sharpe_ratio=sharpe, **{"first_" + field: self.first, "last_" + field: self.last})


def _deep_details(group, query, provider, stop, chunk, cache, denied):
    end = query["end_date"]
    names = [r["fund_code"] for r in group]
    identity = dict(endpoint="fund_screen_managers", symbol=_hash(names), start_date=end, end_date=end)

    def managers():
        target = [dict(fund_code=code) for code in names]
        return [_tenure(target, end, provider, stop), target]

    summary, records = cache(identity, managers)
    periods = list(segments("fund_portfolio", query["start_date"], end))
    for row, source in zip(group, records, strict=True):
        if source["fund_code"] != row["fund_code"]:
            raise ValueError("fund manager checkpoint identity mismatch")
        row["managers"] = source["managers"]
        row["gaps"].extend(source["gaps"])
        row["holdings"] = None
        if "fund_portfolio" not in denied:
            try:
                for lo, hi in reversed(periods):
                    _checkpoint(stop)
                    if row["found_date"] and hi < row["found_date"]:
                        break
                    positions = chunk(dict(endpoint="fund_portfolio", symbol=row["fund_code"],
                                           start_date=lo, end_date=hi))
                    available = [r for r in positions if r["ann_date"] <= end]
                    if available:
                        row["holdings"] = portfolio_summary(available)
                        break
            except dp.ProviderAuthorizationError:
                denied.add("fund_portfolio")
            except dp.ProviderProtocolError:
                row["gaps"].append("持仓未通过核验")
        if not row["holdings"] or row["holdings"]["top10_stock_pct"] is None:
            row["gaps"].append("可核验持仓不足")
    return summary


def build_universe(query, provider, stop, sessions, chunk, local, cache):
    candidates, meta = _universe(query, local)
    market, total = meta["market"], len(candidates)
    deep = query["symbol"].endswith("#深度")
    primary = "price" if market == "E" else "nav"
    measures = [primary, "nav"] if deep and market == "E" else [primary]
    days = sorted(sessions)
    denied = set()
    proofs = []
    excluded_market_rows = 0
    if total and days:
        checkpoint(0, len(days), "sessions")
    # Welford's online variance avoids retaining an entire calendar of all-fund observations.
    stats = {basis: {} for basis in measures}
    for position, day in enumerate(days if total else (), 1):
        _checkpoint(stop)
        for basis in measures:
            if basis in denied:
                continue
            identity = dict(endpoint="fund_screen_day_" + basis, symbol=market, start_date=day, end_date=day)
            try:
                section = cache(identity, lambda: _fetch_section(provider, stop, day, market, basis))
            except dp.ProviderAuthorizationError:
                if basis == primary:
                    raise
                denied.add(basis)
                continue
            proofs.append(_hash([identity, section]))
            observed = {}
            for record in section:
                code, value = record[:2]
                # fund_nav(market=O) can include transferred exchange funds.
                # Keep the observation in the sealed raw section for provenance,
                # but never join or relabel it as an OTC share class.
                if code.endswith(".OF") != (market == "O"):
                    excluded_market_rows += 1
                    continue
                row = candidates.get(code)
                if not row or row["gaps"] or not row["found_date"] or row["found_date"] > day:
                    continue
                ann = record[2] if basis == "nav" else day
                if ann <= query["end_date"] and (code not in observed or observed[code][0] < ann):
                    observed[code] = ann, value
            for code, (_, value) in observed.items():
                if code not in stats[basis]:
                    stats[basis][code] = _Series()
                stats[basis][code].add(day, value)
        checkpoint(position, len(days), "sessions")

    rows, manager_totals = list(candidates.values()), Counter()
    for offset in range(0, total, _BATCH):
        _checkpoint(stop)
        group = rows[offset:offset + _BATCH]
        for row in group:
            for basis in measures:
                if row["lifecycle_issue"]:
                    row[basis] = None
                    row["eligible"] = False
                    continue
                series = stats[basis].get(row["fund_code"], _Series())
                row[basis] = series.summary(basis, len(days))
                if not row[basis] or series.count != len(days):
                    row["gaps"].append(("收盘价" if basis == "price" else "复权净值") +
                                       f"有效观测{series.count}/{len(days)}，无法完整比较")
                if basis == primary:
                    row["eligible"] = not row["gaps"] and row[basis]["return_pct"] is not None
                    if not row["eligible"] and not row["gaps"]:
                        row["gaps"].append("收益值无法核验")
        if deep:
            valid = [r for r in group if not r["lifecycle_issue"] and r["name"]]
            if valid:
                manager_totals.update(_deep_details(valid, query, provider, stop, chunk, cache, denied))
        checkpoint(offset + len(group), total, "funds")

    rows.sort(key=lambda r: (-r[primary]["return_pct"] if r["eligible"] else float("inf"), r["fund_code"]))
    for index, row in enumerate(rows, 1):
        row["rank"] = index if row["eligible"] else None
    batch = dict(explicit=True, requested_start=1, requested_end=max(total, 1),
                 screened_start=1 if total else None, screened_end=total or None,
                 next_selector=None, shortfall_reason=None)
    return rows, dict(**meta, **manager_totals, status="observed_only", missing_count=None,
                      basis=primary, full_scan=True, deep_scan=deep, detail_count=total, batch=batch,
                      internal_batches=(total + _BATCH - 1) // _BATCH, segment_count=max(len(proofs), 1),
                      selection_order="global_return", ranking_version=_hash([query, meta, sessions, proofs]),
                      session_count=len(days), calendar_sha256=_hash(sessions),
                      first_session=days[0] if days else None, last_session=days[-1] if days else None,
                      excluded_market_observations=excluded_market_rows,
                      denied_endpoints=sorted(denied), candidates_with_gaps=sum(bool(r["gaps"]) for r in rows))


def analyze_universe(rows, integrity):
    basis = integrity["basis"]
    eligible = [row for row in rows if row["eligible"]]
    metrics = ("return_pct", "max_drawdown_pct", "observed_volatility_pct", "sharpe_ratio")
    ranking = [dict(fund_code=r["fund_code"], name=r["name"], rank=r["rank"],
                    **{metric: r[basis][metric] for metric in metrics}) for r in eligible[:20]]
    risk = {}
    for metric in metrics[1:]:
        direction = 1 if metric == "observed_volatility_pct" else -1
        ordered = sorted((r for r in eligible if r[basis][metric] is not None),
                         key=lambda r: (direction * r[basis][metric], r["fund_code"]))
        risk[metric] = [[r["fund_code"], r[basis][metric]] for r in ordered[:10]]
    notes = [
        f"本地当前存续目录逐代码筛选，共{len(rows)}只，后台完成{integrity['internal_batches']}批。"
        f"同区间可比{len(eligible)}只，未入排名{len(rows)-len(eligible)}只。全部批次统一计算，分页仅用于展示。",
        "仅覆盖已核验交易日历的开市日，排名要求每个交易日有有效观测且基本资料无冲突。"
        "仅按当前存续份额，不代表历史全市场，存在幸存者偏差。不同代码和币种不合并。",
        ("按场内未复权收盘价变化排名，不含分红，拆分可导致异常价格变化，非净值或投资总回报。"
         if basis == "price" else "按区间末已公告的复权净值变化排名。"),
        "区间首末值计算涨跌幅，回撤以负值表示。波动为相邻观测收益率样本标准差%，未年化。"
        "夏普比率假设无风险利率为零、每年252期，短样本仅供描述。缺失指标不参与对应排序。",
        ("深度核验经理任职记录与窗口内最近一次可见季末持仓，任职可能滞后，前十大占股票市值比例。"
         if integrity["deep_scan"] else "本轮未核验经理任职和持仓。需要时按代码单独核验，或明确请求深度筛选。"),
    ]
    if integrity.get("lifecycle_policy"):
        notes.append("排名要求基期已成立，场内还须已上市。无法核验、生命周期冲突或期末前已到期者保留在目录分母中，不计收益。")
    if integrity["excluded_market_observations"]:
        notes.append(f"供应商净值结果中另有{integrity['excluded_market_observations']}条记录的市场后缀不符，已排除。")
    details = {}
    if integrity["deep_scan"]:
        # Keep supplementary measures separate from the primary ranking.
        comparable_nav = [r for r in eligible if r.get("nav") and
                          r["nav"]["count"] == integrity["session_count"] and r["nav"]["return_pct"] is not None]
        comparable_nav.sort(key=lambda r: (-r["nav"]["return_pct"], r["fund_code"]))
        holdings = [r for r in eligible if (r.get("holdings") or {}).get("top10_stock_pct") is not None]
        holdings.sort(key=lambda r: (r["holdings"]["top10_stock_pct"], r["fund_code"]))
        details = dict(nav_comparable_count=len(comparable_nav),
                       nav_top=[[r["fund_code"], r["nav"]["return_pct"]] for r in comparable_nav[:10]],
                       concentration_count=len(holdings),
                       lowest_concentration=[[r["fund_code"], r["holdings"]["period"],
                                              r["holdings"]["top10_stock_pct"]] for r in holdings[:10]])
        notes.append("补充净值与集中度排名仅限主排名入围且对应指标有值的份额，持仓披露期可能不同。")
    return dict(count=len(rows), notes=notes, basis=basis, eligible_count=len(eligible), **details,
                excluded_count=len(rows) - len(eligible), global_ranking=ranking, risk_rankings=risk,
                positive_count=sum(r[basis]["return_pct"] > 0 for r in eligible),
                negative_count=sum(r[basis]["return_pct"] < 0 for r in eligible),
                exclusion_counts=dict(Counter(r["gaps"][0].split("有效观测")[0] for r in rows if not r["eligible"])),
                gap_counts=dict(Counter(g.split("有效观测")[0] for r in rows for g in r["gaps"])))
