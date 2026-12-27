from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.data_provider import (
    IndexDailyBar, IndexDailyResult, Provenance, SwIndustry, SwIndustryCatalogue, SwIndustryDailyBar, SwIndustryDailyResult,
    TradingCalendarResult, TradingSession,
)
from app.industry_market_data import IndustryMarketDataStore
from app.industry_preparation import COMPARISON_INDEXES, prepare_industry_comparison
from app.market_automation import MarketAutomationStore
from app.market_readiness import MarketReadinessStore


_DAY = "20261203"


def _proof(endpoint: str, count: int) -> Provenance:
    return Provenance("tushare", endpoint, "a" * 64, "2026-12-04T02:00:00+00:00", False, count)


class _CalendarProvider:
    def __init__(self, previous_open_date="20261202"):
        self.previous_open_date = previous_open_date

    def fetch_trading_calendar(self, request):
        assert request.start_date == request.end_date == _DAY
        return TradingCalendarResult((TradingSession(_DAY, True, self.previous_open_date),), _proof("trade_cal", 1))


def test_industry_snapshots_preserve_partial_and_complete_verified_versions(byq_test_engine) -> None:
    store = IndustryMarketDataStore()
    market = MarketAutomationStore()
    catalogue = SwIndustryCatalogue(
        tuple(SwIndustry(f"{801010 + i * 10}.SI", f"行业{i}") for i in range(31)),
        _proof("index_classify", 31),
    )
    bars = tuple(SwIndustryDailyBar(item.index_code, _DAY, 100.0, 50.0, 10.0, 2.0)
                 for item in catalogue.industries)
    partial = SwIndustryDailyResult((replace(bars[0], pe=None), *bars[1:-1]), _proof("sw_daily", 438))
    with pytest.raises(ValueError, match="verified open"):
        store.import_session(_DAY, catalogue, partial)

    market.refresh_calendar(_CalendarProvider(), start_date=_DAY, end_date=_DAY)
    before = store.import_session(_DAY, catalogue, partial)
    assert before["state"] == "partial"
    assert before["missing_rows"] == [bars[-1].index_code]
    assert before["missing_fields"] == [{"index_code": bars[0].index_code, "fields": ["pe"]}]
    assert store.import_session(_DAY, catalogue, partial) == before

    complete = store.import_session(_DAY, catalogue, SwIndustryDailyResult(bars, _proof("sw_daily", 438)))
    assert complete["state"] == "ready"
    assert complete["data_version"] != before["data_version"]
    assert complete["units"]["amount_ten_thousand_cny"] == "ten_thousand_cny"
    assert store.read_session(_DAY, before["data_version"]) == before
    assert store.read_session(_DAY, complete["data_version"]) == complete
    assert store.read_session("20261202", complete["data_version"]) is None
    market.refresh_calendar(_CalendarProvider("20261201"), start_date=_DAY, end_date=_DAY)
    assert store.read_session(_DAY, complete["data_version"]) == complete

    with byq_test_engine.begin() as connection:
        from app.db import execute

        execute(connection, """UPDATE market_sw2021_level1_sessions
            SET snapshot_json=jsonb_set(snapshot_json,'{source,daily,row_count}','439')
            WHERE data_version=:version""", {"version": complete["data_version"]})
    with pytest.raises(ValueError, match="cannot be verified"):
        store.read_session(_DAY, complete["data_version"])


