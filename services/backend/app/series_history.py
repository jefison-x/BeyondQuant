"""Historical request planning and coverage checks. Provider caps apply only to segments."""
from datetime import datetime, timedelta

from .flow_provider import FLOW_FIELDS, FLOW_DAYS
from .market_readiness import _hash
from .series_provider import MACRO_FIELDS, period_ends
from .stock_provider import DAILY_DAYS, EVIDENCE_FIELDS, FINANCIAL_FIELDS, INDICATOR_PERIODS, TRADE_FIELDS

FINANCE = frozenset(FINANCIAL_FIELDS) | frozenset(EVIDENCE_FIELDS)
FINANCE_SCHEMA = "finance.v2"
FLOW_SCHEMA = "flow.v1"
FLOW_DAILY = {"moneyflow", "margin", "margin_detail"}
FLOW_EVENTS = frozenset(FLOW_FIELDS) - FLOW_DAILY - {"moneyflow_hsgt"}
SESSION_SERIES = {*FLOW_DAILY, *TRADE_FIELDS, "fund_daily", "fund_adj", "fund_share", "index_daily", "index_dailybasic"}


def windows(start, end, days):
    cursor = datetime.strptime(start, "%Y%m%d").date()
    last = datetime.strptime(end, "%Y%m%d").date()
    while cursor <= last:
        stop = cursor + timedelta(days=min((last-cursor).days, days-1))
        yield cursor.strftime("%Y%m%d"), stop.strftime("%Y%m%d")
        cursor = stop + timedelta(days=1)


def segments(endpoint, start, end):
    if endpoint in FLOW_FIELDS:
        # The two leaderboards require a separate request per trading date.
        yield from windows(start, end, 5 if endpoint in ("top_list", "top_inst") else FLOW_DAYS)
    elif endpoint in TRADE_FIELDS:
        yield from windows(start, end, DAILY_DAYS)
    elif endpoint == "fina_indicator":
        quarters = list(period_ends(start, end, True).values())
        for i in range(0, len(quarters), INDICATOR_PERIODS):
            group = quarters[i:i+INDICATOR_PERIODS]
            yield group[0], group[-1]
    elif endpoint == "fund_portfolio" or endpoint in FINANCE:
        for quarter in period_ends(start, end, True).values():
            yield quarter, quarter
    elif endpoint in MACRO_FIELDS:
        for a, b in windows(start, end, 366):
            if period_ends(a, b, endpoint == "cn_gdp"):
                yield a, b
    else:
        yield from windows(start, end, 60)


def coverage(query, rows, count, sessions=None):
    ep = query["endpoint"]
    start, end = query["start_date"], query["end_date"]
    field = {"fund_portfolio": "end_date", "fund_div": "ann_date", "fund_nav": "nav_date",
             "cn_gdp": "quarter"}.get(ep, "month" if ep in MACRO_FIELDS else "trade_date")
    if ep in FINANCE:
        field = "end_date"
    if ep in FLOW_FIELDS:
        field = "date"
        if any(r["symbol"] != query["symbol"] or not start <= r["date"] <= end for r in rows):
            raise ValueError("flow observation outside authorized scope")
    observed = [row[field] for row in rows]
    days = sorted(set(observed))
    market = ep in FINANCIAL_FIELDS and query.get("symbol") == "ALL"
    if market and len({r["symbol"] for r in rows}) != len(rows):
        raise ValueError("duplicate market screen symbol")
    if observed != sorted(observed) or (len(days) != len(rows) and ep != "fund_portfolio" and ep not in FLOW_EVENTS and not market):
        raise ValueError("overlap or unordered history")
    result = {"status": "observed_only", "segment_count": count, "missing_count": None,
              "dates_sha256": _hash(days), "observed_count": len(days)}
    if ep in FLOW_FIELDS:
        result.update(flow_schema=FLOW_SCHEMA, basis="observed_events" if ep in FLOW_EVENTS else "observed_days")
    if ep in FINANCE:
        result["financial_schema"] = FINANCE_SCHEMA
    if ep in EVIDENCE_FIELDS:
        # A report period without a voluntary disclosure is not a zero observation.
        if not set(days).issubset(period_ends(start, end, True).values()):
            raise ValueError("invalid evidence period")
        result["basis"] = "observed_report_events"
        return result
    if ep == "daily":
        result["missing_factor_count"] = sum(r.get("adj_factor") is None for r in rows)
    if market:
        exclusions = {r.get("excluded_nonstandard_rows", 0) for r in rows}
        ambiguous = {r.get("excluded_ambiguous_companies", 0) for r in rows}
        if len(ambiguous) > 1 or len(exclusions) > 1:
            raise ValueError("inconsistent market screen exclusion count")
        result.update(basis="observed_market_reports", company_count=len(rows),
                      excluded_ambiguous_companies=next(iter(ambiguous), 0),
                      excluded_nonstandard_rows=next(iter(exclusions), 0))
        return result
    if ep in FINANCIAL_FIELDS:
        expected = set(period_ends(start, end, True).values())
        result["basis"] = "report_period_end"
    elif ep in MACRO_FIELDS:
        expected = set(period_ends(start, end, ep == "cn_gdp"))
        result["basis"] = "statistical_period_end"
    elif ep in SESSION_SERIES and sessions is not None:
        expected = set(sessions)
        result["basis"] = "verified_sse_sessions"
    else:
        if ep == "fund_portfolio":
            periods = set(period_ends(start, end, True).values())
            result["missing_count"] = len(periods.difference(days))
            if result["missing_count"]:
                result["status"] = "partial"
        return result
    missing = sorted(expected.difference(days))
    unexpected = sorted(set(days).difference(expected))
    result.update(status="partial" if missing or unexpected else "complete",
                  expected_count=len(expected), missing_count=len(missing), missing_sample=missing[:10],
                  unexpected_count=len(unexpected), unexpected_sample=unexpected[:10])
    return result
