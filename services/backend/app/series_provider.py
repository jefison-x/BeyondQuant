"""Bounded Tushare research series. No live endpoint selection outside this registry."""
from __future__ import annotations

from calendar import monthrange
from dataclasses import asdict, replace
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .flow_provider import FLOW_DAYS, FLOW_FIELDS, fetch_flow, validate_flow
from .stock_provider import (
    DAILY_DAYS, EVIDENCE_FIELDS, FINANCIAL_FIELDS, INDICATOR_PERIODS, STOCK_CODE, STOCK_FIELDS, TRADE_FIELDS, fetch_stock,
)


MACRO_FIELDS = {
    "cn_gdp": ("quarter", "gdp", "gdp_yoy"),
    "cn_cpi": ("month", "nt_yoy", "nt_mom"),
    "cn_ppi": ("month", "ppi_yoy", "ppi_mom"),
    "cn_pmi": ("month", "pmi010000"),
}
# Each request is bounded well below the daily API caps. For period holdings
# and symbol-wide dividends an exact cap is ambiguous, so refuse the snapshot.
_SECURITY = {
    "fund_nav": (dp.FUND_NAV_FIELDS, dp.FundNavRow, "nav_date", dp.MAX_FUND_NAV_ROWS),
    "fund_daily": (dp.FUND_DAILY_FIELDS, dp.FundDailyBar, "trade_date", dp.MAX_FUND_DAILY_ROWS),
    "fund_share": (dp.FUND_SHARE_FIELDS, dp.FundShareRow, "trade_date", dp.MAX_FUND_SHARE_ROWS),
    "fund_portfolio": (dp.FUND_PORTFOLIO_FIELDS, dp.FundPortfolioRow, "end_date", dp.MAX_FUND_PORTFOLIO_ROWS),
    "fund_div": (dp.FUND_DIV_FIELDS, dp.FundDivRow, "ann_date", dp.MAX_FUND_DIV_ROWS),
    "fund_adj": (dp.ADJUSTMENT_FACTOR_FIELDS, dp.FundAdjRow, "trade_date", dp.MAX_FUND_ADJ_ROWS),
    "index_daily": (dp.INDEX_DAILY_FIELDS, dp.IndexDailyBar, "trade_date", dp.MAX_INDEX_DAILY_ROWS),
    "index_dailybasic": (dp.INDEX_DAILY_BASIC_FIELDS, dp.IndexDailyBasic, "trade_date",
                         dp.MAX_INDEX_DAILY_BASIC_ROWS),
}
SERIES_FIELDS = {**MACRO_FIELDS, **FLOW_FIELDS, **STOCK_FIELDS, **{key: spec[0] for key, spec in _SECURITY.items()}}
# Daily readouts join the companion adj_factor response on symbol and date.
SERIES_FIELDS["daily"] = (*TRADE_FIELDS["daily"], "adj_factor")


def period_ends(start: str, end: str, quarterly: bool) -> dict[str, str]:
    # Keys identify periods, not publication dates. Include only completed
    # month/quarter ends inside the caller's exact inclusive date bounds.
    result = {}
    for year in range(int(start[:4]), int(end[:4]) + 1):
        for month in range(1, 13):
            if quarterly and month % 3:
                continue
            day = f"{year:04}{month:02}{monthrange(year, month)[1]:02}"
            if start <= day <= end:
                result[f"{year:04}Q{month // 3}" if quarterly else day[:6]] = day
    return result