def test_admin_preparation_reuses_repair_queue_and_verified_comparison_data(byq_test_engine, monkeypatch) -> None:
    from app import main

    industry, readiness, automation = IndustryMarketDataStore(), MarketReadinessStore(), MarketAutomationStore()
    client = TestClient(main.app)
    path = "/v1/data-center/research-preparations"
    payload = {"scope_kind": "sw2021_comparison", "start_date": "2026-12-03", "end_date": "2026-12-03"}
    roles = {"x-byq-actor-principal": "fixture", "x-byq-actor-role": "user"}
    assert client.post(path, headers=roles, json=payload).status_code == 403
    roles["x-byq-actor-role"] = "admin"
    assert client.post(path, headers=roles, json={**payload, "symbols": ["000852.SH"]}).status_code == 422
    queued = client.post(path, headers=roles, json=payload)
    assert queued.status_code == 200
    request_id = queued.json()["request_id"]
    assert client.post(path, headers=roles, json=payload).json()["request_id"] == request_id
    repair = automation.claim_data_repair()
    assert repair["request_id"] == request_id and repair["requested_by"] == "research-preparation:fixture"

    calls = []

    class Provider(_CalendarProvider):
        def fetch_sw2021_level1(self):
            calls.append("catalogue")
            return SwIndustryCatalogue(tuple(
                SwIndustry(f"{801010 + i * 10}.SI", f"行业{i}") for i in range(31)
            ), _proof("index_classify", 31))

        def fetch_sw2021_level1_daily(self, day, catalogue):
            assert day == _DAY
            calls.append(day)
            return SwIndustryDailyResult(tuple(
                SwIndustryDailyBar(item.index_code, day, 100.0, 50.0, 10.0, 2.0)
                for item in catalogue.industries
            ), _proof("sw_daily", 438))

        def fetch_index_daily(self, symbol, start, end):
            assert start == end == _DAY
            calls.append(symbol)
            return IndexDailyResult((IndexDailyBar(
                symbol, _DAY, 100.0, 102.0, 99.0, 101.0, 100.0, 1.0, 1.0, 1000.0, 100000.0,
            ),), _proof("index_daily", 1))

    args = {"automation": automation, "readiness": readiness, "industry": industry}
    requirement = repair["requirement_json"]
    with pytest.raises(ValueError, match="frozen requirement"):
        prepare_industry_comparison({**requirement, "end_date": "20261204"}, **args,
                                    provider_factory=lambda: pytest.fail("invalid work must not call provider"))
    result = prepare_industry_comparison(requirement, **args, provider_factory=Provider)
    assert result is None
    automation.complete_data_repair(request_id, error=result, expected_generation=repair["repair_generation"])
    assert client.get(f"{path}/{request_id}", headers=roles).json()["status"] == "completed"
    assert calls == ["catalogue", _DAY, *COMPARISON_INDEXES]
    assert industry.latest_session(_DAY)["state"] == "ready"
    assert all(not readiness.index_daily_missing_ranges(symbol, _DAY, _DAY) for symbol in COMPARISON_INDEXES)
    assert prepare_industry_comparison(requirement, **args,
                                       provider_factory=lambda: pytest.fail("ready data must not call provider")) is None

    comparison = industry.read_comparison(_DAY, _DAY, ["close", "pb"])
    assert comparison["state"] == "ready" and comparison["base_date"] == _DAY
    assert len(comparison["industries"]) == len(comparison["industry_rows"]) == 31
    assert comparison["industry_columns"] == ["trade_date", "index_code", "close", "pb"]
    assert {row[1] for row in comparison["benchmark_rows"]} == set(COMPARISON_INDEXES)
    assert industry.read_comparison(_DAY, _DAY, ["pb", "close"], data_version=comparison["data_version"]) == comparison
    mismatch = industry.read_comparison(_DAY, _DAY, ["close"], data_version=comparison["data_version"])
    assert mismatch["state"] == "version_changed"
    assert "industry_rows" not in mismatch
    protected = client.post("/v1/data/research/industry-comparison", headers=roles,
                            json={"start_date": _DAY, "end_date": _DAY, "fields": ["close"]})
    assert protected.status_code == 401

    original_missing_ranges = readiness.index_daily_missing_ranges

    def correct_calendar_during_benchmark_check(symbol, start, end):
        monkeypatch.setattr(readiness, "index_daily_missing_ranges", original_missing_ranges)
        automation.refresh_calendar(_CalendarProvider("20261201"), start_date=_DAY, end_date=_DAY)
        return original_missing_ranges(symbol, start, end)

    monkeypatch.setattr(readiness, "index_daily_missing_ranges", correct_calendar_during_benchmark_check)
    assert prepare_industry_comparison(requirement, **args,
                                       provider_factory=lambda: pytest.fail("no expected provider calls")
                                       ) == "sw2021_calendar_incomplete"
    after_correction = industry.read_comparison(_DAY, _DAY, ["close"])
    assert after_correction["state"] == "partial"
    assert after_correction["missing_industry_dates"] == [_DAY]
    pinned = industry.read_comparison(_DAY, _DAY, ["close", "pb"], data_version=comparison["data_version"])
    assert pinned["state"] == "partial" and pinned["missing_industry_dates"] == [_DAY]
    assert pinned["data_version"] is None and pinned["industry_rows"] == pinned["benchmark_rows"] == []


