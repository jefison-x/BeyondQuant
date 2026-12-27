"""Closed, pure two-input operations over already authorized, verified internal snapshots."""
import re
from datetime import date
from math import isfinite
from statistics import StatisticsError, correlation, stdev

from .quant_metrics import decimal, delta, display, latest_disclosures, compare_holdings
from .series_analysis import _FIELDS, _PRICE

_MACRO = {"cn_cpi", "cn_ppi", "cn_pmi", "cn_gdp", "nbs_gdp", "cn_m", "sf_month"}
_GDP = {"nbs_gdp", "cn_gdp"}
_MEASURES = {key: _FIELDS[key][:2] for key in _PRICE | {"cn_cpi", "cn_ppi", "cn_pmi"}}
_MEASURES.update(cn_m=("month", "m2_yoy"), sf_month=("month", "inc_month"),
                 cn_gdp=("quarter", "single_quarter_yoy_pct"), nbs_gdp=("quarter", "single_quarter_yoy_pct"))
_VALUATION = {"daily_basic", "index_dailybasic"}
_VERSION = re.compile("[0-9a-f]{64}")
_KEYS = ("endpoint", "symbol", "start_date", "end_date", "data_version")


class _Incomparable(ValueError):
    pass


def _receipt(source):
    return {key: source.get(key) for key in _KEYS}


def _require(ok, reason):
    if not ok:
        raise _Incomparable(reason)


def _check(left, right):
    for source in (left, right):
        _require(source.get("state") == "ready" and _VERSION.fullmatch(str(source.get("data_version"))),
                 "verified_versions_required")
        _require(source.get("offset", 0) == 0 and source.get("next_offset") is None and source.get("rows")
                 and source.get("total_rows") == len(source["rows"]), "full_snapshot_required")
        if source["endpoint"] != "fund_portfolio":
            _require(source["integrity"]["status"] == "complete", "incomplete_time_coverage")
        _require(source["symbol"] != "ALL", "single_symbol_required")
    _require((left["start_date"], left["end_date"]) == (right["start_date"], right["end_date"]),
             "different_requested_intervals")


def _observations(source):
    ep = source["endpoint"]
    time, field = _MEASURES[ep]
    rows = source["rows"]
    if ep == "nbs_gdp":
        _require(len({r["version"] for r in rows}) == 1, "different_gdp_editions")
    if ep == "cn_gdp":
        # Generic provider YoY has ambiguous cumulative/single-quarter semantics.
        # Take values exclusively from the snapshot's pinned, official analysis.
        metadata = source.get("analysis", {}).get("macro", {})
        official = metadata.get("rows", [])
        _require(metadata.get("official") and [r["quarter"] for r in official] == [r["quarter"] for r in rows],
                 "official_quarterly_gdp_required")
        rows = official
    values = {}
    for row in rows:
        day = row[time]
        if time == "quarter":
            _require(re.fullmatch(r"[0-9]{4}Q[1-4]", day), "invalid_quarter")
        elif time == "month":
            _require(re.fullmatch(r"[0-9]{4}(0[1-9]|1[0-2])", day), "invalid_month")
        else:
            date.fromisoformat(day)
        value = decimal(row.get(field))
        _require(value is not None and (ep not in _PRICE or value > 0), "missing_measurement")
        if ep == "cn_pmi":
            _require(0 <= value <= 100, "invalid_pmi")
        _require(day not in values, "duplicate_period")
        values[day] = value
    _require(list(values) == sorted(values), "unordered_history")
    return values


def _changes(points):
    days = list(points)
    return {b: points[b] / points[a] - 1 for a, b in zip(days, days[1:])}


def _period_values(source, quarterly):
    """Align by statistical period, never by an unverified release date."""
    ep = source["endpoint"]
    values = _observations(source)
    aligned = {}
    for key, value in values.items():
        if ep in _GDP:
            period = key
        elif quarterly:
            month = int(key[4:6])
            if month % 3:
                continue
            period = f"{key[:4]}Q{month // 3}"
        else:
            period = key[:6]
        # For a complete daily series this retains the last observed session.
        aligned[period] = value
    if ep in _PRICE:
        return _changes(aligned)
    return aligned


def _corr(x, y):
    if len(x) < 3:
        return None
    try:
        r = correlation(x, y)
    except (StatisticsError, OverflowError, ZeroDivisionError):
        return None
    return round(r, 6) if isfinite(r) else None