def _security_rows(endpoint, symbol, start, end, fields, rows):
    contract, parser, date_field, _ = _SECURITY[endpoint]
    actual = {}
    for raw in rows:
        item = parser.from_row(fields, raw)
        day = getattr(item, date_field)
        if item.ts_code != symbol:
            raise dp.ProviderProtocolError("series identity mismatch")
        if not start <= day <= end:
            if endpoint == "fund_div":
                # Tushare only reliably filters this endpoint by symbol.
                continue
            raise dp.ProviderProtocolError("series date outside requested interval")
        row = asdict(item) if endpoint == "index_daily" else item.as_dict()
        if endpoint == "fund_share":
            row["fd_share"] = row.pop("share_ten_thousand")
        if endpoint in ("fund_nav", "fund_daily"):
            extra = tuple(key for key in contract if key not in row)
            row.update(dp._finite_values(dict(zip(fields, raw, strict=True)), extra))
            if any(row[key] is not None and row[key] < 0 for key in (
                ("unit_nav", "accum_nav", "adj_nav") if endpoint == "fund_nav"
                else ("open", "close", "high", "low", "vol", "amount")
            )):
                raise dp.ProviderProtocolError("invalid fund research value")
        if not any(type(value) in (int, float) for value in row.values()):
            raise dp.ProviderProtocolError("missing research measurements")
        key = (day, row.get("ann_date"), row.get("symbol")) if endpoint == "fund_portfolio" else (day,)
        if key in actual:
            # The dividend endpoint may omit ancillary dates on one copy of
            # the same announcement. Never merge differing economic events.
            prev = actual[key]
            if endpoint == "fund_portfolio" and row == prev:
                continue
            identity = ("record_date", "ex_date", "pay_date", "div_cash")
            if (endpoint != "fund_div" or any(prev[k] != row[k] for k in identity)
                    or any(v is not None and prev[k] not in (None, v) for k, v in row.items())):
                raise dp.ProviderProtocolError("duplicate or conflicting research rows")
            row = {k: prev[k] if v is None else v for k, v in row.items()}
        actual[key] = row
    return [actual[k] for k in sorted(actual)]


def _macro_rows(contract, periods, fields, rows):
    key = contract[0]
    actual = {}
    for raw in rows:
        values = dict(zip(fields, raw, strict=True))
        period = values[key]
        if not isinstance(period, str) or period not in periods or period in actual:
            raise dp.ProviderProtocolError("invalid or duplicate macro period")
        numbers = dp._finite_values(values, contract[1:])
        if all(value is None for value in numbers.values()):
            raise dp.ProviderProtocolError("missing macro measurements")
        actual[period] = {key: period, **numbers}
    return [actual[k] for k in sorted(actual)]


def validate_dates(start_date: str, end_date: str) -> None:
    start, end = (datetime.strptime(day, "%Y%m%d").date() for day in (start_date, end_date))
    if start > end:
        raise ValueError("invalid series date range")
    if end >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("series requires a bounded historical date interval")


def validate_history(endpoint: str, symbol: str, start_date: str, end_date: str) -> None:
    """Validate the same scope at admission and immediately before provider I/O."""
    if (not isinstance(endpoint, str) or endpoint not in SERIES_FIELDS or not isinstance(symbol, str)
            or not all(isinstance(day, str) and re.fullmatch("[0-9]{8}", day) for day in (start_date, end_date))):
        raise ValueError("invalid research series request")
    validate_dates(start_date, end_date)
    macro = endpoint in MACRO_FIELDS
    if endpoint in FLOW_FIELDS:
        validate_flow(endpoint, symbol)
        return
    if endpoint in STOCK_FIELDS:
        if not STOCK_CODE.fullmatch(symbol) and not (symbol == "ALL" and endpoint in FINANCIAL_FIELDS):
            raise ValueError("invalid stock series symbol")
        if endpoint in FINANCIAL_FIELDS or endpoint in EVIDENCE_FIELDS:
            periods = period_ends(start_date, end_date, True)
            if not periods or (symbol == "ALL" and len(periods) != 1):
                raise ValueError("stock reports require quarter ends, exactly one for market screens")
        return
    if macro:
        if symbol != endpoint[3:].upper():
            raise ValueError("incorrect macro indicator")
    else:
        pattern = (dp._INDEX_SYMBOL_PATTERN if endpoint.startswith("index_") else
                   dp._FUND_SYMBOL_PATTERN if endpoint in ("fund_nav", "fund_portfolio", "fund_div") else dp._LISTED_FUND_SYMBOL_PATTERN)
        if not pattern.fullmatch(symbol):
            raise ValueError("invalid research series symbol")
    if macro or endpoint == "fund_portfolio":
        if not period_ends(start_date, end_date, endpoint in {"cn_gdp", "fund_portfolio"}):
            raise ValueError("series interval does not include a period end")


