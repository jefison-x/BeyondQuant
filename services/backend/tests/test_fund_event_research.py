from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.data_provider import (
    FundAdjResult,
    FundAdjRow,
    FundBasicItem,
    FundBasicResult,
    FundDailyBar,
    FundDailyResult,
    FundDivResult,
    FundDivRow,
    FundPortfolioRequest,
    FundPortfolioResult,
    FundPortfolioRow,
    FundShareResult,
    FundShareRow,
    Provenance,
    TradingCalendarResult,
    TradingSession,
)
from app.fund_event_research import (
    DIVIDEND_ANNOUNCEMENT_DATE,
    DIVIDEND_KIND,
    DIVIDEND_SYMBOL,
    HOLDINGS_ANNOUNCEMENT_DATE,
    HOLDINGS_KIND,
    HOLDINGS_REPORT_DATE,
    HOLDINGS_SYMBOL,
    SPLIT_END_DATE,
    SPLIT_EX_DATE,
    SPLIT_KIND,
    SPLIT_REGISTRATION_DATE,
    SPLIT_START_DATE,
    SPLIT_SYMBOL,
    FundEventResearchStore,
    _OFFICIAL_HOLDINGS,
    fund_event_preparation_requirement,
)
from app.industry_market_data import IndustryMarketDataStore
from app.market_automation import MarketAutomationStore


_SPLIT_DATES = (
    "20260629", "20260630", "20260701", "20260702",
    "20260703", "20260706", "20260707", "20260708",
)


def _proof(endpoint: str, count: int) -> Provenance:
    return Provenance("tushare", endpoint, (str(len(endpoint) % 10) * 64),
                      "2026-12-04T02:00:00+00:00", False, count)


def _requirement(kind: str) -> dict[str, str]:
    dates = {
        HOLDINGS_KIND: (HOLDINGS_REPORT_DATE, HOLDINGS_REPORT_DATE),
        DIVIDEND_KIND: (DIVIDEND_ANNOUNCEMENT_DATE, DIVIDEND_ANNOUNCEMENT_DATE),
        SPLIT_KIND: (SPLIT_START_DATE, SPLIT_END_DATE),
    }
    start, end = dates[kind]
    return fund_event_preparation_requirement({
        "scope_kind": kind, "start_date": start, "end_date": end,
    })


def test_requirement_accepts_only_the_three_fixed_event_windows() -> None:
    for kind in (HOLDINGS_KIND, DIVIDEND_KIND, SPLIT_KIND):
        req = _requirement(kind)
        assert req["kind"] == kind
        assert len(req["requirement_sha256"]) == 64
    with pytest.raises(ValueError, match="exact approved"):
        fund_event_preparation_requirement({
            "scope_kind": SPLIT_KIND, "start_date": "20260630", "end_date": SPLIT_END_DATE,
        })
    with pytest.raises(ValueError, match="fund symbol"):
        fund_event_preparation_requirement({
            "scope_kind": HOLDINGS_KIND, "start_date": HOLDINGS_REPORT_DATE,
            "end_date": HOLDINGS_REPORT_DATE, "symbol": "any-fund",
        })