def _lag_stats(a, b, max_lag):
    common = sorted(a.keys() & b.keys())
    _require(common, "no_overlapping_periods")
    x, y = [float(a[k]) for k in common], [float(b[k]) for k in common]
    lags = []
    for lag in range(-min(max_lag, len(x) - 1), min(max_lag, len(x) - 1) + 1):
        if lag == 0:
            continue
        left, right = (x[:-lag], y[lag:]) if lag > 0 else (x[-lag:], y[:lag])
        lags.append(dict(lag=lag, pairs=len(left), correlation=_corr(left, right)))
    return dict(first_period=common[0], last_period=common[-1], pairs=len(common),
                correlation=_corr(x, y), lag_correlations=lags,
                unmatched_left=len(a) - len(common), unmatched_right=len(b) - len(common),
                lag_note="Pearson 相关，正滞后表示左侧领先右侧。少于三对或零方差不计算，不表示因果或预测能力。")


def _macro(left, right, lag):
    pair = {left["endpoint"], right["endpoint"]}
    quarterly = bool(_GDP & pair)
    a, b = (_period_values(source, quarterly) for source in (left, right))
    for values in (a, b):
        ids = [(int(day[:4]) * 4 + int(day[-1])) if quarterly else
               (int(day[:4]) * 12 + int(day[4:6])) for day in values]
        _require(all(j == i + 1 for i, j in zip(ids, ids[1:])), "nonconsecutive_periods")
    result = _lag_stats(a, b, lag)
    result.update(frequency="quarter" if quarterly else "month",
                  basis=("以统计期对齐。" + ("月度转季度取季末月。" if quarterly else "")
                         + ("基金净值取期末单位净值简单收益。" if "fund_nav" in pair else "")
                         + ("价格取期末收盘简单收益。" if pair & (_PRICE - {"fund_nav"}) else "")
                         + "非历史可见或可交易证明。"),
                  left_field=_MEASURES[left["endpoint"]][1], right_field=_MEASURES[right["endpoint"]][1])
    if quarterly:
        result["gdp_basis"] = "GDP 仅用同版国家统计局单季实际同比，不用供应商原始读数推算单季。"
        editions = [s["analysis"]["macro"]["official"]["version"] if s["endpoint"] == "cn_gdp"
                    else s["rows"][0]["version"] for s in (left, right) if s["endpoint"] in _GDP]
        _require(len(set(editions)) == 1, "different_gdp_editions")
        result["gdp_edition"] = editions[0]
    if pair == {"cn_cpi", "cn_ppi"}:
        _require(a.keys() == b.keys(), "different_price_index_periods")
        cpi, ppi = (a, b) if left["endpoint"] == "cn_cpi" else (b, a)
        spread = [{"month": day, "cpi_yoy": display(cpi[day]), "ppi_yoy": display(ppi[day]),
                   "cpi_minus_ppi_pp": delta(ppi[day], cpi[day])} for day in cpi]
        result.update(spread=spread[-40:], spread_truncated=len(spread) > 40,
                      first_spread=spread[0], latest_spread=spread[-1],
                      spread_change_pp=delta(spread[0]["cpi_minus_ppi_pp"], spread[-1]["cpi_minus_ppi_pp"])
                      if len(spread) > 1 else None)
    return result


def _prices(left, right, lag):
    _require((left["endpoint"] == "fund_nav") == (right["endpoint"] == "fund_nav"), "different_return_bases")
    a, b = _observations(left), _observations(right)
    _require(a.keys() == b.keys() and len(a) > 1, "different_or_insufficient_sessions")
    a_returns, b_returns = _changes(a), _changes(b)
    result = _lag_stats(a_returns, b_returns, lag)
    first, last = next(iter(a)), next(reversed(a))
    left_return, right_return = [100 * (v[last] / v[first] - 1) for v in (a, b)]
    active = [float(x - y) for x, y in zip(a_returns.values(), b_returns.values(), strict=True)]
    result.update(base_date=first, end_date=last, frequency="observation",
                  basis="单位净值" if left["endpoint"] == "fund_nav" else "未复权收盘点位或价格，不含分红再投资。",
                  left_return_pct=display(left_return), right_return_pct=display(right_return),
                  excess_return_pp=display(left_return - right_return),
                  relative_return_pct=display(100 * (a[last] * b[first] / (a[first] * b[last]) - 1)),
                  observed_tracking_error_pct=display(decimal(stdev(active)) * 100) if len(active) > 1 else None)
    return result


