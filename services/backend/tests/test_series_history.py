import pytest
from app.market_series import MarketSeriesStore, series_scope
from app.series_history import segments
from app import series_provider


def request(endpoint="fund_daily", symbol="159915.SZ", start="20201225", end="20251224"):
    return series_scope(dict(symbols=[symbol], fields=[endpoint], start_date=start, end_date=end))[1]


def test_five_year_scope_still_bounds_the_wire():
    req = request(end="20251224", start="20201225")
    parts = list(segments(req["endpoint"], req["start_date"], req["end_date"]))
    assert len(parts) == 31
    assert parts[0][0] == req["start_date"] and parts[-1][1] == req["end_date"]
    with pytest.raises(ValueError):
        series_provider.validate_series(req["endpoint"], req["symbol"], req["start_date"], req["end_date"])
    for a,b in parts:
        series_provider.validate_series(req["endpoint"], req["symbol"], a,b)
    assert len(list(segments("fund_portfolio", "20201225", "20251224"))) == 20
    periods = [m for a,b in segments("cn_cpi", "20201225", "20251224")
               for m in series_provider.period_ends(a,b,False)]
    assert len(set(periods)) == len(periods) == 60


def test_failed_segments_resume_without_partial_snapshot(byq_test_engine, monkeypatch):
    calls = []
    def fetch(client, endpoint, symbol, start_date, end_date):
        calls.append((start_date, end_date))
        if len(calls) == 2:
            raise RuntimeError("interrupted")
        return [dict(ts_code=symbol, trade_date=end_date, close=1.5)]
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    req = request(start="20250101", end="20250501")
    with pytest.raises(RuntimeError):
        store.prepare(req, lambda: None)
    assert store.read(req)["state"] == "not_prepared"
    assert store.prepare(req, lambda: None) is None
    report = store.read(req)
    assert len(calls) == 4 and calls[1] == calls[2] and calls.count(calls[0]) == 1
    assert report["integrity"]["segment_count"] == 3
    assert report["integrity"]["status"] == "observed_only"
    assert report["total_rows"] == 3
    store.close()


def test_missing_session_and_stop(byq_test_engine, monkeypatch):
    class Calendar:
        def open_sessions(self, a, b):
            return {"20250303": "a", "20250304": "b", "20250305": "c"}

    def fetch(client, endpoint, symbol, start_date, end_date):
        return [dict(ts_code=symbol, trade_date=d, close=p) for d, p in
                [("20250303", 1.0), ("20250305", 1.1)]]
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    req = request(start="20250303", end="20250305")
    checks = iter([False, False, True])
    assert store.prepare(req, lambda: None, calendar=Calendar(), stop=lambda: next(checks)) == "series_stopped"
    assert store.read(req)["state"] == "not_prepared"
    assert store.prepare(req, lambda: pytest.fail("must resume from checkpoint"), calendar=Calendar()) is None
    result = store.read(req)
    assert result["integrity"]["status"] == "partial"
    assert result["integrity"]["missing_sample"] == ["20250304"]
    assert result["analysis"]["sharpe_ratio"] is None
    assert result["analysis"]["annualized_volatility_pct"] is None
    store.close()


def test_coverage_is_independent_of_page_size_and_checks_missing_months():
    from app.series_history import coverage
    req = request("cn_cpi", "CPI", "20200101", "20241231")
    rows = [{"month": m} for m in series_provider.period_ends("20200101", "20241231", False)]
    assert coverage(req, rows, 5)["status"] == "complete"
    rows.pop(45)
    report = coverage(req, rows, 5)
    assert report["status"] == "partial" and report["missing_count"] == 1
    with pytest.raises(ValueError):
        coverage(req, rows + [rows[-1]], 5)


def test_shifted_scope_only_fetches_uncovered_edges(byq_test_engine, monkeypatch):
    calls = []
    def fetch(client, endpoint, symbol, start_date, end_date):
        calls.append((start_date, end_date))
        return [dict(ts_code=symbol, trade_date=end_date, close=2.5)]
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    for a,b in [("20250103","20250108"), ("20250101","20250110"), ("20250106","20250109")]:
        store.prepare(request(start=a, end=b), lambda: None)
    assert calls == [("20250103","20250108"), ("20250101","20250102"), ("20250109","20250110")]
    store.close()


def test_statement_followup_summarizes_own_plan(byq_test_engine, monkeypatch):
    def fetch(client, endpoint, symbol, start_date, end_date):
        return [dict(ts_code=symbol, symbol=symbol, date=end_date, end_date=end_date, n_cashflow_act=10)]
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    req = request("cashflow", "000333.SZ")
    assert store.prepare(req, lambda: None) is None
    result = store.read(req)
    assert result["integrity"]["segment_count"] == 20
    assert "逻辑分段数为 20" in result["analysis"]["notes"][0]
    store.close()
