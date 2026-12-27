import pytest

from app.market_series import MarketSeriesStore, series_scope


def scope(symbol="510300.SH", endpoint="fund_daily", start="20250303", end="20250305"):
    return series_scope(dict(symbols=[symbol], fields=[endpoint], start_date=start, end_date=end))


def test_scope_rejects_unsupported_or_unbounded_requests():
    for pair in [("600000", "index_daily"), ("510300.SH", "daily"), ("GDP", "cn_cpi"),
                 ("510300.SH", "fund_daily", "20241301"), ("GDP", "cn_gdp", "20251201", "20250201")]:
        with pytest.raises(ValueError):
            scope(*pair)
    assert scope("000852.SH", "index_daily")[1]["symbol"] == "000852.SH"
    assert scope("CPI", "cn_cpi", "20250201")[1]["endpoint"] == "cn_cpi"


def test_market_series_pinning_increment_and_empty(byq_test_engine, monkeypatch):
    from app import series_provider
    calls = []

    def fetch(_, endpoint, symbol, start_date, end_date):
        start, end = start_date, end_date
        calls.append((start, end))
        return [] if symbol == "000001.OF" else [dict(ts_code=symbol, trade_date=end, close=1.25)]

    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    view, request = scope()
    assert store.read(request)["state"] == "not_prepared"
    assert not store.prepare(request, lambda: None)
    version = store.assess(request, view)["ready_input_sha256"]
    assert version and store.read(request, version)["rows"][0]["close"] == 1.25
    assert not store.prepare(request, lambda: None)
    extended = scope(end="20250306")[1]
    assert not store.prepare(extended, lambda: None)
    assert calls == [("20250303", "20250305"), ("20250306", "20250306")]
    assert store.read(extended, version)["state"] == "version_changed"
    assert len(store.read(extended)["rows"]) == 2
    with pytest.raises(ValueError):
        store.prepare({**request, "symbol": "159915.SZ"}, lambda: None)
    empty = scope("000001.OF", "fund_nav")[1]
    assert store.prepare(empty, lambda: None) == "series_empty"
    assert store.read(empty)["state"] == "empty"
    store.close()


def test_directory_aggregates_and_pinned_pages_survive_expiry(byq_test_engine, monkeypatch):
    from app import series_provider
    from app.data_capabilities import market_data_capabilities
    from app.db import execute
    store = MarketSeriesStore()
    _, req = scope("159915.SZ", "fund_portfolio", "20250301", "20250331")
    rows = [{"ts_code": req["symbol"], "end_date": req["end_date"], "symbol": str(i), "amount": i,
             "ann_date": "20250420", "mkv": i, "stk_mkv_ratio": 2.0} for i in range(41)]
    monkeypatch.setattr(series_provider, "fetch_series", lambda *a, **kw: rows)
    store.prepare(req, lambda: None)
    first = store.read(req)
    note = first["analysis"]["notes"][0]
    assert "基金持有的全部股票市值" in note and "合计20.0%" in note
    assert first["next_offset"] == 40
    with pytest.raises(ValueError):
        store.read(req, offset=40)
    with byq_test_engine.begin() as conn:
        catalog = market_data_capabilities(conn)
        series = next(d for d in catalog["datasets"] if d["id"] == "market_series")
        assert series["observed_coverage"]["cached_series"] == [{"endpoint": "fund_portfolio", "snapshot_count": 1}]
        assert "159915.SZ" not in str(series)
    with byq_test_engine.begin() as conn:
        execute(conn, "UPDATE market_series_snapshots SET checked_at=now()-interval '2 days'")
    assert store.read(req)["state"] == "not_prepared"
    assert store.read(req, first["data_version"], 40)["rows"] == rows[40:]
    store.close()


def test_macro_extension_requests_only_the_next_period(byq_test_engine, monkeypatch):
    from app import series_provider
    store = MarketSeriesStore()
    calls = []

    def fetch(provider, endpoint, symbol, start_date, end_date):
        calls.append((start_date, end_date))
        return [{"month": end_date[:6], "nt_yoy": -0.5}]

    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    for end in ("20250131", "20250215", "20250228"):
        store.prepare(scope("CPI", "cn_cpi", "20250101", end)[1], lambda: None)
    assert calls == [("20250101", "20250131"), ("20250216", "20250228")]
    store.close()


def test_report_screen_filters_before_paging_and_freezes_master(byq_test_engine, monkeypatch):
    from app import series_provider
    from app.security_master import SecurityMasterStore
    from tests.test_security_master import _record, _result

    master = SecurityMasterStore()
    store = MarketSeriesStore()
    try:
        early = _record("000001.SZ", "甲", list_date="20241231")
        future = _record("000002.SZ", "乙", list_date="20250101")
        master.import_result(_result((early, future), "2025-02-01T00:00:00+00:00"), actor="admin")
        reports = [dict(symbol=code, ts_code=code, universe="ALL", date="20241231", end_date="20241231",
                        ann_date="20250102", revenue=n) for n, code in enumerate(("000001.SZ", "000002.SZ"))]
        monkeypatch.setattr(series_provider, "fetch_series", lambda *a, **kw: reports)
        req = scope("ALL", "income", "20241231", "20250102")[1]
        assert store.prepare(req, lambda: None) is None
        result = store.read(req)
        assert result["integrity"]["lifecycle_exclusions"] == {"not_yet_listed": 1}
        assert result["total_rows"] == 1 and result["analysis"]["ranking"][0]["symbol"] == early.symbol
        pinned = result["data_version"]
        updated = _record("000002.SZ", "乙", list_date="20241230")
        master.import_result(_result((early, updated), "2025-02-02T00:00:00+00:00"), actor="admin")
        assert store.read(req)["state"] == "not_prepared"
        assert store.read(req, pinned)["total_rows"] == 1
        extended = scope("ALL", "income", "20241231", "20250103")[1]
        assert store.prepare(extended, lambda: None) is None
        assert store.read(extended)["total_rows"] == 2
    finally:
        master.close()
        store.close()
