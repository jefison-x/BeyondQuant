"""Bounded local-first fund theme research, with no fixed fund codes or inferred all-market coverage."""
from __future__ import annotations

from collections import Counter
from datetime import date
from math import isfinite
import re
from statistics import stdev
from unicodedata import normalize

from . import data_provider as dp
from .fund_catalog import CATEGORY_LABELS as _CATEGORIES
from .market_readiness import _hash
from .series_analysis import _performance
from .series_history import segments

_BASIC = ("ts_code", "name", "management", "fund_type", "found_date", "invest_type", "status", "market",
          "list_date", "due_date", "delist_date")
_MANAGER = ("ts_code", "name", "ann_date", "begin_date", "end_date")
_PAGE = 2000
_MANAGER_BATCH = 16
_DEFAULT_BATCH = 8
_MAX_BATCH = 40
# Bound history fan-out per research preparation independently of the shared
# provider limits. Planning uses worst-case logical segments before any I/O.
_DETAIL_SEGMENT_BUDGET = 240
_BATCH = re.compile(r"([1-9][0-9]{0,6})-([1-9][0-9]{0,6})")
_CODE = re.compile(r"[0-9]{6}\.(?:OF|SH|SZ)")
_PASSIVE = re.compile(r"指数|联接|ETF|被动|跟踪|FOF|QDII|REIT|量化增强", re.I)
_THEMES = {
    "生物医药": ("生物医药", "生物制药", "医药", "医疗", "创新药", "制药"),
    "医药": ("医药", "医疗", "制药", "创新药"),
    "医疗健康": ("医疗", "医药", "大健康"),
}


def _checkpoint(stop):
    if stop():
        raise InterruptedError("fund screen stopped")


def _page(provider, endpoint, params, fields):
    @dp._observe_access(endpoint)
    def fetch(client):
        keys, raw, proof = client._fetch_bounded_dataset(endpoint, params, fields, _PAGE)
        if raw and (len(keys) != len(fields) or set(keys) != set(fields)
                    or any(len(r) != len(keys) for r in raw)):
            raise dp.ProviderProtocolError("fund directory schema mismatch")
        records = [dict(zip(keys, item, strict=True)) for item in raw]
        requested = params.get("ts_code", "").split(",")
        for row in records:
            code = row["ts_code"]
            if not isinstance(code, str) or not _CODE.fullmatch(code) or (
                    "ts_code" in params and code not in requested):
                raise dp.ProviderProtocolError("fund directory code mismatch")
            if endpoint == "fund_basic" and (row["market"], row["status"]) != (params["market"], "L"):
                raise dp.ProviderProtocolError("fund directory scope mismatch")
        return records, proof

    return fetch(provider())[0]


def _label(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 80:
        return None
    name = normalize("NFKC", value.strip())
    return name if re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9().· &+/%_-]{1,80}", name) else None


def full_screen(symbol):
    return isinstance(symbol, str) and (
        symbol in ("场内全部", "场外全部") or symbol.endswith(("#全部", "#深度"))
    )


def _screen_batch(symbol):
    if not isinstance(symbol, str):
        raise ValueError("invalid research series symbol")
    selector, marker, bounds = symbol.partition("#")
    if selector == "全部" or selector in ("场内全部", "场外全部") and not full_screen(symbol):
        raise ValueError("invalid research series symbol")
    if not marker or (bounds in ("全部", "深度") and not _CODE.fullmatch(selector)):
        return selector, None
    match = _BATCH.fullmatch(bounds)
    if not match or _CODE.fullmatch(selector):
        raise ValueError("invalid research series symbol")
    first, last = map(int, match.groups())
    if not 1 <= last - first + 1 <= _MAX_BATCH:
        raise ValueError("invalid research series symbol")
    return selector, (first, last)


def screen_selector(symbol):
    full = full_screen(symbol)
    symbol, _ = _screen_batch(symbol)
    if _CODE.fullmatch(symbol):
        return ("O" if symbol.endswith(".OF") else "E"), symbol, "", None
    market = "E" if symbol.startswith("场内") else "O"
    selector = symbol[2:] if market == "E" or (full and symbol.startswith("场外")) else symbol
    if full and selector == "全部":
        return market, None, "", None
    category = next((k for k in _CATEGORIES if selector.endswith(k)), None)
    theme = selector.removesuffix(category) if category else selector
    if (theme or not category) and not re.fullmatch(r"[一-鿿]{2,12}", theme):
        raise ValueError("invalid research series symbol")
    return market, None, theme, category


def _fallback_categories(item):
    from .fund_catalog import _categories
    return _categories({"type": None, **item})


