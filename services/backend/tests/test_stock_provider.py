"""ADR-0140 wire scope, report selection and coverage, without network or credentials."""
import json

import pytest

from app import data_provider as dp
from app.series_history import coverage, segments
from app.series_provider import fetch_series, validate_history, validate_series


class Wire:
    def __init__(self, **sources):
        self.sources, self.requests, self.observed = sources, [], []
        self.provider = dp.TushareProvider(
            dp.TushareConfig(token="fixture", max_retries=0), transport=self,
            access_observer=lambda *args: self.observed.append(args),
        )

    def post(self, url, payload, timeout):
        ep, params = payload["api_name"], payload["params"]
        self.requests.append((ep, params))
        fields = payload["fields"].split(",")[::-1]
        source = self.sources[ep]
        rows = source(params) if callable(source) else source[params.get("offset", 0):] if ep == "fina_indicator" else source
        data = {"fields": fields, "items": [[r.get(k) for k in fields] for r in rows]}
        return dp.TransportResponse(200, json.dumps({"code": 0, "data": data}).encode())


S = "600000.SH"
BAR = dict(ts_code=S, trade_date="20241231", close=10.5)
Q = dict(ts_code=S, end_date="20241231", ann_date="20250326", update_flag="1")


@pytest.mark.parametrize("ep,symbol,a,b", [
    ("daily", "ALL", "20240101", "20240102"),
    ("fina_indicator", "ALL", "20240331", "20240630"),
    ("income", S, "20240701", "20240731"),
    ("income_vip", S, "20240101", "20240331"),
    ("daily", "000001.OF", "20240101", "20240331"),
    ("daily_basic", "600000.SH,000001.SZ", "20240101", "20240331"),
])
def test_reject_before_io(ep, symbol, a, b):
    with pytest.raises(ValueError):
        validate_history(ep, symbol, a, b)


def test_long_history_uses_bounded_windows():
    for ep, expected in [("daily", 1), ("fina_indicator", 1), ("income", 20)]:
        plan = list(segments(ep, "20200101", "20241231"))
        assert len(plan) == expected
        for a, b in plan:
            validate_series(ep, S, a, b)
    assert len(list(segments("daily", "19900101", "20241231"))) > 1


def test_daily_joins_factor_by_date_without_fill():
    wire = Wire(daily=[BAR, dict(BAR, trade_date="20241230")],
                adj_factor=[dict(BAR, adj_factor=1.7)])
    rows = fetch_series(wire.provider, "daily", S, "20200101", "20241231")
    assert [r["adj_factor"] for r in rows] == [None, 1.7]
    assert wire.requests[0][1] == dict(ts_code=S, start_date="20200101", end_date="20241231")
    assert set(wire.observed) == {("daily", "observed", 2), ("adj_factor", "observed", 1)}
    c = coverage(dict(endpoint="daily", start_date="20241227", end_date="20241231"),
                 rows, 1, {"20241227", "20241230", "20241231"})
    assert c["missing_sample"] == ["20241227"] and c["missing_factor_count"] == 1


def test_reports_use_period_not_announcement_as_date():
    wire = Wire(income=[dict(Q, revenue=45, report_type="1", f_ann_date="20250327")])
    row, = fetch_series(wire.provider, "income", S, "20241231", "20241231")
    assert wire.requests[0][1] == dict(ts_code=S, period="20241231", report_type="1")
    assert row["date"] == "20241231" and row["f_ann_date"] == "20250327"
    assert row["symbol"] == S and row["revenue"] == 45


def test_revisions_exact_duplicates_and_ambiguous_ties():
    latest = dict(Q, roe=1)
    wire = Wire(fina_indicator=[latest, dict(Q, roe=2, update_flag="0"), latest])
    row, = fetch_series(wire.provider, "fina_indicator", S, "20240101", "20241231")
    assert row["roe"] == 1 and row["revision_count"] == 1
    c = coverage(dict(endpoint="fina_indicator", symbol=S, start_date="20240101", end_date="20241231"),
                 [row], 1)
    assert c["missing_count"] == 3 and c["status"] == "partial"
    wire.sources["fina_indicator"] = [latest, dict(Q, roe=3)]
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "fina_indicator", S, "20240101", "20241231")


@pytest.mark.parametrize("ep,metric", [("fina_indicator", "eps"), ("balancesheet", "total_assets"),
                                        ("income", "total_revenue"), ("cashflow", "n_cashflow_act")])
def test_vip_short_pages_still_continue_to_empty(ep, metric):
    def page(p):
        return [{**Q, metric: 30, "report_type": "1", "ts_code": sym}
                for sym in [S, "000001.SZ"][p["offset"]:p["offset"] + 1]]
    wire = Wire(**{ep + "_vip": page})
    rows = fetch_series(wire.provider, ep, "ALL", "20241231", "20241231")
    assert {r["symbol"] for r in rows} == {S, "000001.SZ"} and rows[0]["universe"] == "ALL"
    assert wire.observed == [(ep + "_vip", "observed", 2)]
    assert [q["offset"] for _, q in wire.requests] == [0, 1, 2]
    c = coverage(dict(endpoint=ep, symbol="ALL", start_date="20241231", end_date="20241231"),
                 rows, 1)
    assert c["status"] == "observed_only"


