"""ADR-0152. Compute over one authorized cohort with one common trading calendar.

Rank and aggregate unrounded values before serializing the rows. A read of an
immutable result never consults today's catalog, managers, or benchmark mapping.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
import re

from .quant_metrics import decimal, display

_LIMIT = 12
_BASIS = 252


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("invalid peer date")
    datetime.strptime(value, "%Y%m%d")
    return value


def _label(value):
    if isinstance(value, str) and re.fullmatch(r"[一-鿿A-Za-z0-9（）()：、%％，,·&+_. /-]{1,60}", value.strip()):
        return value.strip() or None
    return None


def _levels(source, days):
    points = [decimal(source.get(day)) for day in days]
    return [v if v is not None and v > 0 else None for v in points]


def _returns(points):
    if len(points) < 2 or None in points:
        return None, []
    return ((points[-1] / points[0] - 1) * 100,
            [(b / a - 1) * 100 for a, b in zip(points, points[1:])])


def _annual_volatility(values):
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return (variance * _BASIS).sqrt()


def _drawdown(points):
    peak = points[0]
    worst = Decimal(0)
    for value in points:
        peak = max(value, peak)
        worst = min(worst, (value / peak - 1) * 100)
    return worst


def _tenures(records, days, nav):
    # A dated change can introduce co-managers. No splitting or compounding
    # returns across people, names or share classes.
    seen = set()
    selected = []
    for record in records or ():
        name = _label(record.get("name"))
        if not name or record.get("date_conflict"):
            continue
        try:
            begin = _day(record.get("begin_date"))
            end = _day(record["end_date"]) if record.get("end_date") else None
            ann = _day(record["ann_date"]) if record.get("ann_date") else None
        except ValueError:
            continue
        key = (name, begin, end)
        if key in seen or (ann and ann > days[-1]):
            continue
        first = bisect_left(days, begin)
        stop = bisect_left(days, end) if end else len(days)
        if stop <= first:
            continue
        seen.add(key)
        path = nav[first:stop]
        value, _ = _returns(path)
        selected.append(dict(name=name, begin_date=begin, end_date=end, ann_date=ann,
                             first_date=days[first], last_date=days[stop-1], sessions=len(path),
                             coverage_pct=display(Decimal(len(path) * 100) / len(days)),
                             missing_count=path.count(None), product_return_pct=display(value)))
    return sorted(selected, key=lambda x: (-x["sessions"], x["name"], x["first_date"]))


def _candidate(candidate, days, target, benchmark, index_return, index_changes):
    code = candidate["symbol"]
    values = _levels(candidate.get("nav") or {}, days)
    total, changes = _returns(values)
    active = [v - b for v, b in zip(changes, index_changes)] if changes and index_changes else []
    return dict(
        symbol=code, target=code == target, name=_label(candidate.get("name")),
        management=_label(candidate.get("management")), start=days[0], date=days[-1], sessions=len(days),
        missing_count=values.count(None), benchmark_missing=benchmark.count(None) if benchmark else None,
        return_pct=total, rank=None, percentile_pct=None,
        max_drawdown_pct=display(_drawdown(values)) if changes else None,
        annualized_volatility_pct=display(_annual_volatility(changes)),
        benchmark_return_pct=display(index_return),
        excess_return_pp=display(total - index_return) if active else None,
        tracking_deviation_pp=display(sum(active) / len(active)) if active else None,
        tracking_error_pct=display(_annual_volatility(active)),
        company=None, managers=_tenures(candidate.get("managers"), days, values),
    )


def _rank(rows):
    valid = sorted(r["return_pct"] for r in rows if r["return_pct"] is not None)
    groups = defaultdict(list)
    for row in rows:
        if row["management"]:
            groups[row["management"]].append(row["return_pct"])
    summaries = {}
    for company, cohort in groups.items():
        good = [value for value in cohort if value is not None]
        summaries[company] = dict(count=len(cohort), valid=len(good),
                                  mean_return_pct=display(sum(good) / len(good)) if good else None,
                                  positive_count=sum(v > 0 for v in good))
    for row in rows:
        row["company"] = summaries.get(row["management"])
        row["candidate_count"] = len(rows)
        row["eligible_count"] = len(valid)
        value = row["return_pct"]
        if value is None:
            continue
        row["return_pct"] = display(value)
        if len(valid) < 2:
            continue
        below_or_equal = bisect_right(valid, value)
        row["rank"] = len(valid) - below_or_equal + 1
        row["percentile_pct"] = display(Decimal(below_or_equal * 100) / len(valid))
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, r["symbol"]))


def build_peers(candidates, benchmark, days, target):
    """NAVs must already be adjusted. The caller enforces lifecycle and exact index identity."""
    days = [_day(day) for day in days]
    if not days or days != sorted(set(days)):
        raise ValueError("ordered unique sessions required")
    with localcontext() as context:
        context.prec = 42
        index = _levels(benchmark, days) if benchmark is not None else []
        index_return, changes = _returns(index)
        rows = []
        seen = set()
        for candidate in candidates:
            code = candidate["symbol"]
            if not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|OF)", code) or code in seen:
                raise ValueError("invalid or duplicate peer")
            seen.add(code)
            rows.append(_candidate(candidate, days, target, index, index_return, changes))
        _rank(rows)
        return rows


def _table(title, columns, records):
    return dict(title=title, headers=columns.split(), rows=records[:_LIMIT])


def peer_analysis(rows, integrity):
    """Render only metrics previously computed on this snapshot, not a page of rows."""
    if not rows:
        raise ValueError("peer analysis requires a verified cohort")
    sample = rows[0]
    eligible = sum(row["return_pct"] is not None for row in rows)

    def code(row):
        return row.get("code", row["symbol"])

    window = ("start", "date", "sessions", "benchmark_missing", "benchmark_return_pct")
    if (len({code(r) for r in rows}) != len(rows)
            or sum(bool(r["target"]) for r in rows) > 1
            or any(r["candidate_count"] != len(rows) or r["eligible_count"] != eligible
                   or any(r[k] != sample[k] for k in window) for r in rows)):
        raise ValueError("partial or inconsistent peer cohort")
    ordered = sorted(rows, key=lambda r: not r["target"])
    show = ordered[:_LIMIT]
    tables = [
        _table("同类范围与可比样本（按独立代码）", "首日 末日 交易日数 候选 可比 未入榜 指数缺日",
               [[sample["start"], sample["date"], sample["sessions"], len(rows), eligible,
                 len(rows) - (eligible if eligible >= 2 else 0), sample["benchmark_missing"]]]),
        _table("复权净值表现与收益排名（%）", "代码 基金 缺日 收益 最大回撤 年化波动 名次 收益分位",
               [[code(r), r["name"], r["missing_count"], r["return_pct"], r["max_drawdown_pct"],
                 r["annualized_volatility_pct"], r["rank"], r["percentile_pct"]] for r in show]),
    ]
    if sample["benchmark_missing"] is not None:
        tables.append(_table("对标表现（按同期指数收盘）", "代码 指数收益（%） 超额（百分点） 日均跟踪偏差（百分点） 年化跟踪误差（%）",
                             [[code(r), r["benchmark_return_pct"], r["excess_return_pp"], r["tracking_deviation_pp"],
                               r["tracking_error_pct"]] for r in show]))
    companies = {}
    managers = []
    for r in ordered:
        company = r["company"]
        if company and r["management"] not in companies:
            companies[r["management"]] = [code(r), r["management"], company["count"], company["valid"],
                                           company["mean_return_pct"], company["positive_count"]]
        for m in r["managers"]:
            managers.append([code(r), m["name"], m["first_date"], m["last_date"], m["sessions"],
                             m["coverage_pct"], m["missing_count"], m["product_return_pct"]])
    if companies:
        tables.append(_table("管理人样本内产品（等权，%）", "代码 公司 样本数 有效数 平均收益 正收益数",
                             list(companies.values())))
    if managers:
        tables.append(_table("任期内产品表现（非个人归因）", "代码 经理 首日 末日 交易日数 覆盖（%） 缺日 产品收益（%）", managers))
    notes = [
        "复权净值按共同交易日计算，缺日不填补、不排名。最大回撤为非正数。"
        "按未舍入收益降序并列排名，分位为不高于本产品的有效样本比例，单只不计分位。",
        "区间超额为收益百分点之差，偏差为日简单收益差的有符号均值。"
        "波动和跟踪误差用样本标准差乘根号252。指数收盘不代表含红利再投资。",
        "公司按本次有效代码等权，非全公司业绩。任期从起日至离任日前按窗口交易日取交集，"
        "共管期不做个人归因。当前目录不证明历史可知。各表目标优先，最多展示十二条。",
    ]
    if not managers:
        notes.append("未取得可核验的区间经理任期，不推断无人管理。")
    return dict(count=len(rows), date_field="date", formula_version="fund.v1", notes=notes,
                eligible_count=eligible, financial_tables=tables, latest=sample["date"],
                truncated=max(len(rows), len(managers), len(companies)) > _LIMIT)
