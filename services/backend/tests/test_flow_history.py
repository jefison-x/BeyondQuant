import pytest

from app.data_center import DataCenterClient, LocalTransport
from app.market_series import MarketSeriesStore, series_scope
from app.series_history import coverage, segments
from app import series_provider


def requirement(endpoint, symbol="600519.SH"):
    return series_scope(dict(fields=[endpoint], symbols=[symbol], start_date="20240101", end_date="20240501"))[1]


@pytest.mark.parametrize("endpoint,symbol", [
    ("margin", "600519.SH"), ("moneyflow_hsgt", "SSE"), ("top_list", "ALL"),
    ("moneyflow", "HSGT"), ("hk_hold", "ALL"), ("share_float", "SSE"),
])
def test_flow_scope_closed(endpoint, symbol):
    with pytest.raises(ValueError):
        requirement(endpoint, symbol)


def test_flow_bounds_and_gaps():
    q = requirement("moneyflow")
    parts = list(segments("moneyflow", q["start_date"], q["end_date"]))
    assert len(parts) == 3
    with pytest.raises(ValueError):
        series_provider.validate_series("moneyflow", q["symbol"], q["start_date"], q["end_date"])
    rows = [{"date": "20240102", "symbol": q["symbol"]}]
    assert coverage(q, rows, 3, {"20240102", "20240103"})["missing_count"] == 1
    with pytest.raises(ValueError):
        coverage(q, rows + rows, 3)
    assert coverage(requirement("block_trade"), rows + rows, 3)["observed_count"] == 1
    with pytest.raises(ValueError):
        coverage(q, [{"date": "20240502", "symbol": q["symbol"]}], 3)


def test_empty_event_is_sealed_not_zero_or_daily(byq_test_engine, monkeypatch):
    monkeypatch.setattr(series_provider, "fetch_series", lambda *args, **kwargs: [])
    store = MarketSeriesStore()
    client = DataCenterClient(LocalTransport(None, store))
    q = requirement("top_inst")
    assert store.prepare(q, lambda: None) is None
    result = client.history(q, None, 0, None)
    assert result["state"] == "ready" and result["total_rows"] == 0
    assert result["formula_version"] == "flow.v1"
    assert result["analysis"]["financial_tables"] == []
    assert client.history(q, result["data_version"], 0, None) == result
    with pytest.raises(ValueError):
        client.transport.call("v1", "history", {"requirement": q})
    assert store.prepare(requirement("moneyflow"), lambda: None) == "series_empty"