def test_breadth_uses_base_members_and_explicit_endpoint_evidence() -> None:
    from app.industry_breadth import calculate_breadth

    def member(symbol, start="20261120", end=None):
        return {"ts_code": symbol, "in_date": start, "out_date": end, "l2_code": "x", "l3_code": "y"}

    members = {
        "801010.SI": [
            member("600001.SH", start="20261126"),
            member("600002.SH", end="20261203"),
            member("600003.SH", end="20261126"),
            member("600003.SH", start="20261203"),
            member("600004.SH"),
            member("600005.SH"),
            member("600006.SH"),
            member("600007.SH"),
            member("T00018.SH"),
        ],
        "801020.SI": [member("600007.SH"), member("600008.SH"),
                      {**member("600008.SH"), "l3_code": "other"}],
    }
    securities = {f"60000{n}.SH": ("20261101", None) for n in range(1, 8)}
    securities["600006.SH"] = ("20261101", "20261203")
    initial = ({"600001.SH": 100, "600002.SH": 10, "600004.SH": 10, "600005.SH": 10},
               {"600001.SH": 1, "600002.SH": 1, "600004.SH": 1, "600005.SH": 1}, set())
    final = ({"600001.SH": 52, "600002.SH": 10, "600005.SH": 12},
             {"600001.SH": 2, "600002.SH": 1}, {"600004.SH"})
    result = calculate_breadth(members, securities, initial, final, "20261126", "20261203")
    group = result["801010.SI"]
    assert (group["raw_base_members"], group["base_members"], group["participants"], group["excluded"]) == (7, 5, 2, 3)
    assert group["ineligible_reasons"] == {"ambiguous_membership": 1, "identity_unverified": 1}
    assert group["participation_ratio"] == 2 / 5
    assert (group["up"], group["down"], group["flat"]) == (1, 0, 1)
    assert group["up_ratio"] == 0.5 and group["median_return"] == 0.02
    assert (group["raw_added_by_end"], group["raw_removed_by_end"]) == (1, 1)
    assert (group["added_by_end"], group["removed_by_end"]) == (1, 2)
    assert group["exclusion_reasons"] == {
        "suspended_without_close": 1, "missing_adjustment_factor": 1,
        "outside_listed_lifecycle": 1,
    }
    assert result["801020.SI"]["up_ratio"] is None
    assert result["801020.SI"]["ineligible_reasons"] == {"ambiguous_membership": 2}
    assert result["801020.SI"]["participation_ratio"] is None


def test_breadth_pages_keep_the_requested_historical_version(byq_test_engine, monkeypatch) -> None:
    from app.db import execute
    from app.industry_breadth import METHODOLOGY
    from app.market_readiness import _hash

    store = IndustryMarketDataStore()
    calendar = {"20261126": "a" * 64, "20261127": "b" * 64}
    monkeypatch.setattr(store, "open_sessions", lambda *_args, **_kwargs: calendar)
    code = "801010.SI"

    def persist(marker, imported):
        snapshot = {
            "methodology": METHODOLOGY, "calendar": calendar, "session_dates": sorted(calendar),
            "industries": [{"index_code": code, "industry_name": "行业"}],
            "membership": {code: [{"is_new": "Y"}]},
            "statistics": {code: {"members": [{"symbol": marker}, {"symbol": "600002.SH"}],
                                  "base_members": 2}},
        }
        with byq_test_engine.begin() as connection:
            execute(connection, """INSERT INTO market_sw2021_breadth_snapshots
                (data_version,start_date,end_date,snapshot_json,imported_at)
                VALUES (:version,'20261126','20261127',:snapshot,:imported)""",
                    {"version": _hash(snapshot), "snapshot": snapshot, "imported": imported})

    scope = ("20261126", "20261127")
    assert store.read_breadth(*scope)["state"] == "not_prepared"
    persist("600001.SH", "2026-12-01T00:00:00+00:00")
    first = store.read_breadth(*scope, industry_code=code, limit=1)
    assert first["members"] == [{"symbol": "600001.SH"}] and first["has_more"]
    assert first["membership_coverage"] == first["history_completeness"] == "unverified"
    assert first["industries"][0]["historical_partition"] == "empty"
    assert first["industries"][0]["confirmed_missing_inputs"] == {}
    assert first["historical_partitions_without_rows"] == [code]
    persist("600003.SH", "2026-12-02T00:00:00+00:00")
    latest = store.read_breadth(*scope, industry_code=code, limit=1)
    assert latest["data_version"] != first["data_version"]
    assert latest["members"] == [{"symbol": "600003.SH"}]
    assert store.read_breadth(*scope, industry_code=code, limit=1, data_version=first["data_version"]) == first
    next_page = store.read_breadth(*scope, industry_code=code, offset=1, limit=1, data_version=first["data_version"])
    assert next_page["members"] == [{"symbol": "600002.SH"}] and not next_page["has_more"]
    with pytest.raises(ValueError, match="member page"):
        store.read_breadth(*scope, industry_code=code, offset=1)
    assert store.read_breadth(*scope, data_version=first["data_version"])["state"] == "version_changed"
    calendar["20261127"] = "c" * 64
    assert store.read_breadth(*scope, industry_code=code, data_version=first["data_version"])["state"] == "not_prepared"


