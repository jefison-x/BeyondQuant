"""Isolated ADR-0138 wire-contract tests. No database, token or live network."""
import json

import pytest

from app import data_provider as dp
from app.series_provider import fetch_series


class Wire:
    def __init__(self, rows, *, more=False, code=0):
        self.rows, self.more, self.code = rows, more, code
        self.requests, self.evidence = [], []
        self.provider = dp.TushareProvider(
            dp.TushareConfig(token="fixture", max_retries=0), transport=self,
            access_observer=lambda *evidence: self.evidence.append(evidence),
        )

    def post(self, url, payload, timeout):
        self.requests.append(payload)
        fields = payload["fields"].split(",")[::-1]
        rows = [[row.get(key) for key in fields] for row in self.rows]
        data = {"fields": fields, "items": rows, "has_more": self.more}
        return dp.TransportResponse(200, json.dumps({"code": self.code, "data": data}).encode())


@pytest.mark.parametrize("endpoint,symbol,row", [
    ("fund_daily", "510300.SH", {"trade_date": "20250918", "close": 5.0}),
    ("fund_share", "159919.SZ", {"trade_date": "20250918", "fd_share": 12.2}),
    ("fund_adj", "159919.SZ", {"trade_date": "20250918", "adj_factor": 1.13}),
    ("fund_nav", "000001.OF", {"nav_date": "20250918", "ann_date": "20250919", "unit_nav": 0.9}),
    ("fund_div", "510300.SH", {"ann_date": "20250919", "div_cash": 0.12}),
    ("fund_portfolio", "510300.SH", {"end_date": "20250930", "ann_date": "20251026",
                                    "symbol": "600000.SH", "mkv": 13000, "amount": 1000}),
    ("index_daily", "399006.SZ", {"trade_date": "20250918", "open": 1, "high": 3, "low": 1, "close": 2}),
    ("index_dailybasic", "000001.SH", {"trade_date": "20250918", "pe": 23.4}),
    ("cn_gdp", "GDP", {"quarter": "2025Q3", "gdp": 500.33, "gdp_yoy": 2.0}),
    ("cn_cpi", "CPI", {"month": "202509", "nt_yoy": -0.1, "nt_mom": 0.4}),
    ("cn_ppi", "PPI", {"month": "202509", "ppi_yoy": -0.2, "ppi_mom": 0.1}),
    ("cn_pmi", "PMI", {"month": "202509", "pmi010000": 48.5}),
])
def test_verified_wire_rows(endpoint, symbol, row):
    if not endpoint.startswith("cn_"):
        row = dict(row, ts_code=symbol)
    wire = Wire([row])
    result = fetch_series(wire.provider, endpoint, symbol, "20250901", "20250930")
    assert len(result) == 1 and row.items() <= result[0].items()
    assert wire.evidence == [(endpoint, "observed", 1)]
    assert len(wire.requests) == 1
    params = wire.requests[0]["params"]
    if endpoint == "cn_gdp":
        assert params == {"start_q": "2025Q3", "end_q": "2025Q3"}
    elif endpoint.startswith("cn_"):
        assert params == {"start_m": "202509", "end_m": "202509"}
    elif endpoint == "fund_portfolio":
        assert params == {"ts_code": symbol, "period": "20250930"}
    else:
        assert params["ts_code"] == symbol


def test_empty_denied_and_truncation_are_distinct():
    for options, status, error in [
        ({"more": True}, "unavailable", dp.ProviderProtocolError),
        ({"code": 2002}, "denied", dp.ProviderAuthorizationError),
        ({"code": 429}, "rate_limited", dp.ProviderRateLimited),
    ]:
        wire = Wire([], **options)
        with pytest.raises(error):
            fetch_series(wire.provider, "cn_cpi", "CPI", "20250501", "20250531")
        assert wire.evidence == [("cn_cpi", status, None)]
    wire = Wire([{"ts_code": "159919.SZ", "ann_date": "20250403", "div_cash": 0.2}])
    assert fetch_series(wire.provider, "fund_div", "159919.SZ", "20250501", "20250531") == []
    assert wire.evidence == [("fund_div", "empty", 0)]