def screen_lifecycle(item, start, end):
    """Use the frozen catalog only. An absent optional end is not a verified termination."""
    def day(key):
        value = item.get(key)
        return dp._optional_provider_date(str(value).replace("-", "") if value else None, key)

    try:
        found = day("found_date")
        listed = day("list_date") if item["market"] == "E" else None
        due, delisted = day("due_date"), day("delist_date")
    except dp.ProviderProtocolError:
        return {}, "生命周期日期无法核验"
    dates = dict(found_date=found, list_date=listed, due_date=due, delist_date=delisted)
    if item.get("lifecycle_warnings") or delisted and item["status"] == "L":
        return dates, "存续状态与日期冲突"
    if not found:
        return dates, "成立日期无法核验"
    if item["market"] == "E" and not listed:
        return dates, "上市日期无法核验"
    if listed and listed < found:
        return dates, "上市早于成立"
    if found > start:
        return dates, "基期尚未成立"
    if listed and listed > start:
        return dates, "基期尚未上市"
    if due and due <= end:
        return dates, "到期日未晚于截止日"
    return dates, None


def _catalog(symbol, end, provider, stop, local=None, *, start=None):
    excluded = Counter()
    market, single, theme, category = screen_selector(symbol)
    keywords = _THEMES.get(theme, (theme,)) if theme else ()
    params = {"market": market, "status": "L"}
    if single:
        params["ts_code"] = single
    seen, groups = set(), {}
    matches = skipped = conflicts = 0
    _checkpoint(stop)
    local_rows, version = local(single, market) if local else ([], None)
    for page in range(32):
        _checkpoint(stop)
        batch = local_rows if version else _page(
            provider, "fund_basic", {**params, "offset": page * _PAGE, "limit": _PAGE}, _BASIC)
        for item in batch:
            code = item["ts_code"]
            if (not _CODE.fullmatch(code) or (market == "O") != code.endswith(".OF")
                    or item["market"] != market or item["status"] != "L" or single and code != single):
                raise dp.ProviderProtocolError("fund directory scope mismatch")
            if code in seen:
                raise dp.ProviderProtocolError("fund directory pagination overlaps")
            seen.add(code)
            name, company = _label(item.get("name")), _label(item.get("management"))
            if item.get("lifecycle_warnings"):
                conflicts += 1
                continue
            if not name or not company:
                skipped += 1
                continue
            if keywords and not any(word in name for word in keywords):
                continue
            if category and _CATEGORIES[category] not in (
                item["categories"] if "categories" in item else _fallback_categories(item)
            ):
                continue
            if market == "O" and not single and not category and (
                _PASSIVE.search(name + (item.get("invest_type") or ""))
                or item["fund_type"] not in {"混合型", "股票型"}
            ):
                continue
            dates, issue = screen_lifecycle(item, start or end, end)
            if issue:
                excluded[issue] += 1
                continue
            found = dates["found_date"]
            matches += 1
            group = (company, re.sub(r"[- ]?[A-Z](类)?$", "", name) if market == "O" else code)
            priority = (not name.endswith(("A", "A类")), found, code)
            if group not in groups or priority < groups[group][0]:
                groups[group] = (priority, dict(fund_code=code, name=name, **dates))
        if version or len(batch) < _PAGE:
            break
    else:
        raise dp.ProviderProtocolError("fund directory pagination bound exceeded")
    pool = sorted((row for _, row in groups.values()), key=lambda r: (r["found_date"], r["fund_code"]))
    source = (dict(catalog_source="local", catalog_version=version["version_id"])
              if version else dict(catalog_source="provider"))
    return pool, dict(**source, market=market, category=category,
        catalog_rows=len(seen), catalog_pages=0 if version else page + 1,
        lifecycle_policy="v1", lifecycle_exclusions=dict(excluded),
        skipped_metadata=skipped, skipped_lifecycle=conflicts, matching_classes=matches, distinct_products=len(pool),
        keywords=list(keywords))


