"""ADR-0151 wire identity, dates, truncation and access evidence."""
import json

import pytest

from app import data_provider as dp
from app.flow_provider import FLOW_DATE, FLOW_FIELDS, fetch_flow, validate_flow


class Wire:
    def __init__(self, rows, *, more=False, repeat=False):
        self.rows = rows
        self.more = more
        self.repeat = repeat
        self.requests = []
        self.observed = []
        self.client = dp.TushareProvider(
            dp.TushareConfig(token="fixture", max_retries=0), transport=self,
            access_observer=lambda *args: self.observed.append(args),
        )

    def post(self, url, payload, timeout):
        params = payload["params"]
        self.requests.append(params)
        fields = payload["fields"].split(",")[::-1]
        offset = params.get("offset", 0)
        # Simulate a provider capping paginated results below the requested page size.
        rows = self.rows if self.repeat or "offset" not in params else self.rows[offset:offset+1]
        data = {"fields": fields, "items": [[r.get(k) for k in fields] for r in rows], "has_more": self.more}
        return dp.TransportResponse(200, json.dumps({"code": 0, "data": data}).encode())


S = "600000.SH"
D = "20240105"


@pytest.mark.parametrize("ep", list(FLOW_FIELDS))
def test_native_dates_and_sanitized_ids(ep):
    symbol = {"margin": "BSE", "moneyflow_hsgt": "HSGT"}.get(ep, S)
    record = dict(ts_code=symbol, trade_date=D, end_date=D, ann_date=D, float_date=D, exchange_id=symbol,
                  exchange="SH", holder_name="持有人", exalter="机构专用", reason="不可信说明",
                  net_mf_amount="-12.34", holder_num=20)
    wire = Wire([record])
    row, = fetch_flow(wire.client, ep, symbol, D, D)
    assert (row["date"], row[FLOW_DATE[ep]], row["symbol"]) == (D, D, symbol)
    if symbol == S:
        assert row["ts_code"] == S and wire.requests[0]["ts_code"] == S
    if ep == "top_inst":
        assert row["is_institution"] is True
    if ep in {"top_inst", "top_list"}:
        assert wire.requests == [{"ts_code": S, "trade_date": D}]
    if ep == "moneyflow":
        assert row["net_mf_amount"] == -12.34
    assert not {"holder_name", "reason", "exalter"}.intersection(row)
    assert wire.observed == [(ep, "observed", 1)]


@pytest.mark.parametrize("ep,symbol", [
    ("margin", S), ("moneyflow_hsgt", "SSE"), ("moneyflow", "HSGT"),
    ("unknown", S), ("top10_holders", "ALL"), ("block_trade", "000001.SH"),
])
def test_invalid_scope(ep, symbol):
    with pytest.raises(ValueError):
        validate_flow(ep, symbol)


@pytest.mark.parametrize("ep", ["pledge_stat", "stk_holdernumber"])
def test_end_date_filter_and_per_request_cache(ep):
    wire = Wire([dict(ts_code=S, end_date=d, ann_date="20240325", holder_num=5, pledge_count=6)
                 for d in ("20240202", D)])
    cache = {}
    first, = fetch_flow(wire.client, ep, S, "20240103", "20240106", cache=cache)
    second, = fetch_flow(wire.client, ep, S, "20240201", "20240203", cache=cache)
    assert (first["date"], second["date"]) == (D, "20240202")
    assert [r["offset"] for r in wire.requests] == [0, 1, 2]
    assert all("end_date" not in r for r in wire.requests)
    assert wire.observed == [(ep, "observed", 1)]


@pytest.mark.parametrize("invalid", [
    dict(ts_code="000001.SZ"), dict(trade_date="20240102"), dict(net_mf_amount=True),
    dict(net_mf_amount="NaN"), dict(buy_md_vol=-1),
])
def test_fail_closed(invalid):
    wire = Wire([{**dict(ts_code=S, trade_date=D), **invalid}])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_flow(wire.client, "moneyflow", S, D, D)
    assert wire.observed == [("moneyflow", "unavailable", None)]


def test_duplicate_records_and_incomplete_histories():
    row = dict(ts_code=S, trade_date=D, net_mf_amount=12)
    wire = Wire([row, row])
    assert len(fetch_flow(wire.client, "moneyflow", S, D, D)) == 1
    for other in (Wire([row, dict(row, net_mf_amount=13)]), Wire([row], more=True)):
        with pytest.raises(dp.ProviderProtocolError):
            fetch_flow(other.client, "moneyflow", S, D, D)
    with pytest.raises(dp.ProviderProtocolError, match="overlapping"):
        fetch_flow(Wire([row], repeat=True).client, "block_trade", S, D, D)


def test_empty_or_weekend_is_not_zero_flow():
    wire = Wire([])
    assert fetch_flow(wire.client, "top_list", S, D, "20240107") == []
    assert wire.requests == [{"ts_code": S, "trade_date": D}]
    assert wire.observed == [("top_list", "empty", 0)]


@pytest.mark.parametrize("endpoint,record", [
    ("block_trade", dict(trade_date=D, vol=3, amount=6)),
    ("stk_holdertrade", dict(ann_date=D, in_de="IN", change_vol=100)),
])
def test_ambiguous_transactions_do_not_enter_amount_totals(endpoint, record):
    row = dict(ts_code=S, **record)
    with pytest.raises(dp.ProviderProtocolError, match="ambiguous additive"):
        fetch_flow(Wire([row, row], repeat=True).client, endpoint, S, D, D)