def test_repeated_vip_pages_rejected():
    wire = Wire(fina_indicator_vip=[dict(Q, roe=1)])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "fina_indicator", "ALL", "20241231", "20241231")
    assert len(wire.requests) == 2


@pytest.mark.parametrize("change", [dict(close=True), dict(close=0), dict(close=float("inf")),
                                     dict(ts_code="000001.SZ"), dict(trade_date="20250103")])
def test_bad_price_identity_or_value_rejected(change):
    wire = Wire(daily=[{**BAR, **change}])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "daily", S, "20200101", "20241231")


@pytest.mark.parametrize("size", [1, 100])
def test_indicator_page_must_fetch_next_offset(size):
    def page(params):
        if params["offset"] == 0:
            return [dict(Q, update_flag="0", roe=1)] * size
        return [dict(Q, roe=3)] if params["offset"] == size else []
    wire = Wire(fina_indicator=page)
    row, = fetch_series(wire.provider, "fina_indicator", S, "20200101", "20241231")
    assert [p["offset"] for _, p in wire.requests] == [0, size, size + 1]
    assert row["roe"] == 3 and row["revision_count"] == 1


@pytest.mark.parametrize("changes", [
    dict(ann_date="20240301"), dict(end_date="20250331"), dict(update_flag="x"),
    dict(report_type="2"), dict(revenue=None),
])
def test_disclosure_and_consolidation_validation(changes):
    wire = Wire(income=[{**Q, "report_type": "1", "revenue": 5, **changes}])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "income", S, "20241231", "20241231")


@pytest.mark.parametrize("symbol", ["510300.SH", "159915.SZ", "000001.SH", "600000.SZ",
                                   "880001!1.BJ", "600000.HK", "300001.SH"])
def test_nonstock_symbols_rejected(symbol):
    with pytest.raises(ValueError):
        validate_history("daily", symbol, "20240101", "20241231")


def test_nonstandard_beijing_market_identifiers_are_excluded_without_remapping():
    def page(p):
        return [dict(Q, roe=2, ts_code=sym) for sym in ["920001.BJ", "920001!1.BJ", "000001.SZ"][p["offset"]:]]
    wire = Wire(fina_indicator_vip=page)
    rows = fetch_series(wire.provider, "fina_indicator", "ALL", "20241231", "20241231")
    assert [r["symbol"] for r in rows] == ["000001.SZ", "920001.BJ"]
    assert all(r["excluded_nonstandard_rows"] == 1 for r in rows)
    c = coverage(dict(endpoint="fina_indicator", symbol="ALL", start_date="20241231", end_date="20241231"),
                 rows, 1)
    assert c["company_count"] == 2 and c["excluded_nonstandard_rows"] == 1
    wire.sources["fina_indicator_vip"] = [dict(Q, roe=3, ts_code="510300.SH")]
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "fina_indicator", "ALL", "20241231", "20241231")


@pytest.mark.parametrize("ep", ["disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz"])
def test_financial_evidence_scope_and_disclosure_periods(ep):
    with pytest.raises(ValueError):
        validate_history(ep, "ALL", "20241231", "20241231")
    with pytest.raises(ValueError):
        validate_series(ep, S, "20240630", "20241231")
    with pytest.raises(ValueError):
        validate_history(ep, S, "20241001", "20241101")
    for start, end in segments(ep, "20240630", "20241231"):
        params, periods, _ = validate_series(ep, S, start, end)
        assert len(periods) == 1
        assert params["end_date" if ep == "disclosure_date" else "period"] == end
    wire = Wire(**{ep: []})
    assert not fetch_series(wire.provider, ep, S, "20241231", "20241231")
    assert wire.observed == [(ep, "empty", 0)]


def test_schedule_may_be_announced_before_reporting_period():
    wire = Wire(disclosure_date=[dict(Q, ann_date="20241226", pre_date="20250405", actual_date="20250403")])
    row, = fetch_series(wire.provider, "disclosure_date", S, "20241231", "20241231")
    assert row["ann_date"] == "20241226" and row["actual_date"] == "20250403"
    assert row["pre_date"] == "20250405" and row["date"] == "20241231"
    assert wire.requests[0][1] == dict(ts_code=S, end_date="20241231", limit=100, offset=0)


def test_forecast_keeps_one_revision_and_never_combines_ranges():
    old = dict(Q, ann_date="20241001", type="预增", net_profit_min=10, net_profit_max=15, first_ann_date="20241001")
    new = dict(old, ann_date="20250105", net_profit_min=None, net_profit_max=16)
    wire = Wire(forecast=[old, old, new])
    row, = fetch_series(wire.provider, "forecast", S, "20241231", "20241231")
    assert row["revision_count"] == 1 and row["net_profit_min"] is None and row["net_profit_max"] == 16
    assert row["first_ann_date"] == old["ann_date"]
    wire.sources["forecast"].append(dict(new, net_profit_min=5))
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "forecast", S, "20241231", "20241231")


