from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.data_provider import (
    FundBasicItem,
    FundBasicResult,
    FundDailyBar,
    FundDailyResult,
    FundNavResult,
    FundNavRow,
    FundShareResult,
    FundShareRow,
    IndexDailyBar,
    IndexDailyResult,
    Provenance,
    TradingCalendarResult,
    TradingSession,
)
from app.fund_research import (
    ETF_PRICE_SHARE_KIND,
    FUND_NAV_KIND,
    ETF_BENCHMARK,
    ETF_SYMBOL,
    FUND_NAV_SYMBOL,
    FundResearchStore,
    fund_preparation_requirement,
)
from app.industry_market_data import IndustryMarketDataStore
from app.market_automation import MarketAutomationStore


_START = "20261201"
_END = "20261203"


def _proof(endpoint: str, count: int) -> Provenance:
    return Provenance("tushare", endpoint, (str(len(endpoint) % 10) * 64),
                      "2026-12-04T02:00:00+00:00", False, count)


def test_fund_requirement_is_closed_bounded_and_canonical() -> None:
    requirement = fund_preparation_requirement({
        "scope_kind": FUND_NAV_KIND, "start_date": "2026-12-01", "end_date": _END,
    })
    assert requirement["kind"] == FUND_NAV_KIND
    assert requirement["start_date"] == _START
    assert requirement["end_date"] == _END
    assert len(requirement["requirement_sha256"]) == 64

    query = {"scope_kind": FUND_NAV_KIND, "start_date": _START, "end_date": _END}
    assert fund_preparation_requirement({**query, "symbol": FUND_NAV_SYMBOL}) == requirement
    for wrong in (ETF_SYMBOL, None, ""):
        with pytest.raises(ValueError, match="fund symbol"):
            fund_preparation_requirement({**query, "symbol": wrong})
    with pytest.raises(ValueError, match="only scope_kind"):
        fund_preparation_requirement({**query, "symbols": [FUND_NAV_SYMBOL]})
    with pytest.raises(ValueError, match="at most 60"):
        fund_preparation_requirement({
            "scope_kind": ETF_PRICE_SHARE_KIND, "start_date": "20261001", "end_date": _END,
        })
    with pytest.raises(ValueError, match="scope_kind"):
        fund_preparation_requirement({"scope_kind": "all_funds", "start_date": _START, "end_date": _END})


class _Provider:
    def __init__(self, *, missing_share: bool = False):
        self.missing_share = missing_share

    def fetch_trading_calendar(self, request):
        first = date.fromisoformat(f"{request.start_date[:4]}-{request.start_date[4:6]}-{request.start_date[6:]}")
        last = date.fromisoformat(f"{request.end_date[:4]}-{request.end_date[4:6]}-{request.end_date[6:]}")
        days = []
        previous_open = first - timedelta(days=1)
        current = first
        while current <= last:
            compact = current.strftime("%Y%m%d")
            opened = current.weekday() < 5
            days.append(TradingSession(compact, opened, previous_open.strftime("%Y%m%d")))
            if opened:
                previous_open = current
            current += timedelta(days=1)
        return TradingCalendarResult(tuple(days), _proof("trade_cal", len(days)))

    def fetch_fund_basic(self, request):
        symbol = request.ts_code
        return FundBasicResult((FundBasicItem(
            symbol, "隔离测试基金", "index", request.market, "L", None, None, None,
        ),), _proof("fund_basic", 1))

    def fetch_fund_nav(self, request):
        assert request.ts_code == FUND_NAV_SYMBOL
        return FundNavResult((
            FundNavRow(FUND_NAV_SYMBOL, "20261201", 1.0, 1.0, 1.0, "20261201"),
            FundNavRow(FUND_NAV_SYMBOL, "20261202", 0.9, 0.9, 0.9, "20261203"),
            FundNavRow(FUND_NAV_SYMBOL, "20261203", 1.1, 1.1, 1.1, "20261203"),
        ), _proof("fund_nav", 3))

    def fetch_fund_daily(self, request):
        assert request.ts_code == ETF_SYMBOL
        return FundDailyResult(tuple(FundDailyBar(
            ETF_SYMBOL, day, close, close, close, close, 100.0, 1000.0,
        ) for day, close in (("20261201", 100.0), ("20261202", 101.0), ("20261203", 99.0))),
            _proof("fund_daily", 3))

    def fetch_fund_share(self, request):
        assert request.ts_code == ETF_SYMBOL
        values = (
            ("20261201", 500.0), ("20261202", 510.0), ("20261203", 480.0),
        )
        if self.missing_share:
            values = values[:1] + values[2:]
        return FundShareResult(tuple(FundShareRow(ETF_SYMBOL, day, count) for day, count in values),
                               _proof("fund_share", len(values)))

    def fetch_index_daily(self, symbol, start, end):
        assert symbol == ETF_BENCHMARK and start == _START and end == _END
        return IndexDailyResult(tuple(IndexDailyBar(
            ETF_BENCHMARK, day, close, close, close, close, close, 0.0, 0.0, 100.0, 1000.0,
        ) for day, close in (("20261201", 1000.0), ("20261202", 1010.0), ("20261203", 1020.0))),
            _proof("index_daily", 3))


