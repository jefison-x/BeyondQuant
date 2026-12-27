"""Equity research summaries from one immutable observation set (ADR-0140)."""
from math import isfinite
from statistics import mean, median

from .financial_analysis import report_tables
from .quant_metrics import decimal, delta, display, field_coverage, growth

# The first field is the default screen. Keep a small set of metrics in the
# annual time series; a screen may instead select any listed measurement.
_REPORTS = {
    "fina_indicator": {
        "roe": "%", "roe_dt": "%", "eps": "元/股", "bps": "元/股", "debt_to_assets": "%",
        "netprofit_yoy": "%", "or_yoy": "%", "grossprofit_margin": "%", "netprofit_margin": "%",
        "roic": "%", "roa": "%", "roe_waa": "%", "profit_dedt": "元", "extra_item": "元",
        "dt_netprofit_yoy": "%", "current_ratio": "倍", "quick_ratio": "倍", "cash_ratio": "倍",
        "ar_turn": "次", "assets_turn": "次", "assets_to_eqt": "倍", "dp_assets_to_eqt": "倍",
        "ocf_to_debt": "倍", "ocf_to_shortdebt": "倍", "ocfps": "元/股", "ocf_yoy": "%",
        "q_roe": "%", "q_dt_roe": "%", "q_ocf_to_sales": "%", "q_sales_yoy": "%", "q_op_qoq": "%",
        "ebit": "元", "ebitda": "元", "interestdebt": "元", "netdebt": "元",
    },
    "income": {
        "revenue": "元", "total_revenue": "元", "n_income": "元", "n_income_attr_p": "元",
        "basic_eps": "元/股", "operate_profit": "元", "oper_cost": "元", "total_profit": "元",
        "sell_exp": "元", "admin_exp": "元", "fin_exp": "元", "rd_exp": "元", "income_tax": "元",
    },
    "balancesheet": {
        "total_assets": "元", "total_liab": "元", "total_hldr_eqy_exc_min_int": "元", "money_cap": "元",
        "total_hldr_eqy_inc_min_int": "元", "total_cur_assets": "元", "total_cur_liab": "元",
        "accounts_receiv": "元", "inventories": "元", "goodwill": "元", "st_borr": "元", "lt_borr": "元",
    },
    "cashflow": {
        "n_cashflow_act": "元", "n_cashflow_inv_act": "元", "n_cash_flows_fnc_act": "元", "free_cashflow": "元",
        "net_profit": "元", "c_fr_sale_sg": "元", "c_pay_acq_const_fiolta": "元",
    },
}
_TRENDS = {
    "fina_indicator": ("roe", "grossprofit_margin", "netprofit_margin", "debt_to_assets", "eps"),
    "income": ("revenue", "n_income_attr_p", "operate_profit"),
    "balancesheet": ("total_assets", "total_liab", "total_hldr_eqy_exc_min_int"),
    "cashflow": ("n_cashflow_act", "n_cashflow_inv_act", "n_cash_flows_fnc_act", "free_cashflow"),
}


def number(value):
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if isfinite(value) else None
    except OverflowError:
        return None


def rounded(value):
    return round(value, 6) if number(value) is not None else None


def validate_screen(endpoint, symbol, screen):
    """Filters affect the read projection only, never data acquisition."""
    if screen is None:
        return
    if (symbol != "ALL" or endpoint not in _REPORTS or not isinstance(screen, dict)
            or set(screen) - {"field", "min", "max", "ascending", "limit"}
            or not isinstance(screen.get("field"), str) or screen["field"] not in _REPORTS[endpoint]
            or type(screen.get("ascending", False)) is not bool
            or type(screen.get("limit", 10)) is not int or not 1 <= screen.get("limit", 10) <= 20
            or any(number(screen[k]) is None for k in ("min", "max") if k in screen)
            or ("min" in screen and "max" in screen and screen["min"] > screen["max"])):
        raise ValueError("invalid single-period financial screen")


def valuation(rows, *, index=False):
    """Empirical percentile of the final trading day's positive multiple."""
    result = {}
    for field in ("pe", "pe_ttm", "pb", "ps", "ps_ttm"):
        if index and field in {"ps", "ps_ttm"}:
            continue
        items = [number(row.get(field)) for row in rows]
        valid = [v for v in items if v is not None and v > 0]
        current = items[-1] if items else None
        rank = None
        if current is not None and current > 0:
            rank = rounded(100 * sum(v <= current for v in valid) / len(valid))
        result[field] = dict(latest=current, valid_count=len(valid), percentile_pct=rank,
                             premium_to_median_pct=growth(median(valid), current) if rank is not None else None,
                             premium_to_mean_pct=growth(mean(valid), current) if rank is not None else None,
                             median=rounded(median(valid)) if valid else None,
                             mean=rounded(mean(valid)) if valid else None,
                             min=min(valid, default=None), max=max(valid, default=None))
    return result


def _publication(row):
    return {k: row[k] for k in ("ann_date", "f_ann_date", "revision_count", "update_flag") if k in row}