def _tenure(pool, end, provider, stop):
    _checkpoint(stop)
    managers = {row["fund_code"]: set() for row in pool}
    codes = list(managers)
    incomplete = set()
    records = []
    attempted = 0
    for i in range(0, len(codes), _MANAGER_BATCH):
        _checkpoint(stop)
        group = codes[i:i + _MANAGER_BATCH]
        attempted += len(group)
        params = {"ts_code": ",".join(group), "limit": _PAGE, "offset": 0}
        try:
            batch = _page(provider, "fund_manager", params, _MANAGER)
            if len(batch) == _PAGE:
                raise dp.ProviderProtocolError("fund manager result may be truncated")
            records.extend(batch)
        except dp.ProviderAuthorizationError:
            incomplete.update(codes[i:])
            break
        except dp.ProviderProtocolError:
            incomplete.update(group)
    for item in records:
        code = item["ts_code"]
        name = _label(item["name"])
        try:
            begin = dp._provider_date(item["begin_date"], "begin_date")
            ann = dp._provider_date(item["ann_date"], "ann_date")
            left = dp._optional_provider_date(item["end_date"], "end_date")
        except dp.ProviderProtocolError:
            incomplete.add(code)
            continue
        if not name or left and left < begin:
            incomplete.add(code)
        elif ann <= end and begin <= end and (not left or left > end):
            managers[code].add((begin, name, ann))
    for row in pool:
        code = row["fund_code"]
        active = sorted(managers[code])
        row["managers"] = [dict(name=name, begin=begin, announced=ann,
            tenure_years=round((date.fromisoformat(end) - date.fromisoformat(begin)).days / 365.25, 2))
            for begin, name, ann in active[:3]]
        row["gaps"] = []
        if not active or code in incomplete or len(active) > 3:
            row["gaps"].append("经理任职记录不足或展示不全")
    return dict(manager_pool=attempted, manager_incomplete_count=len(incomplete),
                with_manager_records=sum(bool(row["managers"]) for row in pool))


def _ranking(symbol, start, end, provider, stop, local):
    rows, metadata = _catalog(symbol, end, provider, stop, local, start=start)
    # A category without a theme can contain thousands of funds. Its pages
    # use catalogue order and read managers only for the requested batch.
    if metadata["category"] and not metadata["keywords"]:
        metadata["selection_order"] = "founded_date"
    else:
        metadata.update(_tenure(rows, end, provider, stop), selection_order="manager_tenure")
        rows.sort(key=lambda row: (
            row["managers"][0]["begin"] if row["managers"] else "99999999",
            row["found_date"], row["fund_code"],
        ))
    return rows, metadata


def _detail_batch(pool, symbol, bounds, market, start, end, report_count):
    first, last = bounds or (1, 1 if _CODE.fullmatch(symbol) else _DEFAULT_BATCH)
    requested = pool[first - 1:last]
    rows = []
    reserved = 0
    for candidate in requested:
        days = (date.fromisoformat(end) - date.fromisoformat(max(start, candidate["found_date"]))).days + 1
        cost = (days + 59) // 60 * (2 if market == "E" else 1) + report_count
        # One candidate can still use its entire historical window. Large
        # windows then naturally use batches of one.
        if rows and reserved + cost > _DETAIL_SEGMENT_BUDGET:
            break
        reserved += cost
        rows.append(candidate.copy())

    screened_last = first + len(rows) - 1 if rows else None
    shortfall = None
    next_selector = None
    if len(rows) < len(requested):
        shortfall = "segment_budget"
        next_selector = f"{symbol}#{screened_last + 1}-{min(last, len(pool))}"
    else:
        if bounds and len(requested) < last - first + 1:
            shortfall = "catalog_exhausted"
        if screened_last is not None and screened_last < len(pool):
            next_selector = f"{symbol}#{screened_last + 1}-{min(screened_last + last - first + 1, len(pool))}"
    return rows, dict(explicit=bounds is not None, requested_start=first, requested_end=last,
                      screened_start=first if rows else None, screened_end=screened_last,
                      next_selector=next_selector, shortfall_reason=shortfall)


def _nav(rows, end, gaps):
    points = [(r["nav_date"], r["adj_nav"]) for r in rows
              if r.get("ann_date") and r["ann_date"] <= end and (r.get("adj_nav") or 0) > 0]
    if len(points) != len(rows):
        gaps.append("已排除未公告或缺少复权净值的记录")
    if len(points) < 2:
        gaps.append("复权净值观测不足")
        return None
    stats = _performance(points)
    changes = [b[1] / a[1] - 1 for a, b in zip(points, points[1:])]
    volatility = round(100 * stdev(changes), 4) if len(changes) >= 2 and all(map(isfinite, changes)) else None
    return dict(count=len(points), first_date=points[0][0], last_date=points[-1][0],
                first_adj_nav=points[0][1], last_adj_nav=points[-1][1],
                return_pct=stats["total_return_pct"], max_drawdown_pct=stats["max_drawdown_pct"],
                observed_volatility_pct=volatility)


