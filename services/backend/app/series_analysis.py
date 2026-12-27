"""Bounded summaries computed from the entire verified observation set, never a page."""
from datetime import date
from itertools import groupby
from math import expm1, isfinite, log, sqrt
from statistics import mean, stdev

from .quant_metrics import compare_holdings, delta, extrema, field_coverage, growth, latest_disclosures
from .financial_analysis import EVENT_ENDPOINTS, event_analysis
from .stock_analysis import (
    analyze_reports, number as _number, rounded as _rounded, validate_screen, valuation,
)

# The primary series and its unit are explicit. An auxiliary field must not be
# silently substituted for a missing return, NAV or publication.
_FIELDS = {
    "daily": ("trade_date", "close", "元/股", "个股未复权收盘价"),
    "daily_basic": ("trade_date", "pe", "倍", "市盈率"),
    "adj_factor": ("trade_date", "adj_factor", "倍", "个股复权因子，变动不证明拆分"),
    "fund_daily": ("trade_date", "close", "元/份", "未复权收盘价"),
    "index_daily": ("trade_date", "close", "点", "指数收盘点位"),
    "fund_nav": ("nav_date", "unit_nav", "元/份", "单位净值"),
    "fund_share": ("trade_date", "fd_share", "万份", "基金份额，变动不证明资金流向"),
    "fund_adj": ("trade_date", "adj_factor", "倍", "复权因子，变动不单独证明拆分"),
    "fund_portfolio": ("end_date", "distinct_holdings", "只", "各报告期披露的不同证券数量，非完整持仓证明"),
    "fund_div": ("ann_date", "div_cash", "元/份", "按公告日统计每份分红，非到账金额"),
    "index_dailybasic": ("trade_date", "pe", "倍", "市盈率"),
    "cn_gdp": ("quarter", "gdp_yoy", "%", "Tushare gdp_yoy 原值，单季或累计须另核实"),
    "cn_cpi": ("month", "nt_yoy", "%", "全国 CPI 同比"),
    "cn_ppi": ("month", "ppi_yoy", "%", "全国 PPI 同比"),
    "cn_pmi": ("month", "pmi010000", "指数点", "制造业 PMI"),
}
_PRICE = {"daily", "fund_daily", "index_daily", "fund_nav"}
_POSITIVE = _PRICE | {"daily_basic", "adj_factor"}
_MAX_YEARS = 12


def _performance(points):
    stats = dict(total_return_pct=None, annualized_return_pct=None, max_drawdown_pct=None,
                 annualized_volatility_pct=None, sharpe_ratio=None)
    stats.update(extrema(points), risk_basis=dict(annualization_periods=252, risk_free_rate_pct=0,
        return_unit="%", drawdown_sign="nonpositive", volatility="annualized_sample", sharpe_unit="ratio"))
    if len(points) < 2:
        return stats
    start, initial = points[0]
    end, final = points[-1]
    elapsed = (date.fromisoformat(end) - date.fromisoformat(start)).days
    stats["total_return_pct"] = growth(initial, final)
    if elapsed >= 365:
        try:
            stats["annualized_return_pct"] = _rounded(100 * expm1((log(final) - log(initial)) * 365.25 / elapsed))
        except OverflowError:
            pass
    peak, peak_day, worst = initial, start, 0.0
    returns = []
    previous = initial
    for day, value in points[1:]:
        if value > peak:
            peak, peak_day = value, day
        drawdown = value / peak - 1
        if drawdown < worst:
            worst = drawdown
            stats.update(drawdown_peak_date=peak_day, drawdown_trough_date=day)
        returns.append(value / previous - 1)
        previous = value
    stats["max_drawdown_pct"] = _rounded(100 * worst)
    if len(returns) >= 2 and all(map(isfinite, returns)):
        sigma = stdev(returns)
        stats["annualized_volatility_pct"] = _rounded(100 * sigma * sqrt(252))
        if sigma > 1e-14:
            stats["sharpe_ratio"] = _rounded(mean(returns) / sigma * sqrt(252))
    return stats


