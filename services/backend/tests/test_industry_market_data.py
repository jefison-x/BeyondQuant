from dataclasses import replace

import pytest

from app.data_provider import (
    Provenance, SwIndustry, SwIndustryCatalogue, SwIndustryDailyBar, SwIndustryDailyResult,
    TradingCalendarResult, TradingSession,
)
from app.industry_market_data import IndustryMarketDataStore
from app.market_automation import MarketAutomationStore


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
