"""ADR-0152. Build immutable research results from exact ETF mappings and daily observations."""
from collections import Counter
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .fund_catalog import screen_rows, fetch_managers, IncompleteFundCatalog
from .fund_peer_analysis import build_peers, peer_analysis
from .fund_reference import fetch_reference
from .fund_screen import screen_lifecycle
from .market_readiness import _hash
from .research_progress import checkpoint
from .series_history import segments, windows

STUDIES = {"fund_peer": ["fund_basic", "etf_basic", "fund_manager", "fund_nav", "index_daily"],
           "fund_benchmark": ["fund_basic", "etf_basic", "mkt_idx_bmk"],
           "fund_filing": ["csrc_fund_new"]}
SCHEMA = "fund.v1"
_REFERENCE = "fund_reference_v2"


class MissingProduct(ValueError):
    pass


def validate(ep, symbol):
    if ep not in STUDIES or not isinstance(symbol, str):
        raise ValueError("invalid fund study")
    if ep == "fund_filing":
        if symbol != "ALL" and not re.fullmatch("[一-鿿]{2,12}", symbol):
            raise ValueError("invalid filing selector")
    elif not (ep == "fund_benchmark" and symbol == "ALL") and not dp._FUND_SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError("one fund required")


def same_group(target, other, mapping):
    if target["market"] != other["market"]:
        return False
    if target["market"] == "E":
        key = mapping.get(target["ts_code"], {}).get("index_code")
        return bool(key and key == mapping.get(other["ts_code"], {}).get("index_code"))
    return all(target.get(k) and target[k] == other.get(k) for k in ("fund_type", "invest_type", "benchmark"))


def _reference_key(day):
    return dict(endpoint=_REFERENCE, symbol="ALL", start_date=day, end_date=day)


def sync_reference(store, provider, guard=None):
    # Only publish the two current directories as a checked pair.
    day = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")

    def load():
        etfs = fetch_reference(provider(), "etf_basic")
        benchmarks = fetch_reference(provider(), "mkt_idx_bmk")
        if not etfs or not benchmarks:
            raise dp.ProviderProtocolError("incomplete reference")
        return [dict(etfs=etfs, benchmarks=benchmarks)]
    bundle, = store._screen_section(_reference_key(day), load, guard)
    return bundle


def _link(bundle, code):
    etf = next((r for r in bundle["etfs"] if r["ts_code"] == code), None)
    if not etf:
        return None
    index = etf.get("index_code")
    ref = next((r for r in bundle["benchmarks"] if r["ts_code"] == index), {})
    return dict(index_code=index, index_name=etf.get("index_name"),
                bmk_type=ref.get("bmk_type"), bmk_level=ref.get("bmk_level"),
                matched_count=sum(1 for r in bundle["etfs"] if r["index_code"] == index) if index else None)


def current_tracking(store, code):
    from .market_series import _verified_rows
    if not dp._LISTED_FUND_SYMBOL_PATTERN.fullmatch(code):
        return None
    row = store._fetch_one("""SELECT start_date, checked_at, rows_json, data_version FROM market_series_segments
        WHERE endpoint=:endpoint AND symbol='ALL' AND start_date=end_date
        ORDER BY checked_at DESC LIMIT 1""", {"endpoint": _REFERENCE})
    if not row:
        return None
    bundle, = _verified_rows(row, _reference_key(row["start_date"]))
    link = _link(bundle, code)
    return dict(link, checked_at=row["checked_at"]) if link else None


def metadata(ep, rows, count, **fields):
    dates = sorted({r["date"] for r in rows})
    return dict(status="observed_only", basis="observed_filings" if ep == "fund_filing" else "observed_funds",
                segment_count=max(1, count), observed_count=len(dates), dates_sha256=_hash(dates),
                missing_count=None, fund_schema=SCHEMA, **fields)


def filing_match(selector, row):
    if selector == "ALL" or any(selector in (row.get(k) or "") for k in ("fund_name", "company", "type")):
        return True
    # Tushare uses short manager names. Only expand a complete company field,
    # never strip a product keyword before substring matching.
    company = row.get("company") or ""
    return bool(company and selector in (company + "基金", company + "基金管理有限公司",
                                         company + "基金管理股份有限公司"))