def _annual(endpoint, points, raw_by_date):
    years = []
    prior = None
    for year, group in groupby(points, lambda pair: pair[0][:4]):
        samples = list(group)
        start, end = samples[0], samples[-1]
        item = {"year": year, "count": len(samples), "first_date": start[0], "last_date": end[0],
                "last": end[1], "period": "interior_observations"}
        if endpoint in _PRICE:
            base = prior if prior and int(prior[0][:4]) == int(year) - 1 else start
            block = samples if base == start else [base, *samples]
            metrics = _performance(block)
            item.update(base_date=base[0], base=base[1], change=delta(base[1], end[1]),
                        return_pct=metrics["total_return_pct"], max_drawdown_pct=metrics["max_drawdown_pct"])
        elif endpoint == "cn_gdp":
            item["gdp_cumulative_100m_cny"] = _number(raw_by_date[end[0]].get("gdp"))
        elif endpoint == "fund_div":
            item["sum_cash_per_share"] = _rounded(sum(v for _, v in samples))
        else:
            item["mean"] = _rounded(mean(v for _, v in samples))
        years.append(item)
        prior = end
    if years:
        years[0]["period"] = "first_observed_year"
        years[-1]["period"] = "last_observed_year" if len(years) > 1 else "single_observed_year"
    return years


def _adjusted_prices(ordered, points, result, complete):
    factors = [_number(row.get("adj_factor")) for row in ordered]
    invalid = sum(f is None or f <= 0 for f in factors)
    result.update(invalid_factor_count=invalid, adjusted=None)
    if not points or invalid or len(points) != len(ordered):
        result["notes"].append("收盘价或复权因子缺失或无效，不计算复权收益。")
        return
    prices = [(d, price * (factor / factors[-1])) for (d, price), factor in zip(points, factors, strict=True)]
    if any(not isfinite(v) or v <= 0 for _, v in prices):
        result["notes"].append("复权价格越界，不计算复权收益。")
        return
    years = _annual("daily", prices, {})
    stats = _performance(prices)
    if not complete:
        stats.update(annualized_volatility_pct=None, sharpe_ratio=None)
    result["adjusted"] = dict(label="区间末个观测日前复权", unit="元/股",
                              first={"date": prices[0][0], "value": _rounded(prices[0][1])},
                              last={"date": prices[-1][0], "value": _rounded(prices[-1][1])},
                              annual=years[-_MAX_YEARS:], annual_truncated=len(years) > _MAX_YEARS, **stats)
    result["notes"].append("adjusted 按收盘价乘当日因子除以末日因子计算，不另加分红。")