class _EventProvider:
    def __init__(self, *, factor_ratio: float = 2.0, missing_factor: str | None = None,
                 missing_close: str | None = None):
        self.factor_ratio = factor_ratio
        self.missing_factor = missing_factor
        self.missing_close = missing_close

    def fetch_trading_calendar(self, request):
        first = datetime.strptime(request.start_date, "%Y%m%d").date()
        last = datetime.strptime(request.end_date, "%Y%m%d").date()
        current = first
        previous_open = first - timedelta(days=1)
        rows: list[TradingSession] = []
        while current <= last:
            day = current.strftime("%Y%m%d")
            opened = current.weekday() < 5
            rows.append(TradingSession(day, opened, previous_open.strftime("%Y%m%d")))
            if opened:
                previous_open = current
            current += timedelta(days=1)
        return TradingCalendarResult(tuple(rows), _proof("trade_cal", len(rows)))

    def fetch_fund_basic(self, request):
        return FundBasicResult((FundBasicItem(
            request.ts_code, "隔离基金", "index", request.market, "L", None, None, None,
        ),), _proof("fund_basic", 1))

    def fetch_fund_portfolio(self, request: FundPortfolioRequest):
        assert request.ts_code == HOLDINGS_SYMBOL and request.period == HOLDINGS_REPORT_DATE
        rows = []
        for group in _OFFICIAL_HOLDINGS.values():
            for position in group:
                rows.append(FundPortfolioRow(
                    HOLDINGS_SYMBOL, HOLDINGS_ANNOUNCEMENT_DATE, HOLDINGS_REPORT_DATE,
                    str(position["symbol"]), float(position["market_value_cny"]),
                    float(position["amount"]), 8.89, None,
                ))
        # A later report version for the same period is intentionally excluded
        # from the approved projection and is never copied into its snapshot.
        rows.append(FundPortfolioRow(
            HOLDINGS_SYMBOL, "20250331", HOLDINGS_REPORT_DATE, "600000.SH", 1_000_000.0,
            100_000.0, 0.1, None,
        ))
        return FundPortfolioResult(tuple(rows), _proof("fund_portfolio", len(rows)))

    def fetch_fund_div(self, request):
        assert request.ts_code == DIVIDEND_SYMBOL and request.ann_date == DIVIDEND_ANNOUNCEMENT_DATE
        rows = (
            FundDivRow(DIVIDEND_SYMBOL, "20260116", "20260116", "20251231", "20260120",
                       "20260121", "20260126", 0.143, None, None),
            FundDivRow(DIVIDEND_SYMBOL, "20260116", "20260116", "20251231", "20260120",
                       "20260121", "20260126", 0.143, None, "20260121"),
        )
        # Symbol-wide source count includes older events, but only the exact
        # announcement cohort is retained and its count is sanitized.
        return FundDivResult(rows, _proof("fund_div", 32))

    def fetch_fund_daily(self, request):
        assert request.ts_code == SPLIT_SYMBOL
        rows = []
        for day in _SPLIT_DATES:
            if day == "20260702":
                close = 2.70
            elif day == SPLIT_EX_DATE:
                close = 1.350 * (1 - 0.014074)
            else:
                close = 2.50
            if day == self.missing_close:
                close = None
            pre_close = 1.350 if day == SPLIT_EX_DATE else (close or 2.50)
            pct = None if close is None else (close / pre_close - 1) * 100
            rows.append(FundDailyBar(
                SPLIT_SYMBOL, day, close, close, close, close, 100.0, 1000.0,
                pre_close, pct,
            ))
        return FundDailyResult(tuple(rows), _proof("fund_daily", len(rows)))

    def fetch_fund_share(self, request):
        assert request.ts_code == SPLIT_SYMBOL
        shares = {
            "20260629": 98.0, "20260630": 99.0, "20260701": 100.0,
            "20260702": 200.0, "20260703": 201.0, "20260706": 202.0,
            "20260707": 203.0, "20260708": 204.0,
        }
        return FundShareResult(tuple(FundShareRow(SPLIT_SYMBOL, day, shares[day])
                                     for day in _SPLIT_DATES), _proof("fund_share", 8))

    def fetch_fund_adj(self, request):
        assert request.ts_code == SPLIT_SYMBOL
        rows = []
        for day in _SPLIT_DATES:
            factor = 1.0 if day < SPLIT_EX_DATE else self.factor_ratio
            if day == self.missing_factor:
                rows.append({"ts_code": SPLIT_SYMBOL, "trade_date": day, "adj_factor": None})
            else:
                rows.append(FundAdjRow(SPLIT_SYMBOL, day, factor))
        return FundAdjResult(tuple(rows), _proof("fund_adj", len(rows)))


def _stores():
    return FundEventResearchStore(), IndustryMarketDataStore(), MarketAutomationStore()


def _prepare(stores, requirement, provider):
    research, calendar, automation = stores
    status = research.prepare(
        requirement, automation=automation, calendar=calendar, provider_factory=lambda: provider,
    )
    return status


def _close(stores) -> None:
    for store in stores:
        store.close()