@pytest.mark.parametrize(("end_date", "hour", "minute", "expected"), [
    ("2026-12-02", 8, 45, "ready"),
    ("2026-12-03", 8, 45, "not_published"),
    ("2026-12-03", 18, 30, "not_published"),
    ("2026-12-03", 19, 0, "ready"),
    ("2026-12-04", 19, 0, "not_published"),
])
def test_foreground_industry_and_index_history_share_publication_cutoff(
        byq_test_engine, monkeypatch, end_date, hour, minute, expected) -> None:
    from datetime import datetime
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from app import main

    now = datetime(2026, 12, 3, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(main, "datetime", Mock(wraps=datetime, now=Mock(return_value=now)))
    monkeypatch.setattr(main, "_acp_private_scope", lambda _request: {})
    monkeypatch.setattr(main.market_automation_store, "get_config", lambda: {"schedule_time": "19:00"})
    history = Mock(return_value={"state": "ready", "data_version": "d" * 64})
    industry = Mock(return_value={"state": "ready", "data_version": "d" * 64})
    breadth = Mock(return_value={"state": "ready", "data_version": "d" * 64})
    monkeypatch.setattr(main.market_readiness_store, "index_history_query", history)
    monkeypatch.setattr(main.industry_market_data_store, "read_comparison", industry)
    monkeypatch.setattr(main.industry_market_data_store, "read_breadth", breadth)
    monkeypatch.setattr(main.research_data_continuation_store, "read_index_history",
                        lambda _scope, _observation, _payload, read, **_kwargs: read(False))

    client = TestClient(main.app)
    headers = {"x-byq-acp-observation-id": "a" * 32}
    scope = {"start_date": "2026-11-26", "end_date": end_date, "data_version": "d" * 64}
    routes = [
        ("/v1/data/research/index-daily", {"symbols": ["000300.SH", "000905.SH"]}, history),
        ("/v1/data/research/industry-comparison", {"fields": ["close"]}, industry),
        ("/v1/data/research/industry-comparison", {"mode": "breadth", "industry_code": "801010.SI"}, breadth),
    ]
    for route, filters, store_read in routes:
        result = client.post(route, json={**scope, **filters}, headers=headers)
        assert result.status_code == 200
        assert result.json()["state"] == expected
        if expected == "not_published":
            assert result.json()["data_version"] is None
            assert result.json()["start_date"] == "20261126"
            assert result.json()["end_date"] == end_date.replace("-", "")
            assert not result.json().get("rows") and not result.json().get("industry_rows")
            store_read.assert_not_called()
        else:
            assert result.json()["data_version"] == "d" * 64
            store_read.assert_called_once()
    if expected == "not_published":
        monkeypatch.setattr(main.research_data_continuation_store, "read_index_history",
                            lambda _scope, _observation, _payload, read: read(True))
        route, filters, store_read = routes[0]
        reply = client.post(route, json={**scope, **filters}, headers=headers)
        assert reply.json()["state"] == "ready"
        store_read.assert_called_once()


@pytest.mark.parametrize(("kind", "selection"), [
    ("sw2021_comparison", {"fields": ["close", "pb"]}),
    ("sw2021_breadth", {"industry_code": "801010.SI"}),
])
def test_industry_preparation_publication_and_exact_scope(monkeypatch, kind, selection):
    from datetime import datetime
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from app import main

    now = datetime(2026, 12, 3, 8, 45, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(main, "datetime", Mock(wraps=datetime, now=Mock(return_value=now)))
    monkeypatch.setattr(main.market_automation_store, "get_config", lambda: {"schedule_time": "19:00"})
    assess = Mock(return_value={"state": "partial"})
    submit = Mock(return_value=({"demand_id": "industry-demand"}, True))
    monkeypatch.setattr(main.market_readiness_store, "assess", assess)
    monkeypatch.setattr(main.data_demand_store, "submit_conversation_preparation", submit)
    body = {"symbols": ["SW2021"], "start_date": "2026-11-27", "end_date": "2026-12-03", **selection}
    context = {"owner_principal": "ordinary", "workspace_id": "work"}
    options = {"kind": kind, "idempotency_key": "industry-test", "on_submit": None}
    result, created = main._submit_conversation_industry_preparation(body, context, **options)
    assert not created and result["status"] == "not_published"
    assess.assert_not_called()
    submit.assert_not_called()
    historical = {**body, "end_date": "2026-12-02"}
    assert main._submit_conversation_industry_preparation(historical, context, **options)[1] is True
    scope = submit.call_args.kwargs["scope"]
    assert scope == {
        "asset_type": "industry", "capability_id": kind, "symbols": ["SW2021"], "use_case": "research",
        "start_date": "20261127", "end_date": "20261202", **selection,
    }
    assert submit.call_args.kwargs["requirement"]["kind"] == kind
    assert assess.call_args.kwargs["projection_scope"] == scope
    with pytest.raises(ValueError, match="only SW2021"):
        main._submit_conversation_industry_preparation({**historical, "symbols": ["000300.SH"]}, context, **options)
    if kind == "sw2021_breadth":
        without_selection = {key: val for key, val in historical.items() if key != "industry_code"}
        with pytest.raises(ValueError, match="explicit industry_code"):
            main._submit_conversation_industry_preparation(without_selection, context, **options)
        main._submit_conversation_industry_preparation({**without_selection, "industry_code": None}, context, **options)
        assert "industry_code" not in submit.call_args.kwargs["scope"]
        main._submit_conversation_industry_preparation({**without_selection, "industry_code": "aggregate"}, context, **options)
        assert "industry_code" not in submit.call_args.kwargs["scope"]


def test_verified_comparison_metrics_keep_bases_and_units_distinct():
    from app.industry_market_data import _comparison_metrics
    dates = ["20261217", "20261218", "20261221", "20261222", "20261223"]
    rows = {d: {"rows": [{"index_code": "A", "close": c, "amount_ten_thousand_cny": a}]}
            for d, c, a in zip(dates, [50, 80, 100, 99, 110], [100000, 200000, 150000, 300000, 450000])}
    bench = {(d, "B"): {"close": 100} for d in dates}
    report = _comparison_metrics(dates, rows, bench, ["close", "amount_ten_thousand_cny"])
    assert report["turnover"]["unit"] == "亿元"
    assert report["turnover"]["rows"] == [["A", 10, 45, 15, 30]]
    assert _comparison_metrics(dates, rows, bench, ["close"])["turnover"] is None
    assert report["previous_sessions"] == dates[:2]
    assert report["latest_sessions"] == dates[2:]
    assert report["rows"] == [["A", 120, 10, 37.5, 350, 100], ["B", 0, 0, 0, None, None]]
    assert _comparison_metrics(dates, rows, bench, ["close"])["rows"][0][-2:] == [None, None]
    assert _comparison_metrics(dates, rows, bench, ["pb"]) is None
    assert _comparison_metrics(dates[-1:], rows, bench, ["close"])["rows"][0][1:] == [None]*5


def test_all_benchmark_wins_are_specific_to_each_base():
    from app.industry_market_data import _comparison_metrics
    dates = ["20261218", "20261221", "20261222"]
    rows = {d: {"rows": [{"index_code": "A", "close": c}]} for d, c in zip(dates, [90, 100, 97])}
    bench = {(d, code): {"close": 100 if d != dates[-1] else end}
             for d in dates for code, end in zip(COMPARISON_INDEXES, [99, 97, 96])}
    wins = _comparison_metrics(dates, rows, bench, ["close"])["above_all_three_benchmarks"]
    assert wins == {"window_return": ["A"], "latest_first_close_return": [], "previous_last_close_return": ["A"]}
    assert not _comparison_metrics(dates, rows, {}, ["close"])["above_all_three_benchmarks"]


def test_long_industry_projection_preserves_cross_segment_returns_and_gaps(byq_test_engine, monkeypatch):
    from datetime import date, timedelta
    from app.industry_preparation import industry_conversation_scope

    industry, readiness, automation = IndustryMarketDataStore(), MarketReadinessStore(), MarketAutomationStore()
    codes = [f"{801010 + i * 10}.SI" for i in range(31)]
    dates = [(date(2024, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(75)]
    calls = []

    class Provider:
        def fetch_trading_calendar(self, request):
            first, last = dates.index(request.start_date), dates.index(request.end_date)
            assert last - first < 60
            days = tuple(TradingSession(dates[i], True, dates[i-1] if i else "20231229")
                         for i in range(first, last+1))
            return TradingCalendarResult(days, _proof("trade_cal", len(days)))

        def fetch_sw2021_level1(self):
            return SwIndustryCatalogue(tuple(SwIndustry(code, code) for code in codes), _proof("index_classify", 31))

        def fetch_sw2021_level1_range(self, code, start, end):
            assert start == dates[0] and end == dates[-1]
            calls.append(code)
            bars = tuple(SwIndustryDailyBar(code, d, 50 if i == 20 else 100 + i, 200.0, 2.0, 1.0)
                         for i, d in enumerate(dates))
            return SwIndustryDailyResult(bars, _proof("sw_daily", len(dates)))

        def fetch_index_daily(self, symbol, start, end):
            assert start == dates[0] and end == dates[-1]
            return IndexDailyResult(tuple(IndexDailyBar(
                symbol, day, 100.0, 102.0, 99.0, 101.0, 100.0, 1.0, 1.0, 1000.0, 100000.0,
            ) for day in dates), _proof("index_daily", len(dates)))

    params = {"start_date": dates[0], "end_date": dates[-1], "symbols": ["SW2021"], "fields": ["close"]}
    scope, req = industry_conversation_scope("sw2021_comparison", params)
    args = {"automation": automation, "readiness": readiness, "industry": industry}
    assert industry.assess_conversation(req, scope)["state"] == "calendar_incomplete"

    class Interrupted(Exception):
        pass

    def stop_after_one_segment(done, total, unit):
        if unit == "sessions" and done == 20:
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr("app.research_progress.checkpoint", stop_after_one_segment)
        with pytest.raises(Interrupted):
            prepare_industry_comparison(req, **args, provider_factory=Provider)
    partial = industry.assess_conversation(req, scope)
    assert partial["required_session_count"] == 75
    assert partial["missing_count"] == 55 * 31 + 75 * 3
    assert prepare_industry_comparison(req, **args, provider_factory=Provider) is None
    assert calls == codes
    result = industry.read_comparison(dates[0], dates[-1], ["close"])
    assert result["coverage"]["verified_sessions"] == 75 and result["coverage"]["segment_count"] == 4
    assert result["session_dates"] == [dates[0], dates[-1]]
    assert len(result["industry_rows"]) == 62 and len(result["benchmark_rows"]) == 6
    assert result["comparison_metrics"]["rows"][0][1] == 74
    assert result["comparison_metrics"]["risk"]["rows"][0][1] == pytest.approx(-57.98, abs=0.01)
    assert result["comparison_metrics"]["turnover"] is None
    assessment = industry.assess_conversation(req, scope)
    assert assessment["required_session_count"] == 75 and assessment["missing_count"] == 0
    assert assessment["ready_input_sha256"] == result["data_version"]
    assert industry.read_comparison(dates[0], dates[-1], ["close"], data_version=result["data_version"]) == result
    assert prepare_industry_comparison(req, **args, provider_factory=lambda: pytest.fail("cache miss")) is None
    with byq_test_engine.begin() as connection:
        from app.db import execute
        execute(connection, "DELETE FROM market_sw2021_level1_sessions WHERE trade_date=:day", {"day": dates[31]})
    broken = industry.read_comparison(dates[0], dates[-1], ["close"], data_version=result["data_version"])
    assert broken["state"] == "partial" and broken["data_version"] is None
    assert broken["comparison_metrics"] is None and broken["industry_rows"] == []
    assert industry.assess_conversation(req, scope)["missing_count"] == 31


def test_stale_generation_cannot_publish_industry_pages_sessions_or_breadth(byq_test_engine, monkeypatch):
    from app.db import execute
    from app.industry_preparation import industry_preparation_requirement
    from app.market_automation import RepairLeaseLost
    from app.research_progress import track_repair

    store, automation = IndustryMarketDataStore(), MarketAutomationStore()
    requirement = industry_preparation_requirement({
        "scope_kind": "sw2021_comparison", "start_date": _DAY, "end_date": _DAY,
    })
    automation.request_data_repair(requirement=requirement, requested_by="research-preparation:fixture")
    claim = automation.claim_data_repair()
    automation.refresh_calendar(_CalendarProvider(), start_date=_DAY, end_date=_DAY)
    calendar = store.open_sessions(_DAY, _DAY)
    catalogue = SwIndustryCatalogue(
        tuple(SwIndustry(f"{801010 + i * 10}.SI", f"行业{i}") for i in range(31)),
        _proof("index_classify", 31),
    )
    bars = tuple(SwIndustryDailyBar(item.index_code, _DAY, 100.0, 50.0, 10.0, 2.0)
                 for item in catalogue.industries)
    with track_repair(automation, claim):
        before = store.import_session(_DAY, catalogue, SwIndustryDailyResult(bars, _proof("sw_daily", 31)))

    class Provider:
        def fetch_sw2021_level1(self):
            return catalogue

        def fetch_sw2021_level1_range(self, code, start, end):
            with byq_test_engine.begin() as connection:
                execute(connection, """UPDATE market_data_repair_requests SET repair_generation=repair_generation+1
                    WHERE request_id=:id""", {"id": claim["request_id"]})
            return SwIndustryDailyResult((bars[0],), _proof("sw_daily", 1))

    provider = Provider()
    monkeypatch.setattr("app.industry_breadth.prepare_breadth_snapshot", lambda *args: {"calendar": calendar})
    with track_repair(automation, claim):
        with pytest.raises(RepairLeaseLost):
            store.range_input(provider, bars[0].index_code, [_DAY], calendar)
        with pytest.raises(RepairLeaseLost):
            store.import_session(_DAY, catalogue, SwIndustryDailyResult(
                (replace(bars[0], close=200.0), *bars[1:]), _proof("sw_daily", 31)))
        with pytest.raises(RepairLeaseLost):
            store.prepare_breadth(_DAY, _DAY, calendar, provider)
    assert store.latest_session(_DAY)["data_version"] == before["data_version"]
    assert not store._execute("SELECT 1 FROM market_sw2021_range_pages")
    assert not store._execute("SELECT 1 FROM market_sw2021_breadth_snapshots")

def test_breadth_quality_lifecycle_transfers_and_overlaps():
    from app.industry_breadth import membership_checks

    def member(symbol, entered, removed=None):
        return {"ts_code": symbol, "in_date": entered, "out_date": removed}

    rows = {
        "A": [member("a", "20260101"), member("b", "20260101", "20260115"),
              member("c", "20260101", "20260116"), member("d", "20260101", "20260115"),
              member("e", "20260101", "20260105"), member("f", "20260121")],
        "B": [member("b", "20260115"), member("c", "20260115"), member("d", "20260117")],
    }
    lifecycle = {s: ("20251201", None) for s in "bcdef"}
    lifecycle["a"] = ("20260111", "20260120")
    lifecycle["b"] = ("20251201", "20260115")
    result = membership_checks(rows, lifecycle, "20260110", "20260120")
    assert result["A"]["a"] == {"entered_before_listing", "active_after_delisting"}
    assert result["A"]["b"] == {"transferred_out"}
    assert result["B"]["b"] == {"transferred_in", "active_after_delisting", "empty_effective_interval"}
    assert result["A"]["c"] == result["B"]["c"] == {"overlap"}
    assert result["A"]["d"] == result["B"]["d"] == {"interval_gap"}
    assert "e" not in result["A"] and "f" not in result["A"]


def test_breadth_quality_from_snapshot_only(byq_test_engine, monkeypatch):
    from app.db import execute
    from app.industry_breadth import METHODOLOGY
    from app.market_readiness import _hash

    store = IndustryMarketDataStore()
    calendar = {"20261126": "a" * 64, "20261127": "b" * 64}
    monkeypatch.setattr(store, "open_sessions", lambda *_args, **_kwargs: calendar)
    code, symbol = "801010.SI", "600001.SH"
    snapshot = {
        "methodology": METHODOLOGY, "calendar": calendar, "session_dates": sorted(calendar),
        "industries": [{"index_code": code, "industry_name": "行业"}],
        "membership": {code: [{"is_new": "Y", "ts_code": symbol, "in_date": "20261001", "out_date": None}]},
        "statistics": {code: {"members": [{"symbol": symbol, "in_date": "20261001",
                                          "exclusion_reason": "outside_listed_lifecycle"}],
                              "exclusion_reasons": {"outside_listed_lifecycle": 1, "missing_close": 2}}},
        "security_lifecycle": {symbol: ["20261127", None]},
        "security_names": {symbol: "示例"},
    }
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO market_sw2021_breadth_snapshots
            (data_version,start_date,end_date,snapshot_json)
            VALUES (:version,'20261126','20261127',:snapshot)""",
                {"version": _hash(snapshot), "snapshot": snapshot})
    aggregate = store.read_breadth(*sorted(calendar))
    group = aggregate["industries"][0]
    assert "members" not in aggregate and "members" not in group
    assert group["historical_partition"] == "empty"
    assert group["membership_checks"] == {"entered_before_listing": 1}
    assert group["confirmed_missing_inputs"] == {"missing_close": 2}
    detail = store.read_breadth(*sorted(calendar), industry_code=code)["members"][0]
    assert detail["checks"] == ["entered_before_listing"]
    assert (detail["list_date"], detail["delist_date"], detail["name"]) == ("20261127", None, "示例")

def test_breadth_separates_observed_dates_from_effective_membership():
    from app.industry_breadth import calculate_breadth, membership_checks

    symbols = [f"60000{n}.SH" for n in range(1, 6)]
    rows = {"A": [{"ts_code": s, "in_date": "20260101", "out_date": "20260115" if i == 2 else None,
                   "l2_code": "x", "l3_code": "y"} for i, s in enumerate(symbols)]}
    lifecycle = dict(zip(symbols, [
        ("20260110", None), ("20260120", None), ("20260115", None),
        ("20260102", "20260110"), ("20260102", "20260120"),
    ]))
    obs = ({s: 10 for s in symbols}, {s: 1 for s in symbols}, set())
    stats = calculate_breadth(rows, lifecycle, obs, obs, "20260110", "20260120")["A"]
    assert stats["raw_base_members"] == 5 and stats["raw_end_members"] == 4
    assert stats["base_members"] == stats["end_members"] == 2
    assert stats["added_by_end"] == stats["removed_by_end"] == 1
    assert stats["participants"] == stats["excluded"] == 1
    assert stats["ineligible_at_base"] == 3
    assert stats["ineligible_reasons"] == {"not_yet_listed": 1, "already_delisted": 1, "empty_effective_interval": 1}
    details = stats["members"]
    assert details[1]["eligible_at_end"] and not details[1]["eligible_at_base"]
    assert details[1]["in_date"] == "20260101" and details[1]["effective_in_date"] == "20260120"
    assert details[2]["effective_in_date"] is None and details[2]["return"] is None
    assert details[4]["effective_out_date"] == "20260120" and details[4]["out_date"] is None
    assert "empty_effective_interval" in membership_checks(rows, lifecycle, "20260110", "20260120")["A"][symbols[2]]


def test_legacy_breadth_projection_never_changes_pinned_statistics(byq_test_engine, monkeypatch):
    from app.db import execute
    from app.industry_breadth import LEGACY_METHODOLOGY, METHODOLOGY
    from app.market_readiness import _hash

    store = IndustryMarketDataStore()
    calendar = {"20261126": "a" * 64, "20261127": "b" * 64}
    monkeypatch.setattr(store, "open_sessions", lambda *_args, **_kwargs: calendar)
    code, symbol = "801010.SI", "600001.SH"
    snapshot = {
        "methodology": LEGACY_METHODOLOGY, "calendar": calendar, "session_dates": sorted(calendar),
        "industries": [{"index_code": code, "industry_name": "行业"}],
        "membership": {code: [{"is_new": "Y", "ts_code": symbol, "in_date": "20261001", "out_date": None,
                               "l2_code": "x", "l3_code": "y"}]},
        "statistics": {code: {"members": [{"symbol": symbol, "in_date": "20261001",
                                          "exclusion_reason": "outside_listed_lifecycle"}],
                              "base_members": 1, "exclusion_reasons": {"outside_listed_lifecycle": 1}}},
        "security_lifecycle": {symbol: ["20261127", None]},
        "member_session_inputs": {day: {"close": {}, "adj_factor": {}, "suspended": []} for day in calendar},
    }
    sha = _hash(snapshot)
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO market_sw2021_breadth_snapshots
            (data_version,start_date,end_date,snapshot_json)
            VALUES (:version,'20261126','20261127',:snapshot)""", {"version": sha, "snapshot": snapshot})
    pinned = _hash({"kind": "sw2021-breadth", "input_version": sha, "industry_code": code})
    historical = store.read_breadth(*sorted(calendar), industry_code=code, data_version=pinned)
    assert historical["data_version"] == pinned and historical["methodology"] == LEGACY_METHODOLOGY
    assert historical["industries"][0]["base_members"] == 1
    assert "effective_in_date" not in historical["members"][0]
    derived = store.read_breadth(*sorted(calendar), industry_code=code)
    assert derived["source_methodology"] == LEGACY_METHODOLOGY and derived["methodology"] == METHODOLOGY
    group = derived["industries"][0]
    assert (group["raw_base_members"], group["base_members"], group["added_by_end"]) == (1, 0, 1)
    assert derived["members"][0]["effective_in_date"] == "20261127"
    assert derived["data_version"] != pinned
    assert store.read_breadth(*sorted(calendar), industry_code=code, data_version=derived["data_version"]) == derived
    assert store.read_breadth(*sorted(calendar), data_version=derived["data_version"])["state"] == "version_changed"