@pytest.mark.parametrize("endpoint,symbol,start,end", [
    ("unknown", "CPI", "20250101", "20250131"),
    ("cn_gdp", "CPI", "20250101", "20250331"),
    ("cn_gdp", "GDP", "20240101", "20251231"),
    ("fund_daily", "159919.SZ", "20250101", "20250302"),
    ("fund_daily", "159919.OF", "20250101", "20250130"),
    ("fund_daily", "159919.SZ", "20250130", "20250129"),
    ("fund_daily", "159919.SZ", "20250229", "20250301"),
    ("fund_portfolio", "159919.SZ", "20250101", "20250131"),
])
def test_no_calls_outside_scope(endpoint, symbol, start, end):
    wire = Wire([])
    with pytest.raises(ValueError):
        fetch_series(wire.provider, endpoint, symbol, start, end)
    assert not wire.requests and not wire.evidence


@pytest.mark.parametrize("rows", [
    [{"month": "202512", "pmi010000": 50}],
    [{"month": "202502", "pmi010000": float("nan")}],
    [{"month": "202502", "pmi010000": True}],
    [{"month": "202502", "pmi010000": 48}] * 2,
])
def test_unverified_periods_rejected(rows):
    wire = Wire(rows)
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "cn_pmi", "PMI", "20250101", "20250331")
    assert wire.evidence == [("cn_pmi", "unavailable", None)]


def test_unrelated_fund_and_suspected_truncation_fail_closed():
    for rows in [[{"ts_code": "159919.SZ", "ann_date": "20250110"}], [{}] * dp.MAX_FUND_DIV_ROWS]:
        wire = Wire(rows)
        with pytest.raises(dp.ProviderProtocolError):
            fetch_series(wire.provider, "fund_div", "510300.SH", "20250101", "20250131")
        assert wire.evidence == [("fund_div", "unavailable", None)]


@pytest.mark.parametrize("endpoint,symbol,day", [
    ("fund_daily", "159915.SZ", "trade_date"),
    ("fund_nav", "110011.OF", "nav_date"),
    ("index_dailybasic", "000300.SH", "trade_date"),
])
def test_missing_measurements_cannot_trigger_continuation(endpoint, symbol, day):
    wire = Wire([{"ts_code": symbol, day: "20250918", "ann_date": "20250919"}])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, endpoint, symbol, "20250901", "20250930")
    assert wire.evidence == [(endpoint, "unavailable", None)]


def test_dividend_auxiliary_dates_merge_without_double_counting():
    event = dict(ts_code="510050.SH", ann_date="20241125", div_cash=0.055, ex_date="20241202")
    wire = Wire([event, {**event, "net_ex_date": "20241202"}])
    result = fetch_series(wire.provider, "fund_div", "510050.SH", "20241101", "20241130")
    assert len(result) == 1 and result[0]["net_ex_date"] == "20241202"
    for change in ({"div_cash": 0.35}, {"ex_date": "20241203"}):
        with pytest.raises(dp.ProviderProtocolError):
            fetch_series(Wire([event, {**event, **change}]).provider, "fund_div", "510050.SH",
                         "20241101", "20241130")


def test_dividend_history_reuses_one_symbol_request_across_date_segments():
    event = dict(ts_code="510050.SH", ann_date="20241125", div_cash=0.055, ex_date="20241202")
    wire = Wire([event])
    cache = {}
    assert not fetch_series(wire.provider, "fund_div", "510050.SH", "20241001", "20241031", dividend_cache=cache)
    data = fetch_series(wire.provider, "fund_div", "510050.SH", "20241101", "20241130", dividend_cache=cache)
    assert len(wire.requests) == len(data) == 1 and data[0]["div_cash"] == 0.055