def _prepare(stores, requirement, *, provider=None, expected_status=None):
    research, calendar, automation = stores
    provider = provider or _Provider()
    error = research.prepare(
        requirement,
        automation=automation,
        calendar=calendar,
        provider_factory=lambda: provider,
    )
    assert error == expected_status
    return provider


def test_nav_end_of_day_visibility_and_metrics_are_versioned(byq_test_engine) -> None:
    research, calendar, automation = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
    try:
        requirement = fund_preparation_requirement({
            "scope_kind": FUND_NAV_KIND, "start_date": _START, "end_date": _END,
        })
        _prepare((research, calendar, automation), requirement)

        cutoff_read = research.read(requirement, calendar=calendar, as_of_date="20261202")
        assert cutoff_read["state"] == "insufficient_observations"
        assert cutoff_read["metrics"]["return_ratio"] is None
        assert cutoff_read["missing_nav_dates"] == ["20261202"]
        assert cutoff_read["unpublished_nav_dates"] == ["20261202"]
        assert cutoff_read["visible_nav_count"] == 1
        assert cutoff_read["comparison_note"] is None
        assert cutoff_read["visibility"] == "end_of_day"
        assert "公告时刻和历史修订链未核验" in cutoff_read["visibility_note"]

        ready = research.read(requirement, calendar=calendar, as_of_date=_END)
        assert ready["state"] == "ready"
        assert ready["metrics"]["return_ratio"] == pytest.approx(0.1)
        assert ready["metrics"]["maximum_drawdown_ratio"] == pytest.approx(-0.1)
        assert ready["metrics"]["maximum_drawdown_peak_date"] == "20261201"
        assert ready["metrics"]["maximum_drawdown_trough_date"] == "20261202"
        assert ready["visible_nav_count"] == 3
        assert "净值 1.1 高于最大回撤起点 20261201 的净值 1.0" in ready["comparison_note"]
        assessed = research.assess_conversation(requirement, calendar=calendar)
        assert assessed["state"] == "ready" and assessed["ready_input_sha256"] == ready["data_version"]
        assert research.read(
            requirement, calendar=calendar, as_of_date=_END,
            nav_basis="adj_nav", data_version=ready["data_version"],
        )["state"] == "version_changed"
        today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
        with pytest.raises(ValueError, match="completed historical"):
            research.read(requirement, calendar=calendar, as_of_date=today)
    finally:
        research.close()
        calendar.close()
        automation.close()


def test_fund_assessment_prioritizes_known_unpublished_over_other_missing_rows(byq_test_engine):
    class MixedGapProvider(_Provider):
        def fetch_fund_nav(self, request):
            rows = super().fetch_fund_nav(request).rows
            return FundNavResult((rows[0], replace(rows[1], ann_date="20261204")), _proof("fund_nav", 2))

    research, calendar, automation = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
    try:
        requirement = fund_preparation_requirement({
            "scope_kind": FUND_NAV_KIND, "start_date": _START, "end_date": _END,
        })
        assert research.prepare(
            requirement, calendar=calendar, automation=automation, provider_factory=MixedGapProvider,
        ) == "fund_coverage_incomplete"
        result = research.assess_conversation(requirement, calendar=calendar)
        assert result["state"] == "not_published" and result["missing_count"] == 2
    finally:
        research.close()
        calendar.close()
        automation.close()