def validate_series(endpoint: str, symbol: str, start_date: str, end_date: str) -> tuple[dict, dict, int]:
    validate_history(endpoint, symbol, start_date, end_date)
    start, end = (datetime.strptime(day, "%Y%m%d").date() for day in (start_date, end_date))
    macro = endpoint in MACRO_FIELDS
    if endpoint in FLOW_FIELDS:
        if (end - start).days >= FLOW_DAYS:
            raise ValueError("flow segment exceeds day limit")
        return {}, {}, 1000
    if endpoint in TRADE_FIELDS:
        if (end - start).days >= DAILY_DAYS:
            raise ValueError("stock segment exceeds day limit")
        return dict(ts_code=symbol, start_date=start_date, end_date=end_date), {}, 6000
    if endpoint in EVIDENCE_FIELDS:
        periods = period_ends(start_date, end_date, True)
        if len(periods) != 1:
            raise ValueError("one evidence period required")
        key = "end_date" if endpoint == "disclosure_date" else "period"
        return {"ts_code": symbol, key: next(iter(periods.values()))}, periods, 100
    if endpoint in FINANCIAL_FIELDS:
        periods = period_ends(start_date, end_date, True)
        if endpoint == "fina_indicator" and symbol != "ALL":
            if len(periods) > INDICATOR_PERIODS:
                raise ValueError("too many indicator periods")
            return dict(ts_code=symbol, start_date=start_date, end_date=end_date), periods, 100
        # Statements filter start/end by announcement date. Use period instead.
        if len(periods) != 1:
            raise ValueError("one statement period required")
        params = {"period": next(iter(periods.values()))}
        if symbol != "ALL":
            params["ts_code"] = symbol
        if endpoint != "fina_indicator":
            params["report_type"] = "1"
        return params, periods, 1000 if symbol == "ALL" else 100
    if (end - start).days >= (366 if macro else 60):
        raise ValueError("provider segment exceeds its day limit")
    periods = {}
    if macro:
        quarterly = endpoint == "cn_gdp"
        periods = period_ends(start_date, end_date, quarterly)
        suffix = "q" if quarterly else "m"
        params = {"start_" + suffix: min(periods), "end_" + suffix: max(periods)}
        limit = len(periods)
    else:
        params = {"ts_code": symbol}
        if endpoint == "fund_portfolio":
            periods = period_ends(start_date, end_date, True)
            if len(periods) != 1:
                raise ValueError("portfolio interval must include a single report period")
            params["period"] = next(iter(periods.values()))
        elif endpoint != "fund_div":
            params.update(start_date=start_date, end_date=end_date)
        limit = _SECURITY[endpoint][3] - 1
    return params, periods, limit


def fetch_series(provider: dp.TushareProvider, endpoint: str, symbol: str,
                 start_date: str, end_date: str, *, dividend_cache=None) -> list[dict]:
    """One scoped segment (existing provider retry and pacing policy applies)."""
    params, periods, limit = validate_series(endpoint, symbol, start_date, end_date)
    if endpoint in STOCK_FIELDS:
        return fetch_stock(provider, endpoint, symbol, start_date, end_date, params, periods, limit)
    if endpoint in FLOW_FIELDS:
        return fetch_flow(provider, endpoint, symbol, start_date, end_date, cache=dividend_cache)
    contract = SERIES_FIELDS[endpoint]

    @dp._observe_access(endpoint)
    def verified(client):
        # fund_div only supports reliable symbol filtering. Reuse that single
        # bounded response across local windows within the same Worker task.
        cache = dividend_cache if endpoint == "fund_div" else None
        if cache is not None and symbol in cache:
            fields, raw, proof = cache[symbol]
            proof = replace(proof, cache_hit=True)
        else:
            fields, raw, proof = client._fetch_bounded_dataset(endpoint, params, contract, limit)
            if cache is not None:
                cache[symbol] = (fields, raw, proof)
        if raw and (len(fields) != len(contract) or set(fields) != set(contract)
                    or any(len(item) != len(fields) for item in raw)):
            raise dp.ProviderProtocolError("unexpected research series response schema")
        try:
            rows = (_macro_rows(contract, periods, fields, raw) if endpoint in MACRO_FIELDS
                    else _security_rows(endpoint, symbol, start_date, end_date, fields, raw))
        except OverflowError:
            raise dp.ProviderProtocolError("research series number out of bounds") from None
        return rows, replace(proof, row_count=len(rows))

    return verified(provider)[0]