def portfolio_summary(rows):
    latest = max(row["ann_date"] for row in rows)
    positions = [row for row in rows if row["ann_date"] == latest]
    positions.sort(key=lambda row: (-row["mkv"], row["symbol"]))
    weights = [row.get("stk_mkv_ratio") for row in positions[:10]]
    top = None
    if len(weights) == 10 and None not in weights and 0 < sum(weights) <= 100.1:
        top = round(sum(weights), 4)
    return dict(period=positions[0]["end_date"], announced=latest, disclosed_count=len(positions),
                top10_stock_pct=top, largest=[dict(code=row["symbol"], stock_pct=row["stk_mkv_ratio"])
                                               for row in positions[:3]])


def build_screen(query, provider, stop, *, chunk=None, local=None, roster=None):
    """Reuse a verified candidate order and detail only the selected batch."""
    from .series_provider import fetch_series

    symbol, bounds = _screen_batch(query["symbol"])
    start, end = query["start_date"], query["end_date"]
    _checkpoint(stop)

    def load():
        rows, meta = _ranking(symbol, start, end, provider, stop, local)
        return dict(rows=rows, metadata=meta)

    ranking = roster(symbol, load) if roster else load()
    metadata = {**ranking["metadata"], "ranking_version": _hash({**query, "symbol": symbol, "ranking": ranking})}
    reports = list(segments("fund_portfolio", start, end))[-4:]
    rows, metadata["batch"] = _detail_batch(ranking["rows"], symbol, bounds, metadata["market"],
                                            start, end, len(reports))
    if metadata["selection_order"] == "founded_date":
        metadata.update(_tenure(rows, end, provider, stop))
    else:
        for candidate in rows:
            candidate["gaps"] = candidate["gaps"].copy()
    segments_read = 0

    def read(endpoint, code, lo, hi):
        nonlocal segments_read
        _checkpoint(stop)
        segments_read += 1
        scope = dict(endpoint=endpoint, symbol=code, start_date=lo, end_date=hi)
        return chunk(scope) if chunk else fetch_series(provider(), **scope)

    denied = set()
    for candidate in rows:
        code, gaps = candidate["fund_code"], candidate["gaps"]
        candidate.update(nav=None, holdings=None)
        endpoints = ["fund_nav", "fund_portfolio"]
        if metadata["market"] == "E":
            endpoints.append("fund_daily")
            candidate["price"] = None
        for endpoint in endpoints:
            if endpoint in denied:
                gaps.append(endpoint + " 权限未通过")
                continue
            try:
                if endpoint == "fund_daily":
                    prices = []
                    for lo, hi in segments(endpoint, max(start, candidate["found_date"]), end):
                        prices.extend((r["trade_date"], r["close"]) for r in read(endpoint, code, lo, hi)
                                      if (r.get("close") or 0) > 0)
                    if len(prices) >= 2:
                        first, last = prices[0], prices[-1]
                        candidate["price"] = dict(count=len(prices), first_date=first[0], last_date=last[0],
                            first_close=first[1], last_close=last[1],
                            return_pct=round((last[1] / first[1] - 1) * 100, 6))
                    else:
                        gaps.append("场内收盘价观测不足")
                elif endpoint == "fund_nav":
                    values = []
                    for lo, hi in segments(endpoint, max(start, candidate["found_date"]), end):
                        values.extend(read(endpoint, code, lo, hi))
                    candidate["nav"] = _nav(values, end, gaps)
                else:
                    for lo, hi in reversed(reports):
                        positions = [r for r in read(endpoint, code, lo, hi) if r["ann_date"] <= end]
                        if positions:
                            candidate["holdings"] = portfolio_summary(positions)
                            break
                    if not candidate["holdings"] or candidate["holdings"]["top10_stock_pct"] is None:
                        gaps.append("区间内可见持仓或前十大权重不足")
            except dp.ProviderAuthorizationError:
                denied.add(endpoint)
                gaps.append(endpoint + " 权限未通过")
            except dp.ProviderProtocolError:
                gaps.append(endpoint + " 返回未通过核验")
    _checkpoint(stop)
    return rows, {**metadata, "status": "observed_only", "segment_count": max(segments_read, 1),
                  "missing_count": None, "detail_count": len(rows),
                  "candidates_with_gaps": sum(bool(row["gaps"]) for row in rows)}