def test_holdings_are_cutoff_visible_only_in_verified_public_scope(byq_test_engine) -> None:
    stores = _stores()
    research, calendar, _automation = stores
    try:
        requirement = _requirement(HOLDINGS_KIND)
        before_prepare = research.read(requirement, calendar=calendar, as_of_date="20250121")
        status = _prepare(stores, requirement, _EventProvider())
        after_prepare = research.read(requirement, calendar=calendar, as_of_date="20250121")
        assert status is None
        assert before_prepare == after_prepare
        from app.fund_event_research import fund_event_conversation_scope

        request = {"symbols": ["512480.SH"], "start_date": HOLDINGS_REPORT_DATE,
                   "end_date": HOLDINGS_REPORT_DATE, "as_of_date": "20250121"}
        scope, _ = fund_event_conversation_scope(HOLDINGS_KIND, request)
        assert research.assess_conversation(requirement, scope, calendar=calendar) == {"state": "not_disclosed"}
        assert before_prepare["state"] == "not_disclosed"
        assert before_prepare["data_version"]
        assert "position_count" not in before_prepare
        assert "positions" not in before_prepare
        assert "snapshot_version" not in before_prepare
        mismatch = research.read(
            requirement, calendar=calendar, as_of_date="20250121", data_version="f" * 64,
        )
        assert mismatch["state"] == "version_changed"
        assert mismatch["data_version"] == before_prepare["data_version"]
        assert "positions" not in mismatch and "snapshot_version" not in mismatch

        ready = research.read(requirement, calendar=calendar, as_of_date=HOLDINGS_ANNOUNCEMENT_DATE)
        later = research.read(requirement, calendar=calendar, as_of_date="20250330")
        scope, _ = fund_event_conversation_scope(HOLDINGS_KIND, {**request, "as_of_date": HOLDINGS_ANNOUNCEMENT_DATE})
        assessment = research.assess_conversation(requirement, scope, calendar=calendar)
        assert assessment["state"] == "ready"
        assert assessment["ready_input_sha256"] == ready["data_version"] != later["data_version"]
        assert ready["state"] == "ready"
        assert ready["position_count"] == 15
        assert ready["index_top10_count"] == 10
        assert ready["active_top5_count"] == 5
        assert len(ready["positions"]) == 15
        assert ready["metrics"]["index_top10_nav_ratio_percent"] == pytest.approx(47.6047, abs=0.0001)
        assert ready["official_sector_summary"]["classification_scope"].startswith("index_investment_only")
        assert "active_investment" in ready["official_active_investment_summary"]["classification_scope"]
        assert ready["data_version"] != later["data_version"]
        assert later["position_count"] == 15
        assert all(row["source_announcement_date"] == HOLDINGS_ANNOUNCEMENT_DATE for row in later["positions"])
        snapshot = research._fetch_one("SELECT snapshot_json FROM market_fund_event_research_snapshots")
        assert len(snapshot["snapshot_json"]["positions"]) == 15
        assert all(row["symbol"] != "600000.SH" for row in snapshot["snapshot_json"]["positions"])
    finally:
        _close(stores)


def test_dividend_cohort_merges_only_nonconflicting_duplicates(byq_test_engine) -> None:
    stores = _stores()
    research, calendar, _automation = stores
    try:
        requirement = _requirement(DIVIDEND_KIND)
        hidden = research.read(requirement, calendar=calendar, as_of_date="20260115")
        assert _prepare(stores, requirement, _EventProvider()) is None
        assert research.read(requirement, calendar=calendar, as_of_date="20260115") == hidden
        event_read = research.read(requirement, calendar=calendar, as_of_date=DIVIDEND_ANNOUNCEMENT_DATE)
        assert event_read["state"] == "ready"
        assert event_read["event_count"] == 1
        event = event_read["events"][0]
        assert event["ann_date"] == DIVIDEND_ANNOUNCEMENT_DATE
        assert event["record_date"] == "20260120"
        assert event["ex_date"] == "20260121"
        assert event["pay_date"] == "20260126"
        assert event["div_cash"] == pytest.approx(0.143)
        assert event["net_ex_date"] == "20260121"
        assert event["timeline"]["ex"]["status"] == "not_ex_date"
        assert event["timeline"]["payment"]["status"] == "not_paid"
        assert research.read(requirement, calendar=calendar, as_of_date="20260121")["events"][0]["timeline"]["ex"]["status"] == "ex_date_passed"
        assert research.read(requirement, calendar=calendar, as_of_date="20260126")["events"][0]["timeline"]["payment"]["status"] == "paid"
    finally:
        _close(stores)


def test_split_returns_require_ex_date_factor_and_price_controls(byq_test_engine) -> None:
    stores = _stores()
    research, calendar, _automation = stores
    try:
        requirement = _requirement(SPLIT_KIND)
        assert _prepare(stores, requirement, _EventProvider()) is None
        result = research.read(requirement, calendar=calendar)
        assert result["state"] == "ready"
        assert result["session_dates"] == list(_SPLIT_DATES)
        assert result["factor_event_control_valid"] is True
        assert result["price_event_control_valid"] is True
        assert result["metrics"]["raw_price_return_20260702_to_20260703"] == pytest.approx(-0.507037)
        assert result["metrics"]["split_adjusted_price_reference_return_20260702_to_20260703"] == pytest.approx(-0.014074)
        assert result["metrics"]["share_observation_ratio_20260701_to_20260702"] == pytest.approx(2.0)
        assert result["metrics"]["share_unit_switch_at_registration_date"] is True
        assert result["share_change_is_cash_flow"] is False
        assert not any("nav" in row for row in result["rows"])
    finally:
        _close(stores)