def _filings(store, provider, q, stop, guard):
    rows = []
    selector = q["symbol"]
    parts = list(windows(q["start_date"], q["end_date"], 91))
    for i, (a, b) in enumerate(parts):
        if stop():
            raise InterruptedError
        key = dict(endpoint="fund_filing_v2", symbol=selector, start_date=a, end_date=b)

        def load():
            return [r for r in fetch_reference(provider(), "csrc_fund_new", a, b)
                    if filing_match(selector, r)]
        rows.extend(dict(r, symbol=selector, date=r["report_date"])
                    for r in store._screen_section(key, load, guard))
        checkpoint(i+1, len(parts), "segments")
    rows.sort(key=lambda r: (r["date"], r.get("status_date") or "", r["fund_name"]), reverse=True)
    return rows, metadata("fund_filing", rows, len(parts), filing_match_version=2)


def _window_managers(provider, symbol, sessions):
    records = []
    for record in fetch_managers(provider, symbol):
        if record["date_conflict"] or not record.get("begin_date"):
            continue
        begin = record["begin_date"].replace("-", "")
        end = (record.get("end_date") or "99991231").replace("-", "")
        ann = (record.get("ann_date") or "").replace("-", "")
        if ann <= sessions[-1] and any(begin <= day < end for day in sessions):
            records.append(record)
    return records


def _peer_rows(store, provider, query, bundle, pool, target, stop, guard, sessions):
    start, end = query["start_date"], query["end_date"]
    code = query["symbol"]
    mapping = {r["ts_code"]: r for r in bundle["etfs"]}
    index = mapping.get(code, {}).get("index_code")
    candidates = [r for r in pool if r["ts_code"] == code or same_group(target, r, mapping)]
    rejected = Counter()
    selected = []
    for r in candidates:
        _, reason = screen_lifecycle(r, start, end)
        if reason:
            rejected[reason] += 1
        if not reason or r["ts_code"] == code:
            selected.append((r, reason))
    keys = []
    def prices(ep, symbol):
        levels = {}
        for a, b in segments(ep, start, end):
            if stop():
                raise InterruptedError
            key = dict(endpoint=ep, symbol=symbol, start_date=a, end_date=b)
            data = store._chunk(key, provider, {}, guard)
            keys.append(_hash([key, data]))
            for item in data:
                d, v = (item["nav_date"], item["adj_nav"]) if ep == "fund_nav" else (item["trade_date"], item["close"])
                if d in levels:
                    raise ValueError("duplicate level")
                levels[d] = v
        return levels

    benchmark = None
    if index and dp._INDEX_SYMBOL_PATTERN.fullmatch(index):
        try:
            benchmark = prices("index_daily", index)
        except (dp.ProviderProtocolError, dp.ProviderAuthorizationError):
            rejected["指数未核验"] += 1
    inputs = []
    for i, (r, reason) in enumerate(selected):
        if stop():
            raise InterruptedError
        symbol = r["ts_code"]
        nav, managers = {}, []
        if not reason:
            try:
                nav = prices("fund_nav", symbol)
            except (dp.ProviderProtocolError, dp.ProviderAuthorizationError):
                rejected["净值未核验"] += 1
            key = dict(endpoint="fund_peer_manager_v2", symbol=symbol, start_date=start, end_date=end)
            try:
                managers = store._screen_section(key, lambda: _window_managers(provider(), symbol, sessions), guard)
            except (dp.ProviderProtocolError, dp.ProviderAuthorizationError, IncompleteFundCatalog):
                rejected["任期未核验"] += 1
        inputs.append(dict(symbol=symbol, name=r["name"], management=r["management"], nav=nav,
                           managers=[{k: (v.replace("-", "") if v and k.endswith("_date") else v)
                                      for k, v in m.items()} for m in managers if not m["date_conflict"]]))
        checkpoint(i+1, len(selected), "funds")
    rows = build_peers(inputs, benchmark, sessions, code)
    for row in rows:
        row["code"], row["symbol"] = row["symbol"], code
    return rows, dict(index_code=index, index_name=mapping.get(code, {}).get("index_name"),
                      cohort_verified=same_group(target, target, mapping), group_count=len(candidates), exclusions=dict(rejected), segment_count=max(1, len(keys)),
                      inputs_sha256=_hash(keys), sessions_sha256=_hash(sessions))


