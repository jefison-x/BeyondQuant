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
    automation.complete_data_repair(request_id, error=result)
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
    assert (group["base_members"], group["participants"], group["excluded"]) == (7, 2, 5)
    assert (group["up"], group["down"], group["flat"]) == (1, 0, 1)
    assert group["up_ratio"] == 0.5 and group["median_return"] == 0.02
    assert (group["added_by_end"], group["removed_by_end"]) == (1, 1)
    assert group["exclusion_reasons"] == {
        "suspended_without_close": 1, "missing_adjustment_factor": 1,
        "outside_listed_lifecycle": 1, "ambiguous_membership": 1, "identity_unverified": 1,
    }
    assert result["801020.SI"]["up_ratio"] is None
    assert result["801020.SI"]["exclusion_reasons"] == {"ambiguous_membership": 2}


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
    assert first["membership_coverage"] == "partial"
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