def _ranking(rows, field, screen):
    if len({row["end_date"] for row in rows}) > 1 or len({row["symbol"] for row in rows}) != len(rows):
        raise ValueError("screen requires one report per symbol for a single reporting period")
    direction = 1 if screen.get("ascending", False) else -1
    matches = []
    for row in rows:
        v = number(row.get(field))
        if v is not None and ("min" not in screen or v >= screen["min"]) and ("max" not in screen or v <= screen["max"]):
            matches.append(dict(symbol=row["symbol"], value=v, **_publication(row)))
    matches.sort(key=lambda item: (direction * item["value"], item["symbol"]))
    return dict(end_date=rows[0]["end_date"] if rows else None, matched_count=len(matches),
                ascending=direction == 1, ranking=matches[:screen.get("limit", 10)],
                filters={key: screen[key] for key in ("min", "max") if key in screen})


def _flow(row, periods, key):
    day = row["end_date"]
    year, quarter = int(day[:4]), day[4:]
    value = decimal(row.get(key))
    if value is None or quarter not in {"0331", "0630", "0930", "1231"}:
        return None, None
    q = value
    if quarter != "0331":
        base = day[:4] + {"0630": "0331", "0930": "0630", "1231": "0930"}[quarter]
        earlier = decimal(periods.get(base, {}).get(key))
        q = value - earlier if earlier is not None else None
    ttm = value
    if quarter != "1231":
        prev_annual = decimal(periods.get(f"{year-1:04d}1231", {}).get(key))
        prev_ytd = decimal(periods.get(f"{year-1:04d}{quarter}", {}).get(key))
        ttm = value + prev_annual - prev_ytd if None not in (prev_annual, prev_ytd) else None
    return q, ttm


def _annual_growth(endpoint, years, periods):
    if len(years) < 2:
        return None
    start, end = years[0], years[-1]
    span = int(end[:4]) - int(start[:4])
    result = dict(start_date=start, end_date=end, years=span, observed_years=len(years))
    for field, unit in _REPORTS[endpoint].items():
        if unit not in ("元", "元/股"):
            continue
        a, b = decimal(periods[start].get(field)), decimal(periods[end].get(field))
        result[field + "_cagr_pct"] = (display(100 * ((b/a) ** (decimal(1) / span) - 1))
                                       if a is not None and b is not None and min(a, b) > 0 else None)
    return result


def _percentage(part, whole):
    a, b = decimal(part), decimal(whole)
    return display(100 * a / b) if a is not None and b is not None and b > 0 else None


def _period(endpoint, row, periods):
    day = row["end_date"]
    prior = periods.get(f"{int(day[:4]) - 1:04d}{day[4:]}", {})
    item = dict(end_date=day, **_publication(row))
    for key in _REPORTS[endpoint]:
        current, base = number(row.get(key)), number(prior.get(key))
        if current is None and key not in row:
            continue
        item[key] = current
        if _REPORTS[endpoint][key] == "%":
            item[key + "_delta_pp"] = delta(base, current)
        elif _REPORTS[endpoint][key] in ("次", "倍"):
            item[key + "_delta"] = delta(base, current)
        else:
            item[key + "_yoy_pct"] = growth(base, current)
        if endpoint in {"income", "cashflow"} and _REPORTS[endpoint][key] == "元":
            q, ttm = _flow(row, periods, key)
            item[key + "_single_quarter"], item[key + "_ttm"] = display(q), display(ttm)
            if prior:
                prior_q, prior_ttm = _flow(prior, periods, key)
                item[key + "_single_quarter_yoy_pct"] = growth(prior_q, q)
                item[key + "_ttm_yoy_pct"] = growth(prior_ttm, ttm)
    if endpoint == "balancesheet":
        item["debt_assets_pct"] = _percentage(row.get("total_liab"), row.get("total_assets"))
    elif endpoint == "income":
        item["net_profit_margin_pct"] = _percentage(row.get("n_income"), row.get("revenue"))
        item["gross_margin_pct"] = (_percentage(delta(row.get("oper_cost"), row.get("revenue")),
                                               row.get("revenue")) if row.get("comp_type") == "1" else None)
        item["rd_ratio_pct"] = _percentage(row.get("rd_exp"), row.get("revenue"))
    elif endpoint == "cashflow":
        item["cash_conversion_pct"] = _percentage(row.get("n_cashflow_act"), row.get("net_profit"))
        item["cash_after_capex"] = delta(row.get("c_pay_acq_const_fiolta"), row.get("n_cashflow_act"))
        item["single_cash_conversion_pct"] = _percentage(item.get("n_cashflow_act_single_quarter"),
                                                         item.get("net_profit_single_quarter"))
    return item