def analyze_screen(rows, integrity):
    if integrity.get("full_scan"):
        from .fund_universe import analyze_universe
        return analyze_universe(rows, integrity)
    notes = [
        "存续基金当前目录，非历史时点证明。经理仅为供应商截至窗口末未列离任或离任在后的任职记录，可能滞后。任期是按记录估算，不能断言现任、共同管理、个人收益或全部从业经验。",
        "收益、最大回撤基于已公告复权净值。波动为相邻观测收益率样本标准差，未年化。核对各基金实际覆盖日期，缺口可能低估风险。",
        "持仓取区间内最近四个季末中已公告的最新披露，权重占股票市值，不是净资产占比。集中度不代表个股稳健性。",
    ]
    listed = integrity.get("market") == "E"
    source = "本地基金目录" if integrity.get("catalog_source") == "local" else "供应商按需目录"
    if "catalog_rows" in integrity:
        notes.insert(0, f"来源为{source}，{'场内' if listed else '场外'}，"
                    f"读取{integrity['catalog_rows']}条存续记录，匹配{integrity['matching_classes']}条，"
                    f"去重后{integrity['distinct_products']}个候选。")
    if integrity.get("skipped_lifecycle") or integrity.get("skipped_metadata"):
        notes.append(f"剔除状态与日期矛盾的记录{integrity.get('skipped_lifecycle', 0)}条、"
                     f"基础字段不足或不规范的记录{integrity.get('skipped_metadata', 0)}条。")
    if integrity.get("lifecycle_policy"):
        notes.append("仅选基期已成立、场内已上市且未发现截至期末到期或终止的当前存续基金，存在幸存者偏差。")
        if integrity["lifecycle_exclusions"]:
            notes.append("候选池另行排除：" + "、".join(
                f"{reason}{n}条" for reason, n in sorted(integrity["lifecycle_exclusions"].items())))
    batch = integrity.get("batch")
    if not rows and integrity.get("distinct_products", 0) == 0:
        notes.append("按指定条件和范围未匹配到可核验候选。不能推断市场上不存在此类基金，不推荐其他标的。")
    elif not rows:
        notes.append("本批起始位置超出当前匹配候选数量。")
    if listed:
        notes.append("price 为未复权收盘价变化，不含分红，不能替代净值收益。按交易所代码区分。")
    if integrity.get("keywords") or integrity.get("category"):
        method = "按指定类别或名称关键词匹配。" if listed or integrity.get("category") else (
            "名称关键词初筛存续股票型和混合型，剔除显式指数等产品。")
        if not listed:
            method += "按管理人及去份额后缀名称去重，优先A。"
        order = {
            "founded_date": "同类别按成立日期及代码顺序分批，经理仅查本批。",
            "manager_tenure": "按可见最长任职记录、成立日期及代码顺序分批，缺少任职记录的候选排在最后。",
        }.get(integrity.get("selection_order"), "历史快照先按成立日期选样，再按可见最长任职记录排序。")
        notes.append(method + order + f"尝试查询{integrity['manager_pool']}只的经理，"
                     f"其中{integrity.get('with_manager_records', '未知')}只有可用任职记录。")
        if integrity.get("manager_incomplete_count"):
            notes.append(f"{integrity['manager_incomplete_count']}只的经理响应无法完整核验，影响任职排序或比较。")
    if batch:
        if rows:
            notes.append(f"本批核验候选第{batch['screened_start']}至{batch['screened_end']}位，共{len(rows)}只，"
                         f"其中{integrity['candidates_with_gaps']}只有数据缺口。")
        if batch["shortfall_reason"] == "segment_budget":
            notes.append("本批历史分段工作量已达上限，余下候选需分批核验。")
        elif batch["shortfall_reason"] == "catalog_exhausted":
            notes.append("本批指定范围超出当前匹配候选数量。")
        if batch["next_selector"]:
            notes.append(f"后续批次可按相同历史区间使用 {batch['next_selector']}。")
    elif integrity.get("manager_pool") is not None:
        notes.append(f"该历史快照共核验{len(rows)}只基金。")
    for section, key, label, descending in (
        ("nav", "return_pct", "收益从高到低", True),
        ("nav", "max_drawdown_pct", "最大回撤从浅到深（越负越深）", True),
        ("nav", "observed_volatility_pct", "波动从低到高", False),
        ("holdings", "top10_stock_pct", "前十大占股票市值从低到高", False),
    ):
        groups = {}
        for row in rows:
            value = (row.get(section) or {}).get(key)
            if value is not None:
                groups.setdefault(value, []).append(row["fund_code"])
        if sum(map(len, groups.values())) > 1:
            order = "、".join(
                f"{'与'.join(groups[v])}（{v:g}%）" for v in sorted(groups, reverse=descending)
            )
            notes.append(f"仅按有值样本的实际观测，{label}为{order}。")
    return {"count": len(rows), "notes": notes}