def prepare(store, provider, query, stop, guard, sessions):
    ep, code, end = query["endpoint"], query["symbol"], query["end_date"]
    if ep == "fund_filing":
        return _filings(store, provider, query, stop, guard)
    bundle = sync_reference(store, provider, guard)
    reference = _hash(bundle)
    if code == "ALL":
        rows = [dict(symbol=code, date=end, code=r["ts_code"], name=r["name"],
                     bmk_level=r["bmk_level"], bmk_type=r["bmk_type"], bmk_src=r["bmk_src"])
                for r in bundle["benchmarks"]]
        return rows, metadata(ep, rows, 1, reference_version=reference)
    market = "O" if code.endswith(".OF") else "E"
    pool, version = screen_rows(store, code if ep == "fund_benchmark" else None, market)
    target = next((r for r in pool if r["ts_code"] == code), None)
    if not target or not version:
        raise MissingProduct("fund not in active catalog")
    info = dict(catalog_version=version["version_id"], reference_version=reference,
                benchmark_text=target.get("benchmark"), market=market)
    if ep == "fund_benchmark":
        rows = [dict(symbol=code, date=end, code=code, name=target["name"], benchmark=target["benchmark"],
                     **(_link(bundle, code) or {}))]
        return rows, metadata(ep, rows, 1, **info)
    rows, detail = _peer_rows(store, provider, query, bundle, pool, target, stop, guard, sessions)
    return rows, metadata(ep, rows, detail.pop("segment_count"), **info, **detail)


def _table(title, columns, rows):
    return dict(title=title, headers=columns.split(), rows=rows[:12])


def analyze(ep, rows, integrity):
    if integrity.get("fund_schema") != SCHEMA:
        raise ValueError("unknown fund study version")
    if ep == "fund_peer":
        result = peer_analysis(rows, integrity)
        if not integrity.get("cohort_verified"):
            result["notes"].append("分组字段不足，仅展示目标，不作同类排名。")
        elif result["eligible_count"] < 2:
            result["notes"].append("有效样本不足两只，不排名。")
        if integrity.get("index_code"):
            result["notes"].append("同指数ETF可能含增强型产品，收益排名不代表跟踪质量。")
        result["notes"].append("场外按基金类型、投资方式和基准文本完全相同分组，场内按明确跟踪代码。"
                               "没有可核验的单一指数不算超额收益，样本来自当前存续目录。")
        return result
    tables = []
    if ep == "fund_filing":
        notes = ["按上报日检索，进度按当前观测，状态日期可能晚于区间。记录数不是独立产品数。日期冲突不判定进度，申报不代表发行、获批或存续。"]
        if rows:
            conflicts = sum(bool(r.get("date_conflict")) for r in rows)
            tables = [_table("申报记录汇总", "记录数 公司数 上报日数 日期冲突",
                             [[len(rows), len({r["company"] for r in rows if r.get("company")}),
                               integrity["observed_count"], conflicts]]),
                      _table("最近申报记录", "上报日 公司 基金 类型 事项 状态日 进度",
                             [[r["date"], r["company"], r["fund_name"], r["type"], r["report_category"],
                               r["status_date"], "日期冲突" if r.get("date_conflict") else r["status"]] for r in rows])]
    else:
        notes = ["当前库仅反映本次读取，查询日期不是历史有效期。基金合同基准与 ETF 跟踪代码分列，禁止按名称猜测，未列入基准库不等于没有跟踪指数。"]
        if rows[0]["symbol"] == "ALL":
            levels = Counter(r["bmk_level"] for r in rows)
            tables = [_table("当前基准库统计", "层级 数量", [[k,v] for k,v in sorted(levels.items())]),
                      _table("当前基准清单", "代码 指数 层级 类别 编制机构",
                             [[r["code"], r["name"], r["bmk_level"], r["bmk_type"], r["bmk_src"]] for r in rows])]
        else:
            r = rows[0]
            tables = [_table("当前基准与跟踪关系", "代码 基金 合同基准 指数代码 指数 层级 类别 同指数只数",
                             [[r["code"], r["name"], r["benchmark"], r.get("index_code"), r.get("index_name"),
                               r.get("bmk_level"), r.get("bmk_type"), r.get("matched_count")]])]
    return dict(count=len(rows), date_field="date", formula_version=SCHEMA, notes=notes, financial_tables=tables,
                latest=max((r["date"] for r in rows), default=None), truncated=len(rows)>12)