def _financial(left, right):
    _require(left["symbol"] == right["symbol"], "different_issuers")
    income, cash = (left, right) if left["endpoint"] == "income" else (right, left)
    pm, cm = [{r["end_date"]: decimal(r.get(field)) for r in source["rows"]}
              for source, field in [(income, "n_income"), (cash, "n_cashflow_act")]]
    _require(pm.keys() == cm.keys() and len(pm) == len(income["rows"]) == len(cash["rows"]),
             "different_or_duplicate_report_periods")
    comparisons = []
    for period in sorted(pm):
        p, c = pm[period], cm[period]
        comparisons.append(dict(end_date=period, net_income_cny=display(p), operating_cash_cny=display(c),
                                cash_to_profit=display(c / p) if c is not None and p is not None and p > 0 else None))
    return dict(periods=comparisons[-12:], truncated=len(comparisons) > 12,
                basis="同一股票同报告期累计经营现金流净额除以合并净利润，利润非正或缺值不算。快照可能含修订。")


def _compare(left, right, lag):
    _check(left, right)
    pair = {left["endpoint"], right["endpoint"]}
    if pair == {"fund_portfolio"}:
        a, b = [list(latest_disclosures(source["rows"]))[-1] for source in (left, right)]
        _require(a[0] == b[0], "different_disclosure_periods")
        result = compare_holdings(a, b)
        result["note"] = "previous 表示左基金，latest 表示右基金。按同一报告期各自最近公告比较披露代码，非完整持仓。权重按股票市值计算，差值右减左。"
        return result
    if pair == {"income", "cashflow"}:
        return _financial(left, right)
    if pair & _MACRO and pair <= _MACRO | _PRICE:
        return _macro(left, right, lag)
    _require(pair <= _PRICE or pair <= _VALUATION, "unsupported_comparison")
    dates = left["integrity"].get("dates_sha256")
    _require(dates and dates == right["integrity"].get("dates_sha256"), "different_session_hashes")
    if pair <= _PRICE:
        return _prices(left, right, lag)
    _require([r["trade_date"] for r in left["rows"]] == [r["trade_date"] for r in right["rows"]],
             "different_sessions")
    a, b = left["rows"][-1], right["rows"][-1]
    def percentiles(source):
        return source.get("analysis", {}).get("valuation", {})
    return dict(date=a["trade_date"], basis="当日正倍数，左减右，不以前值填补。",
                percentile_difference_pp={key: delta(percentiles(right).get(key, {}).get("percentile_pct"),
                                                       percentiles(left).get(key, {}).get("percentile_pct"))
                                          for key in ("pe", "pe_ttm", "pb")},
                difference={key: delta(b[key], a[key]) if (decimal(b.get(key)) or 0) > 0
                            and (decimal(a.get(key)) or 0) > 0 else None for key in ("pe", "pe_ttm", "pb")})


