"""ADR-0146 full-directory screens must not stop at the first display page."""
import pytest

from app import fund_catalog, data_provider as dp
from app.market_series import MarketSeriesStore, series_scope


def request(symbol="场内全部", start="20250303", end="20250305"):
    return series_scope(dict(symbols=[symbol], fields=["fund_screen"], start_date=start, end_date=end))[1]


@pytest.mark.parametrize("symbol", ["全部", "场内全部#2-4", "110001.OF#全部", "场内#全部",
                                    "场内医#全部", "场内ETF#全部#全部", "场外全部#1-2"])
def test_reject_ambiguous_scope(symbol):
    with pytest.raises(ValueError):
        request(symbol)


class Calendar:
    def open_sessions(self, start, end):
        return {day: "a" * 64 for day in ["20250303", "20250304", "20250305"] if start <= day <= end}


class Provider:
    _access_observer = None

    def __init__(self, market, size):
        self.calls = []
        self.funds = [dict(ts_code=f"{num:06d}." + ("SH" if market == "E" else "OF"),
                           name="医药" + str(num), found_date="2023-01-01", status="L",
                           list_date="2023-01-03" if market == "E" else None,
                           categories=["ETF" if market == "E" else "mixed"], market=market)
                      for num in range(1, size + 1)]
        self.funds[0]["lifecycle_warnings"] = ["listed_status_with_delist_date"]

    def _fetch_bounded_dataset(self, ep, params, fields, limit):
        day = params.get("trade_date", params.get("nav_date"))
        self.calls.append((ep, day))
        assert ep in ("fund_daily", "fund_nav")
        records = []
        for n, fund in enumerate(self.funds, 1):
            if n == 2 and day == "20250304":
                continue
            value = 100 + n * (int(day[-1]) - 3)
            row = dict(ts_code=fund["ts_code"], trade_date=day, nav_date=day, close=value,
                       adj_nav=value, ann_date="20250306" if n == 3 else day)
            records.append([row[k] for k in fields])
        offset = params.get("offset", 0)
        return list(fields), records[offset:offset+limit], None


def bind(monkeypatch, p):
    version = {"version_id": "v1"}
    monkeypatch.setattr(fund_catalog, "screen_rows", lambda *_: (p.funds, version))
    monkeypatch.setattr(fund_catalog, "read_version", lambda *_: version)
    return version


def test_all_rank_uses_all_batches_and_pinned_pagination(byq_test_engine, monkeypatch):
    p = Provider("E", 275)
    version = bind(monkeypatch, p)
    store = MarketSeriesStore()
    try:
        req = request()
        assert store.prepare(req, lambda: p, calendar=Calendar()) is None
        result = store.read(req)
        assert result["total_rows"] == 275 and len(result["rows"]) == 40
        assert result["analysis"]["eligible_count"] == 273
        assert result["analysis"]["excluded_count"] == 2
        assert result["rows"][0]["fund_code"] == "000275.SH"
        assert result["analysis"]["global_ranking"][0]["return_pct"] == 550
        assert len(p.calls) == 3
        pinned = result["data_version"]
        tail = store.read(req, pinned, offset=240)
        assert tail["next_offset"] is None and len(tail["rows"]) == 35
        assert {r["fund_code"] for r in tail["rows"] if not r["eligible"]} == {"000001.SH", "000002.SH"}
        assert tail["analysis"] == result["analysis"]
        assert store.prepare(request("场内ETF#全部"), lambda: p, calendar=Calendar()) is None
        assert len(p.calls) == 3
        version["version_id"] = "v2"
        assert store.read(req)["state"] == "not_prepared"
        assert store.read(req, pinned)["state"] == "ready"
    finally:
        store.close()


def test_otc_cutoff_and_daily_restart(byq_test_engine, monkeypatch):
    p = Provider("O", 60)
    bind(monkeypatch, p)
    store = MarketSeriesStore()
    try:
        req = request("场外混合型#全部")
        assert store.prepare(req, lambda: p, calendar=Calendar(), stop=lambda: len(p.calls) == 1) == "series_stopped"
        assert store.read(req)["state"] == "not_prepared"
        assert store.prepare(req, lambda: p, calendar=Calendar()) is None
        assert len(p.calls) == 3
        result = store.read(req)
        assert result["analysis"]["basis"] == "nav"
        assert result["analysis"]["eligible_count"] == 57
        assert result["total_rows"] == 60
    finally:
        store.close()