def test_etf_metrics_use_common_dates_and_separate_share_change(byq_test_engine) -> None:
    research, calendar, automation = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
    try:
        requirement = fund_preparation_requirement({
            "scope_kind": ETF_PRICE_SHARE_KIND, "start_date": _START, "end_date": _END,
        })
        _prepare((research, calendar, automation), requirement)
        result = research.read(requirement, calendar=calendar)
        assert result["state"] == "ready"
        assert research.assess_conversation(requirement, calendar=calendar) == {
            "state": "ready", "required_session_count": 3, "required_cell_count": 9, "missing_count": 0,
            "ready_input_sha256": result["data_version"],
        }
        assert result["symbol"] == ETF_SYMBOL and result["benchmark_symbol"] == ETF_BENCHMARK
        assert result["price_common_dates"] == [_START, "20261202", _END]
        assert result["metrics"]["etf_price_return_ratio"] == pytest.approx(-0.01)
        assert result["metrics"]["benchmark_price_return_ratio"] == pytest.approx(0.02)
        assert result["metrics"]["share_change_ten_thousand"] == pytest.approx(-20.0)
        assert result["metrics"]["share_change_ratio"] == pytest.approx(-0.04)
        assert result["price_return_includes_dividend_reinvestment"] is False
        assert result["share_change_is_cash_flow"] is False
    finally:
        research.close()
        calendar.close()
        automation.close()


def test_share_gap_does_not_suppress_complete_price_comparison(byq_test_engine) -> None:
    research, calendar, automation = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
    try:
        requirement = fund_preparation_requirement({
            "scope_kind": ETF_PRICE_SHARE_KIND, "start_date": _START, "end_date": _END,
        })
        provider = _Provider(missing_share=True)
        assert _prepare((research, calendar, automation), requirement, provider=provider,
                        expected_status="fund_coverage_incomplete") is provider
        result = research.read(requirement, calendar=calendar)
        assert result["state"] == "partial"
        assessment = research.assess_conversation(requirement, calendar=calendar)
        assert assessment["state"] == "partial" and assessment["missing_count"] == 1
        assert result["price_common_dates"] == [_START, "20261202", _END]
        assert result["metrics"]["etf_price_return_ratio"] == pytest.approx(-0.01)
        assert result["metrics"]["benchmark_price_return_ratio"] == pytest.approx(0.02)
        assert result["metrics"]["share_change_ten_thousand"] is None
        assert result["metrics"]["share_change_ratio"] is None
    finally:
        research.close()
        calendar.close()
        automation.close()


def test_calendar_revision_blocks_projection_but_keeps_old_snapshot(byq_test_engine) -> None:
    research, calendar, automation = FundResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()
    try:
        requirement = fund_preparation_requirement({
            "scope_kind": FUND_NAV_KIND, "start_date": _START, "end_date": _END,
        })
        _prepare((research, calendar, automation), requirement)
        ready = research.read(requirement, calendar=calendar, as_of_date=_END)

        class RevisedCalendarProvider(_Provider):
            def fetch_trading_calendar(self, request):
                result = super().fetch_trading_calendar(request)
                return TradingCalendarResult(tuple(
                    replace(item, previous_open_date="20261127")
                    if item.trade_date == "20261202" else item
                    for item in result.sessions
                ), result.provenance)

        automation.refresh_calendar(
            RevisedCalendarProvider(), start_date=_START, end_date=_END, only_missing=False,
        )
        stale = research.read(
            requirement, calendar=calendar, as_of_date=_END, data_version=ready["data_version"],
        )
        assert stale["state"] == "calendar_changed"
        assert stale["snapshot_version"] == ready["snapshot_version"]
        assert research._fetch_one(
            "SELECT count(*) AS count FROM market_fund_research_snapshots"
        )["count"] == 1
    finally:
        research.close()
        calendar.close()
        automation.close()
