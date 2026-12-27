"""ADR-0152 closed scopes and pagination invariants."""
import json

import pytest

from app import data_provider as dp
from app.fund_reference import fetch_reference


class Wire:
    def __init__(self, records, *, page=None, repeat=False):
        self.records, self.page, self.repeat = records, page, repeat
        self.calls, self.observed = [], []
        self.client = dp.TushareProvider(
            dp.TushareConfig(token="fixture", max_retries=0), transport=self,
            access_observer=lambda *args: self.observed.append(args),
        )

    def post(self, url, payload, timeout):
        params = payload["params"]
        self.calls.append(params)
        keys = payload["fields"].split(",")[::-1]
        start = 0 if self.repeat else params["offset"]
        rows = self.records
        if "start_date" in params:
            rows = [r for r in rows if params["start_date"] <= r["report_date"] <= params["end_date"]]
        rows = rows[start:start+(self.page or params["limit"])]
        data = {"fields": keys, "items": [[r.get(k) for k in keys] for r in rows]}
        return dp.TransportResponse(200, json.dumps({"code": 0, "data": data}).encode())


ETF = dict(etflof="ETF", ts_code="510300.SH", csname="场内基金", setup_date="20130104",
           list_date="20130107", list_status="L", exchange="SH", mgr_name="某公司", etf_type="纯境内")
BENCH = dict(ts_code="000300.SH", symbol="000300", name="指数", bmk_level="一类库")
FILING = dict(company="公司", fund_name="新申报", report_date="20240110", status="受理通知",
              status_date="20240111", report_category="申请注册", has_license=0)


def test_missing_index_does_not_infer_link_from_name_or_code():
    wire = Wire([ETF, dict(ETF, ts_code="510310.SH", index_code="000300.SH", index_name="沪深300")], page=1)
    a, b = fetch_reference(wire.client, "etf_basic")
    assert a["index_code"] is None and b["index_code"] == "000300.SH"
    assert [p["offset"] for p in wire.calls] == [0, 1, 2]
    assert wire.observed == [("etf_basic", "observed", 2)]


def test_benchmark_keeps_venue_and_rejects_ambiguous_snapshot():
    assert fetch_reference(Wire([BENCH]).client, "mkt_idx_bmk")[0]["ts_code"] == "000300.SH"
    for wire in [Wire([BENCH], repeat=True), Wire([BENCH, BENCH]), Wire([])]:
        with pytest.raises(dp.ProviderProtocolError):
            fetch_reference(wire.client, "mkt_idx_bmk")
        assert wire.observed == [("mkt_idx_bmk", "unavailable", None)]


@pytest.mark.parametrize("ep,row", [
    ("etf_basic", dict(ETF, exchange="SZ")), ("etf_basic", dict(ETF, list_status="D")),
    ("etf_basic", dict(ETF, setup_date="20250101")), ("etf_basic", dict(ETF, mgt_fee="nan")),
    ("etf_basic", dict(ETF, csname="untrusted\ntext")), ("etf_basic", dict(ETF, index_code="000300")),
    ("mkt_idx_bmk", dict(BENCH, symbol="000001")), ("mkt_idx_bmk", dict(BENCH, bmk_level="其他")),
])
def test_malformed_reference_is_not_published(ep, row):
    with pytest.raises(dp.ProviderProtocolError):
        fetch_reference(Wire([row]).client, ep)


def test_filing_partition_does_not_rely_on_unstable_offset_and_keeps_late_status():
    records = [FILING, dict(FILING, report_date="20240111", status_date="20240109")]
    wire = Wire(records, page=1)
    items = fetch_reference(wire.client, "csrc_fund_new", "20240110", "20240111")
    assert len(items) == 2 and sum(r["date_conflict"] for r in items) == 1
    assert wire.observed == [("csrc_fund_new", "observed", 2)]
    assert fetch_reference(wire.client, "csrc_fund_new", "20240110", "20240110")[0]["status_date"] == "20240111"
    assert not fetch_reference(wire.client, "csrc_fund_new", "20240108", "20240109")
    assert wire.observed[-1] == ("csrc_fund_new", "empty", 0)
    with pytest.raises(dp.ProviderProtocolError):
        fetch_reference(Wire(records, repeat=True).client, "csrc_fund_new", "20240110", "20240110")


@pytest.mark.parametrize("ep,a,b", [
    ("fund_basic", None, None), ("etf_basic", "20240229", "20240301"),
    ("csrc_fund_new", None, None), ("csrc_fund_new", "20240230", "20240301"),
    ("csrc_fund_new", "20240102", "20240101"), ("csrc_fund_new", "20990101", "20990101"),
])
def test_closed_scope(ep, a, b):
    wire = Wire([])
    with pytest.raises(ValueError):
        fetch_reference(wire.client, ep, a, b)
    assert not wire.calls


@pytest.mark.parametrize("fault", ["duplicate_column", "ignores_start", "mismatched_width", "bad_flag"])
def test_filing_validation_fails_before_exposing_partial_results(fault):
    class BadWire(Wire):
        def post(self, url, payload, timeout):
            response = super().post(url, payload, timeout)
            body = json.loads(response.body)
            fields, rows = body["data"]["fields"], body["data"]["items"]
            if fault == "duplicate_column":
                fields[0] = fields[1]
            elif fault == "ignores_start":
                rows[0][fields.index("report_date")] = "20230101"
            elif fault == "mismatched_width":
                rows[0].pop()
            else:
                rows[0][fields.index("has_license")] = True
            return dp.TransportResponse(200, json.dumps(body).encode())

    wire = BadWire([FILING])
    with pytest.raises(dp.ProviderProtocolError):
        fetch_reference(wire.client, "csrc_fund_new", "20240110", "20240110")
    assert wire.observed == [("csrc_fund_new", "unavailable", None)]


def test_filing_conflicts_and_multiple_states_are_observations_not_approvals():
    rows = [FILING, dict(FILING, status="接收材料", status_date="20240105")]
    items = fetch_reference(Wire(rows).client, "csrc_fund_new", "20240110", "20240110")
    assert {r["status"]: r["date_conflict"] for r in items} == {"接收材料": True, "受理通知": False}
    with pytest.raises(dp.ProviderProtocolError):
        fetch_reference(Wire([FILING, FILING]).client, "csrc_fund_new", "20240110", "20240110")


def test_mixed_provider_pages_exclude_lof_even_with_etf_in_name():
    wire = Wire([dict(ETF, ts_code="160615.SZ", exchange="SZ", etflof="LOF",
                      csname="ETF联接(LOF)-A"), ETF], page=1)
    assert [r["ts_code"] for r in fetch_reference(wire.client, "etf_basic")] == ["510300.SH"]
    with pytest.raises(dp.ProviderProtocolError):
        fetch_reference(Wire([dict(ETF, etflof=None)]).client, "etf_basic")