def test_daily_identity_fails_closed(byq_test_engine, monkeypatch):
    p = Provider("E", 3)
    bind(monkeypatch, p)
    store = MarketSeriesStore()
    try:
        p._fetch_bounded_dataset = lambda ep, params, fields, limit: (
            ["ts_code", "trade_date", "close"], [["000001.SH", "19990101", 3]], None)
        with pytest.raises(dp.ProviderProtocolError):
            store.prepare(request(), lambda: p, calendar=Calendar())
        assert store.read(request())["state"] == "not_prepared"
    finally:
        store.close()


def test_deep_manager_dates_holdings_paging_and_summary(byq_test_engine, monkeypatch):
    from app import fund_universe, series_provider

    class Deep(Provider):
        def _fetch_bounded_dataset(self, ep, params, fields, limit):
            if ep == "fund_manager":
                ids = params["ts_code"].split(",")
                return list(fields), [[code, "甲经理", "20240101", "20240101", None] for code in ids], None
            return super()._fetch_bounded_dataset(ep, params, fields, limit)

    def fetch(provider, **q):
        assert q["endpoint"] == "fund_portfolio"
        return [dict(ts_code=q["symbol"], symbol=str(i), end_date=q["end_date"], mkv=i,
                     ann_date="20250201", stk_mkv_ratio=i) for i in range(1, 11)]

    p = Deep("E", 45)
    bind(monkeypatch, p)
    monkeypatch.setattr(fund_universe, "_PAGE", 17)
    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    store = MarketSeriesStore()
    try:
        req = request("场内ETF#深度", start="20241231")
        assert store.prepare(req, lambda: p, calendar=Calendar()) is None
        assert len(p.calls) == 3 * 2 * 3
        result = store.read(req)
        assert result["integrity"]["deep_scan"]
        assert result["integrity"]["manager_pool"] == 44
        row = result["rows"][0]
        assert row["holdings"]["top10_stock_pct"] == 55
        assert row["managers"][0]["name"] == "甲经理"
        assert row["nav"]["return_pct"] == row["price"]["return_pct"] == 90
    finally:
        store.close()


def test_quarantine_tampered_day_and_stale_calendar(byq_test_engine, monkeypatch):
    from app.db import execute

    p = Provider("E", 5)
    bind(monkeypatch, p)
    store = MarketSeriesStore()
    try:
        assert store.prepare(request(), lambda: p) == "series_calendar_incomplete"
        assert not p.calls
        assert store.prepare(request(), lambda: p, calendar=Calendar()) is None
        with byq_test_engine.begin() as connection:
            execute(connection, """UPDATE market_series_segments SET rows_json='[]'
                WHERE endpoint='fund_screen_day_price' AND start_date='20250303'""")
        with pytest.raises(ValueError, match="version mismatch"):
            store.prepare(request("场内ETF#全部"), lambda: p, calendar=Calendar())
        assert len(p.calls) == 3
    finally:
        store.close()


def test_cross_market_transfers_never_enter_otc_statistics(byq_test_engine, monkeypatch):
    p = Provider("O", 6)
    bind(monkeypatch, p)
    original = p._fetch_bounded_dataset

    def mixed(ep, params, fields, limit):
        keys, raw, proof = original(ep, params, fields, limit)
        transfer = dict(ts_code="160001.SZ", adj_nav=7, nav_date=params["nav_date"], ann_date=params["nav_date"])
        return keys, [*raw, [transfer[k] for k in keys]], proof

    p._fetch_bounded_dataset = mixed
    store = MarketSeriesStore()
    try:
        req = request("场外全部")
        assert store.prepare(req, lambda: p, calendar=Calendar()) is None
        result = store.read(req)
        assert result["integrity"]["excluded_market_observations"] == 3
        assert result["analysis"]["eligible_count"] == 3 and result["total_rows"] == 6
        assert all(r["fund_code"].endswith(".OF") for r in result["rows"])
    finally:
        store.close()


@pytest.mark.parametrize("market", ["E", "O"])
def test_future_and_unknown_funds_not_ranked_even_with_fake_prior_prices(market):
    from app.fund_universe import build_universe
    p = Provider(market, 6)
    field = "list_date" if market == "E" else "found_date"
    p.funds[2][field] = None
    p.funds[3][field] = "20250304"
    p.funds[4]["due_date"] = "20250305"
    p.funds[5][field] = "20250303"
    req = request("场内全部" if market == "E" else "场外全部")
    rows, stats = build_universe(req, lambda: p, lambda: False, Calendar().open_sessions("20250303", "20250305"),
                                 None, lambda _: (p.funds, {"version_id": "fixed"}), lambda _, load: load())
    assert stats["lifecycle_policy"] == "v1"
    assert [r["fund_code"][:6] for r in rows if r["eligible"]] == ["000006"]
    assert all(r[stats["basis"]] is None for r in rows if r["fund_code"][:6] in {"000003","000004","000005"})