def analyze_reports(endpoint, rows, symbol, screen, max_years):
    units = _REPORTS[endpoint]
    field = screen["field"] if screen else next(iter(units))
    notes = ["按报告期归属，公告日与报告期分开。采用本次快照所选版本，可能含修订，不能证明历史当时可见。",
             "revision_count 是同一期另见的不同记录数。零仅表示本次未见其他版本，不证明未修订。update_flag 不是修订日期。",
             "利润和现金流为年初至报告期末累计，资产负债为期末值，不跨期累加。"]
    result = dict(count=len(rows), date_field="end_date", field=field, unit=units[field],
                  valid_count=sum(number(r.get(field)) is not None for r in rows), notes=notes,
                  field_coverage=field_coverage(rows, units))
    if symbol == "ALL":
        notes.append("仅对该报告期实际返回且所选指标有效的股票筛选。上下限含边界，同值按代码排序，不证明全市场齐备。")
        if rows and rows[0].get("excluded_nonstandard_rows"):
            notes.append(f"另有 {rows[0]['excluded_nonstandard_rows']} 行非标准证券代码，未纳入排名。")
        if rows and rows[0].get("excluded_ambiguous_companies"):
            result["excluded_ambiguous_companies"] = rows[0]["excluded_ambiguous_companies"]
            notes.append(f"另有 {result['excluded_ambiguous_companies']} 家证券因同日同标记的修订记录冲突而排除。")
        return {**result, **_ranking(rows, field, screen or {})}
    periods = {r["end_date"]: r for r in rows}
    if len(periods) != len(rows):
        raise ValueError("duplicate reporting periods")
    years = sorted(day for day in periods if day.endswith("1231"))
    notes.append("annual 仅列年报，latest 为最新报告期。同比只比较上年同一期，百分比指标取百分点差，"
                 "金额和每股指标在基数为正时算增长率。缺值不插补。")
    annual = [_period(endpoint, periods[d], periods) for d in years[-max_years:]]
    notes.append("annual_comparisons 逐项列出末份年报高于、低于、等于哪些年报。比较须逐年核对，不可把不同方向合并。同比由系统计算。")
    notes.append("annual_growth 仅以首末两个正值年报和相隔年数计算复合年增长率。"
                 "金额单季取本期累计减年内上季累计，一季度直接取值。TTM 取本期累计加上年全年减上年同期。"
                 "缺必要输入不推算，不对比率和每股值作累计差分。")
    selected = [_period(endpoint, periods[d], periods) for d in sorted(periods)[-12:]]
    result["financial_tables"] = report_tables(endpoint, selected)
    result["formula_version"] = "finance.v2"
    notes.append("附表展示最近十二个报告期。金融企业与一般企业报表口径不同，缺失或不适用的字段不作零值。")
    return dict(**result, units=units, annual_growth=_annual_growth(endpoint, years, periods),
                annual=annual, annual_comparisons=_annual_comparisons(endpoint, annual),
                annual_truncated=len(years) > max_years,
                latest=_period(endpoint, periods[max(periods)], periods) if rows else None)


def _annual_comparisons(endpoint, annual):
    """Compare the last displayed year with each available earlier annual value."""
    if len(annual) < 2:
        return {}
    result = {}
    for field in _TRENDS[endpoint]:
        latest = annual[-1].get(field)
        if latest is None:
            continue
        comparisons = {"higher_than": [], "lower_than": [], "equal_to": []}
        for row in annual[:-1]:
            prior = row.get(field)
            if prior is None:
                continue
            key = "higher_than" if latest > prior else "lower_than" if latest < prior else "equal_to"
            comparisons[key].append(row["end_date"])
        result[field] = {"end_date": annual[-1]["end_date"], **comparisons}
    return result


def bind_report_lifecycle(rows, master, period):
    """Filter the sealed report period, without assuming current listing equals former eligibility."""
    from collections import Counter
    from datetime import datetime
    from .market_readiness import _hash

    lookup = {item["symbol"]: item for item in master}
    versions = {item["snapshot_id"] for item in master}
    if len(lookup) != len(master) or len(versions) != 1:
        raise ValueError("one verified security master snapshot required")
    def reason(item):
        listed, removed = item.get("list_date"), item.get("delist_date")
        status = item.get("list_status")
        try:
            valid = (status in {"L", "P", "D"} and (status == "D") == bool(removed)
                     and all(datetime.strptime(day, "%Y%m%d").strftime("%Y%m%d") == day
                             for day in ([listed, removed] if removed else [listed]))
                     and (not removed or listed < removed))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            return "unverified"
        if listed > period:
            return "not_yet_listed"
        if removed and removed <= period:
            return "delisted"
        return None

    eligibility = {code: reason(item) for code, item in lookup.items()}
    eligible = {code for code, issue in eligibility.items() if issue is None}
    kept, excluded = [], Counter()
    for row in rows:
        if row["end_date"] != period:
            raise ValueError("market screen must match requested report date")
        code = row["symbol"]
        issue = eligibility.get(code, "unverified")
        if issue:
            excluded[issue] += 1
        else:
            item = lookup[code]
            kept.append(dict(row, list_date=item["list_date"], delist_date=item.get("delist_date")))
    unmatched = eligible.difference(row["symbol"] for row in kept)
    return kept, dict(lifecycle_policy="v1", lifecycle_source_version=_hash(master[0]["snapshot_id"]),
                      raw_report_count=len(rows), lifecycle_exclusions=dict(excluded),
                      eligible_master_count=len(eligible), unmatched_master_count=len(unmatched))