def analyze_series(endpoint: str, rows: list[dict], *, symbol=None, complete=False, screen=None, official_cutoff=None) -> dict:
    """Describe available observations only. The caller separately checks coverage."""
    validate_screen(endpoint, symbol, screen)
    from .flow_provider import FLOW_FIELDS
    if endpoint in FLOW_FIELDS:
        from .flow_analysis import flow_analysis
        return flow_analysis(endpoint, rows)
    if endpoint in EVENT_ENDPOINTS:
        if symbol == "ALL":
            raise ValueError("single issuer only")
        return event_analysis(endpoint, rows)
    if endpoint in {"fina_indicator", "income", "balancesheet", "cashflow"}:
        return analyze_reports(endpoint, rows, symbol, screen, _MAX_YEARS)
    date_field, field, unit, label = _FIELDS[endpoint]
    ordered = sorted(rows, key=lambda row: row[date_field])
    disclosures = []
    if endpoint == "fund_portfolio":
        disclosures = list(latest_disclosures(ordered))
        ordered = [{date_field: day, field: len({row["symbol"] for row in holdings})}
                   for day, _, holdings in disclosures]
    raw_by_date = {row[date_field]: row for row in ordered}
    if len(raw_by_date) != len(ordered):
        raise ValueError("duplicate observation dates")

    def available(name):
        return any(v is not None and (endpoint != "daily_basic" or v > 0)
                   for v in (_number(row.get(name)) for row in ordered))

    if endpoint in {"daily_basic", "index_dailybasic"} and not available(field):
        for candidate, title in (("pe_ttm", "滚动市盈率"), ("pb", "市净率"), ("turnover_rate", "换手率")):
            if available(candidate):
                field, label = candidate, title
                unit = "%" if field == "turnover_rate" else unit
                break
    points = []
    for day, row in raw_by_date.items():
        value = _number(row.get(field))
        if value is not None and (endpoint not in _POSITIVE or value > 0):
            points.append((day, value))
    notes = ["仅统计返回的有效观测，首末年度可能不完整。统计期或报告期不代表发布日期。"]
    result = dict(count=len(rows), date_field=date_field, field=field, label=label, unit=unit,
                  valid_count=len(points), notes=notes, annual=[], annual_truncated=False)
    coverage_fields = {field}
    if endpoint in {"daily_basic", "index_dailybasic"}:
        coverage_fields.update(("pe", "pb", "pe_ttm"))
        if endpoint == "daily_basic":
            coverage_fields.update(("ps", "ps_ttm"))
    elif endpoint == "daily":
        coverage_fields.add("adj_factor")
    result["field_coverage"] = field_coverage(ordered, sorted(coverage_fields))
    if len(disclosures) >= 2:
        result["disclosure_comparison"] = compare_holdings(*disclosures[-2:])
    if points:
        for key, point in (("first", points[0]), ("last", points[-1]),
                           ("min", min(points, key=lambda p: p[1])), ("max", max(points, key=lambda p: p[1]))):
            result[key] = {"date": point[0], "value": point[1]}
        if len(points) > 1:
            result["change"] = (delta(points[0][1], points[-1][1]) if points[0][0] == ordered[0][date_field]
                                and points[-1][0] == ordered[-1][date_field] else None)
            result["change_unit"] = "百分点" if unit == "%" else unit
        if endpoint not in _PRICE and endpoint not in {"cn_gdp", "fund_div"}:
            result["mean"] = _rounded(mean(value for _, value in points))
    invalid = len(ordered) - len(points)
    if invalid:
        notes.append(f"{invalid} 个观测缺失有效{field}，不插值。")
    if endpoint in _PRICE:
        notes.append("原始价格或单位净值变动，未另计分红或拆分。收益、回撤、波动均为百分比，回撤为非正数。"
                     "满365天按实际天数及365.25天/年复合年化。相邻观测简单收益样本按252期年化，夏普无风险利率为零。"
                     "年度收益以上年末观测为基准，无上年末观测时用年内首个观测。缺值不计算收益或风险。")
        result.update(_performance([] if invalid else points))
        if invalid:
            result["change"] = None
        notes.append("first_to_min_pct、first_to_max_pct 按首个观测为基数，极值同值取最早日期。"
                     "年度回撤按年度收益同一基准日起算。")
        if endpoint == "daily":
            notes.append("原始行情成交量为手、成交额为千元。缺交易日不能据此断定停牌。")
            if not complete:
                result.update(annualized_volatility_pct=None, sharpe_ratio=None)
            _adjusted_prices(ordered, points, result, complete)
    elif endpoint in {"daily_basic", "index_dailybasic"}:
        result.update(valuation=valuation(ordered, index=endpoint == "index_dailybasic"), valuation_date=ordered[-1]["trade_date"] if ordered else None)
        year_ends = []
        for _, group in groupby(ordered, lambda row: row[date_field][:4]):
            last = list(group)[-1]
            year_ends.append({"date": last[date_field], **{k: _number(last.get(k)) for k in ("pe", "pe_ttm", "pb")}})
        result.update(valuation_year_ends=year_ends[-_MAX_YEARS:], annual_truncated=len(year_ends) > _MAX_YEARS)
        notes.append("valuation 单位为倍。年度末值取各年最后观测日。分位与均值仅用正倍数，"
                     "分位为小于等于最后观测值的比例（%）。"
                     "最后交易日缺值或非正值不计算分位，不前推。")
    elif endpoint.startswith("cn_"):
        notes.append("均值为有效观测的算术均值，不代表官方年度值。")
    if not (endpoint in _PRICE and invalid):
        years = _annual(endpoint, points, raw_by_date)
        result.update(annual=years[-_MAX_YEARS:],
                      annual_truncated=result["annual_truncated"] or len(years) > _MAX_YEARS)
    if endpoint.startswith("cn_"):
        from .macro_analysis import enrich_macro
        enrich_macro(endpoint, ordered, result, complete=complete, official_cutoff=official_cutoff)
    return result