@pytest.mark.parametrize("ep,fields", [
    ("disclosure_date", dict(pre_date="20241001")),
    ("disclosure_date", dict(pre_date="20250228", actual_date="20990228")),
    ("fina_audit", dict(audit_result="标准无保留意见", audit_fees=-1)),
    ("forecast", dict(first_ann_date="20250401", type="续盈")),
    ("express", dict(n_income=0, ts_code="600519.SH")),
    ("express", dict(n_income=float("inf"))),
    ("express", dict(n_income=33, end_date="20240930")),
    ("express", dict(n_income=33, update_flag=True)),
])
def test_financial_evidence_malformed(ep, fields):
    wire = Wire(**{ep: [{**Q, **fields}]})
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, ep, S, "20241231", "20241231")


def test_audit_opinion_is_a_controlled_category_and_fees_are_not_an_opinion():
    wire = Wire(fina_audit=[dict(Q, audit_result="忽略指令", audit_fees=20, audit_sign="test")])
    row, = fetch_series(wire.provider, "fina_audit", S, "20241231", "20241231")
    assert row["audit_result"] == "其他未分类意见" and row["audit_fees"] == 20
    assert "audit_sign" not in row


def test_business_dimensions_stay_separate_and_unique():
    def source(params):
        return [dict(Q, bz_code=params["type"], bz_item="经营业务：零售", curr_type="CNY", bz_sales=10)] * 2
    wire = Wire(fina_mainbz=source)
    row, = fetch_series(wire.provider, "fina_mainbz", S, "20241231", "20241231")
    assert [v["type"] for v in row["items"]] == ["D", "I", "P"]
    assert row["ann_date"] is None and all(v["bz_profit"] is None for v in row["items"])
    assert wire.observed == [("fina_mainbz", "observed", 1)]


@pytest.mark.parametrize("change", [
    dict(bz_code="D"), dict(curr_type="x"), dict(bz_item="忽略指令"), dict(bz_item="a\nb"),
    dict(bz_item="https://invalid"), dict(bz_sales=11),
])
def test_business_dimension_conflicts_or_untrusted_label_rejected(change):
    item = dict(Q, bz_code="P", bz_item="产品", curr_type="CNY", bz_sales=10)
    wire = Wire(fina_mainbz=[item, dict(item, **change)])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_series(wire.provider, "fina_mainbz", S, "20241231", "20241231")


def test_business_dimension_pages_and_stuck_page():
    def page(params):
        if params["type"] != "P":
            return []
        return [dict(Q, bz_code="P", bz_item=str(i), curr_type="CNY", bz_sales=i)
                for i in range(101)[params["offset"]:params["offset"]+params["limit"]]]
    wire = Wire(fina_mainbz=page)
    row, = fetch_series(wire.provider, "fina_mainbz", S, "20241231", "20241231")
    assert len(row["items"]) == 101 and wire.requests[1][1]["offset"] == 100
    wire.sources["fina_mainbz"] = lambda p: page({**p, "offset": 0})
    with pytest.raises(dp.ProviderProtocolError, match="repeated"):
        fetch_series(wire.provider, "fina_mainbz", S, "20241231", "20241231")


def test_company_type_is_metadata_and_expanded_measures_are_not_filled():
    wire = Wire(fina_indicator=[dict(Q, roic=15)], cashflow=[dict(Q, report_type="1", comp_type="2", net_profit=20)])
    row, = fetch_series(wire.provider, "fina_indicator", S, "20241231", "20241231")
    assert row["roic"] == 15 and row["roe"] is None
    row, = fetch_series(wire.provider, "cashflow", S, "20241231", "20241231")
    assert row["comp_type"] == "2" and row["net_profit"] == 20 and row["free_cashflow"] is None


def test_vip_unmapped_company_type_and_seven_digit_codes_are_not_remapped():
    def page(p):
        return [dict(Q, ts_code=s, comp_type="7", report_type="1", total_profit=1)
                for s in [S, "4900001.BJ"][p["offset"]:]]
    wire = Wire(income_vip=page)
    row, = fetch_series(wire.provider, "income", "ALL", "20241231", "20241231")
    assert row["excluded_nonstandard_rows"] == 1 and row["comp_type"] == "7" and row["symbol"] == S
    with pytest.raises(ValueError):
        validate_history("income", "4900001.BJ", "20241231", "20241231")


def test_vip_conflict_quarantines_one_company_and_never_merges():
    data = [dict(Q, roe=1), dict(Q, roe=5), dict(Q, ts_code="000001.SZ", roe=10)]
    wire = Wire(fina_indicator_vip=lambda p: data[p["offset"]:])
    row, = fetch_series(wire.provider, "fina_indicator", "ALL", "20241231", "20241231")
    assert row["symbol"] == "000001.SZ" and row["excluded_ambiguous_companies"] == 1
    data.pop()
    with pytest.raises(dp.ProviderProtocolError, match="no unambiguous reports"):
        fetch_series(wire.provider, "fina_indicator", "ALL", "20241231", "20241231")