def _registered_pair(left, right, lag):
    """Strictly compare fields already projected by two version-bound reads."""
    from .macro_dataset import DATASETS, rate_fields, rounded
    _require((left["start_date"], left["end_date"]) == (right["start_date"], right["end_date"]),
             "different_requested_intervals")
    missing = {}
    def vector(s):
        ep = s["endpoint"]
        _require(s["state"] == "ready" and _VERSION.fullmatch(s["data_version"]) and
                 not s.get("offset") and not s.get("next_offset") and len(s["rows"]) == s["total_rows"]
                 and s["rows"], "full_snapshot_required")
        if ep in _PRICE:
            _require(s["integrity"]["status"] == "complete", "incomplete_time_coverage")
            return "price", _MEASURES[ep][1], _observations(s)
        _require(ep in DATASETS and ep not in ("cn_schedule","eco_cal","cn_gdp"), "unsupported_comparison")
        field = s.get("metric") or _MEASURES.get(ep, (None,None))[1]
        _require(field and field in s["fields"], "select_metric")
        periods = {"quarter":"quarter","month":"month"}
        freq = periods.get(DATASETS[ep].key, "day")
        if freq != "day":
            _require(s["integrity"]["status"] == "complete", "incomplete_time_coverage")
        if ep == "cn_m" and field.startswith("m1"):
            _require(not (s["start_date"] < "20250101" <= s["end_date"]), "definition_changed")
        if ep == "shibor_lpr":
            _require(not (s["start_date"] < "20190820" <= s["end_date"]), "definition_changed")
        if ep == "us_unemployment":
            _require(field != "initial_claims", "weekly_frequency_not_aligned")
            freq = "month"
        values = {}
        missing[id(s)] = 0
        for r in s["rows"]:
            day = r["period_end"]
            if r.get(field) is None and s["integrity"]["status"] == "observed_only":
                missing[id(s)] += 1
                continue
            v = decimal(r.get(field))
            _require(v is not None and s["start_date"] <= day <= s["end_date"] and day not in values,
                     "missing_measurement")
            if ep == "us_unemployment":
                from .macro_dataset import period_end
                day = period_end("month", day[:6])
                _require(day <= s["end_date"] and day not in values, "incomplete_statistical_month")
            values[day] = v
        return freq,field,values

    period,lfield,a = vector(left)
    other,rfield,b = vector(right)
    _require(period == other or "price" in (period,other), "different_frequencies")
    freq = other if period == "price" else period
    if "price" in (period,other):
        def returns(values):
            if freq == "day":
                return _changes(values)
            keys = sorted(set(a if other == "price" else b))
            step = 3 if freq == "quarter" else 1
            prices = {}
            for day,value in values.items():
                month = int(day[4:6])
                end = f"{day[:4]}{((month-1)//step+1)*step:02}"
                prices[end] = value
            months = sorted(int(k[:4]) * 12 + int(k[4:]) for k in prices)
            _require(all(y - x == step for x, y in zip(months, months[1:])), "incomplete_time_coverage")
            changes = _changes(prices)
            return {k:changes[k[:6]] for k in keys if k[:6] in changes}
        if period == "price":
            a = returns(a)
        else:
            b = returns(b)
    days = sorted(a.keys() & b.keys())
    _require(days, "no_overlapping_periods")
    # Lags index the ordered pairs, never mislabel gaps as elapsed calendar days.
    stats = _lag_stats({d:a[d] for d in days}, {d:b[d] for d in days}, lag)
    stats.update(missing_left=missing.get(id(left),0),missing_right=missing.get(id(right),0))
    stats.update(frequency=freq, left_field=lfield, right_field=rfield,
                 unmatched_left=len(a)-len(days), unmatched_right=len(b)-len(days),
                 basis="按共同观测期配对，滞后按配对序号，不代表自然日。行情取期末简单收益，非历史可见性证明。"
                 if "price" in (period,other) else "按共同观测期配对，滞后按配对序号，不代表自然日。")
    lep,rep = left["endpoint"],right["endpoint"]
    stats.update(left_label=left.get("fields",{}).get(lfield,lfield),
                 right_label=right.get("fields",{}).get(rfield,rfield))
    unit = None
    if lep in DATASETS and rep in DATASETS and lfield in rate_fields(lep) and rfield in rate_fields(rep):
        unit = "基点"
    elif lep == rep == "cn_pmi":
        unit = "指数点"
    elif lep in ("cn_cpi","cn_ppi","cn_m") and rep in ("cn_cpi","cn_ppi","cn_m") and (
            lfield.endswith("_yoy") and rfield.endswith("_yoy") or
            lfield.endswith("_mom") and rfield.endswith("_mom")):
        unit = "百分点"
    if unit:
        spread = [rounded((a[k]-b[k])*(100 if unit=="基点" else 1)) for k in days]
        if lep.startswith("repo_") and rep.startswith("repo_") and lfield == rfield == "weight":
            # A month end is the last common observation, never a claim about the trading calendar.
            from calendar import monthrange
            end = date.fromisoformat(left["end_date"])
            full = {d[:6] for d in days if d[:6] < left["end_date"][:6]
                    or end.day == monthrange(end.year, end.month)[1]}
            last = {d[:6]:d for d in days if d[:6] in full}
            buckets = {"quarter_end": [], "month_end": [], "other": []}
            for d in days:
                if d[:6] in full:
                    key = ("quarter_end" if int(d[4:6]) % 3 == 0 else "month_end") if last[d[:6]] == d else "other"
                    buckets[key].append((a[d]-b[d])*100)
            stats["funding_groups"] = {k:dict(count=len(v), mean_bp=rounded(sum(v)/len(v)))
                                       for k,v in buckets.items() if v}
        stats.update(latest_difference=spread[-1],difference_unit=unit,
                     difference_min=min(spread),difference_max=max(spread))
    return stats


def compare_observations(left, right, *, max_lag=3):
    """Inputs must come from the server-side comparison_input, never user-provided values."""
    if type(max_lag) is not int or not 0 <= max_lag <= 12:
        raise ValueError("max_lag must be an integer from 0 to 12")
    result = dict(left=_receipt(left), right=_receipt(right), point_in_time_verified=False)
    try:
        from .series_history import FINANCE, FINANCE_SCHEMA
        if (left["endpoint"] in FINANCE or right["endpoint"] in FINANCE) and (
                "formula_version" in left or "formula_version" in right):
            from .financial_analysis import compare_financial
            _require(all(side.get("formula_version") == FINANCE_SCHEMA for side in (left, right)),
                     "financial_schema_mismatch")
            comparison = compare_financial(left, right)
        else:
            comparison = (_registered_pair if left.get("metric") or right.get("metric") else _compare)(left, right, max_lag)
        return dict(**result, state="ready", comparison=comparison)
    except _Incomparable as exc:
        return dict(**result, state="incomparable", reason=str(exc))
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return dict(**result, state="incomparable", reason="invalid_inputs")


compare_series = compare_observations
