"""ADR-0150. Unsupported scope, cache upgrade, pinned history and transport selection."""
from unittest.mock import Mock

import pytest

from app.data_center import DataCenterClient, LocalTransport
from app.market_series import MarketSeriesStore, series_scope
from app.series_history import coverage, segments
from app.market_readiness import _hash


def req(endpoint, symbol="600000.SH"):
    return series_scope(dict(fields=[endpoint], symbols=[symbol], start_date="20240101", end_date="20241231"))[1]


@pytest.mark.parametrize("ep", ["express", "forecast", "fina_audit", "disclosure_date", "fina_mainbz"])
def test_evidence_never_becomes_market_scope(ep):
    r = req(ep)
    assert list(segments(ep, r["start_date"], r["end_date"])) == [
        (d, d) for d in ("20240331","20240630","20240930","20241231")]
    assert coverage(r, [{"end_date":"20241231"}], 4)["status"] == "observed_only"
    with pytest.raises(ValueError):
        series_scope(dict(fields=[ep], symbols=["ALL"], start_date="20241231", end_date="20241231"))
    fake = Mock()
    DataCenterClient(fake).history(r, None, 0, None)
    assert fake.call.call_args.args[:2] == ("v2","history")
    with pytest.raises(ValueError):
        LocalTransport(None, None).call("v1", "history", dict(requirement=r, version=None, offset=0, screen=None))


def test_cache_upgrade_preserves_pinned_legacy(byq_test_engine, monkeypatch):
    from app import series_provider
    store = MarketSeriesStore()
    r = req("income")
    query = {k:r[k] for k in ("endpoint","symbol","start_date","end_date")}
    integrity = {"segment_count":4, "status":"complete"}
    rows = [dict(symbol=r["symbol"], ts_code=r["symbol"], date=d, end_date=d, ann_date=d,
                 revenue=20, n_income_attr_p=2, report_type="1", update_flag="1")
            for d in ("20240331","20240630","20240930","20241231")]
    old = _hash(dict(query,rows=rows,integrity=integrity))
    store._publish(query,rows,integrity,None)
    assert store.read(r, old)["state"] == "ready"
    assert store.read(r)["state"] == "not_prepared"
    store._execute("""INSERT INTO market_series_segments(endpoint,symbol,start_date,end_date,rows_json,data_version)
        VALUES (:endpoint,:symbol,:start_date,:end_date,:rows,:version)""",
        dict(query,rows=rows,version=_hash(dict(query,rows=rows))))
    calls = []
    def fetch(client, endpoint, symbol, start_date, end_date):
        calls.append(end_date)
        return [dict(row,total_profit=4) for row in rows if row["end_date"]==end_date]
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    assert store.prepare(r,lambda:None) is None
    current = store.read(r)
    assert len(calls)==4 and current["formula_version"] == "finance.v2"
    assert current["data_version"] != old and current["rows"][0]["total_profit"] == 4
    transport = LocalTransport(None, store)
    args = dict(requirement=r, version=old, offset=0, screen=None)
    legacy = transport.call("v1", "history", args)
    assert "total_profit" not in legacy["rows"][0]
    assert "financial_tables" not in legacy["analysis"]
    for operation in ("history", "series_input"):
        with pytest.raises(ValueError, match="data-center.v2"):
            transport.call("v1", operation, dict(args, version=current["data_version"]))