@pytest.mark.parametrize(
    ("provider", "missing_key"),
    [
        (_EventProvider(factor_ratio=1.8), "fund_adj_event_control_dates"),
        (_EventProvider(missing_factor="20260701"), "fund_adj_dates"),
        (_EventProvider(missing_close="20260701"), "fund_daily_dates"),
    ],
)
def test_split_retains_raw_rows_and_withholds_unqualified_adjusted_return(
    byq_test_engine, provider, missing_key,
) -> None:
    stores = _stores()
    research, calendar, _automation = stores
    try:
        requirement = _requirement(SPLIT_KIND)
        assert _prepare(stores, requirement, provider) == "fund_event_coverage_incomplete"
        result = research.read(requirement, calendar=calendar)
        assert result["state"] == "partial"
        assert result["metrics"]["raw_price_return_20260702_to_20260703"] is not None
        assert result["metrics"]["split_adjusted_price_reference_return_20260702_to_20260703"] is None
        assert result["missing"][missing_key]
        if missing_key == "fund_adj_event_control_dates":
            assert all(row["factor_adjusted_close_cny"] is None for row in result["rows"])
    finally:
        _close(stores)


@pytest.mark.parametrize(("kind", "symbols", "dates", "cutoff"), [
    (HOLDINGS_KIND, ["512480.SH"], ("2024-12-31", "2024-12-31"), "2025-01-22"),
    (DIVIDEND_KIND, ["510880.SH"], ("2026-01-16", "2026-01-16"), "2026-01-16"),
    (SPLIT_KIND, ["512480.SH"], ("2026-06-29", "2026-07-08"), None),
])
def test_event_continuation_binds_the_signed_projection(kind, symbols, dates, cutoff):
    from app.agent_research import AgentUnauthorized
    from app.domain_call_admission import _require_research_continuation_arguments
    from app.fund_event_research import fund_event_conversation_scope

    tool = "byq_market_fund_research"
    read = {"scope_kind": kind, "symbol": symbols[0], "start_date": dates[0], "end_date": dates[1], "data_version": "a" * 64}
    scope_input = {"symbols": symbols, "start_date": dates[0], "end_date": dates[1]}
    if cutoff is not None:
        read["as_of_date"] = scope_input["as_of_date"] = cutoff
    scope, requirement = fund_event_conversation_scope(kind, scope_input)
    from app.research_data_continuation import ResearchDataContinuationStore

    assert fund_event_preparation_requirement({
        "scope_kind": kind, "symbol": symbols[0], "start_date": dates[0], "end_date": dates[1],
    }) == requirement
    instruction = ResearchDataContinuationStore._instruction
    continuation_id = "rdcontinuation_" + "1" * 32
    prompt = instruction(scope, read["data_version"], continuation_id=continuation_id)
    assert f'"symbol":"{symbols[0]}"' in prompt
    for bad in ([], ["000001.OF"], symbols * 2):
        with pytest.raises(ValueError, match="scope mismatch"):
            instruction({**scope, "symbols": bad}, read["data_version"], continuation_id=continuation_id)
    check = _require_research_continuation_arguments
    check(scope, tool, read, data_version=read["data_version"])
    previous_read = {"scope_kind": "etf_price_share_research", "start_date": dates[0],
                     "end_date": dates[1], "data_version": read["data_version"]}
    for wrong in (previous_read, {**read, "symbol": "000001.OF"}, {**read, "as_of_date": "2026-12-11"}, {**read, "nav_basis": "unit_nav"},
                  {**read, "data_version": "b" * 64}, {**read, "end_date": "2026-12-11"}):
        with pytest.raises(AgentUnauthorized):
            check(scope, tool, wrong, data_version=read["data_version"])
    with pytest.raises(ValueError, match="exact approved"):
        fund_event_conversation_scope(kind, {**scope_input, "end_date": "2026-12-11"})
    assert requirement["kind"] == kind and scope["capability_id"] == kind

def test_cached_disclosures_must_still_match_qualified_controls():
    store = FundEventResearchStore
    holdings, _, complete = store._prepare_holdings(_EventProvider(), {})
    holdings["coverage_complete"] = complete
    args = (_requirement(HOLDINGS_KIND), HOLDINGS_ANNOUNCEMENT_DATE, "a" * 64, "b" * 64)
    assert store._read_holdings(holdings, *args)["state"] == "ready"
    holdings["positions"][0]["symbol"] = "000001.SZ"
    with pytest.raises(ValueError, match="qualified filing"):
        store._read_holdings(holdings, *args)

    dividend, _, complete = store._prepare_dividend(_EventProvider(), {})
    dividend["coverage_complete"] = complete
    args = (_requirement(DIVIDEND_KIND), DIVIDEND_ANNOUNCEMENT_DATE, "a" * 64, "b" * 64)
    assert store._read_dividend(dividend, *args)["state"] == "ready"
    dividend["event"]["ts_code"] = HOLDINGS_SYMBOL
    with pytest.raises(ValueError, match="qualified filing"):
        store._read_dividend(dividend, *args)
