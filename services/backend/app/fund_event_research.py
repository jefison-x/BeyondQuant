"""Bounded projections for verified fund disclosures and ETF split evidence."""

from __future__ import annotations

import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .data_provider import (
    FundAdjRequest,
    FundBasicRequest,
    FundDailyRequest,
    FundDivRequest,
    FundPortfolioRequest,
    FundShareRequest,
)
from .db import PgStoreMixin, execute
from .market_readiness import _hash, _research_date, _source_provenance, _verified_calendar_document


HOLDINGS_KIND = "fund_holdings_research"
DIVIDEND_KIND = "fund_dividend_research"
SPLIT_KIND = "etf_split_research"
FUND_EVENT_KINDS = (HOLDINGS_KIND, DIVIDEND_KIND, SPLIT_KIND)

HOLDINGS_SYMBOL = "512480.SH"
DIVIDEND_SYMBOL = "510880.SH"
SPLIT_SYMBOL = "512480.SH"
FUND_EVENT_SYMBOLS = {HOLDINGS_KIND: HOLDINGS_SYMBOL, DIVIDEND_KIND: DIVIDEND_SYMBOL, SPLIT_KIND: SPLIT_SYMBOL}
FUND_EVENT_DISCLOSURES = (HOLDINGS_KIND, DIVIDEND_KIND)
HOLDINGS_REPORT_DATE = "20241231"
HOLDINGS_ANNOUNCEMENT_DATE = "20250122"
DIVIDEND_ANNOUNCEMENT_DATE = "20260116"
SPLIT_START_DATE = "20260629"
SPLIT_END_DATE = "20260708"
SPLIT_REGISTRATION_DATE = "20260702"
SPLIT_EX_DATE = "20260703"
_TIMEZONE = ZoneInfo("Asia/Shanghai")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SPLIT_SESSIONS = (
    "20260629", "20260630", "20260701", "20260702",
    "20260703", "20260706", "20260707", "20260708",
)

_HOLDINGS_FILING = "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2025-01-22/512480_20250122_2K2D.pdf"
_DIVIDEND_FILING = "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-01-16/510880_20260116_DSHH.pdf"
_SPLIT_FILING = "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-06-29/512480_20260629_CA4B.pdf"

# This small manifest is copied from the issuer's public 2024 Q4 report, §§5.3.1–5.3.2.
# Runtime supplier observations must match it before any holding is persisted.
_OFFICIAL_HOLDINGS: dict[str, tuple[dict[str, object], ...]] = {
    "index_investment_top_10": (
        {"symbol": "688981.SH", "name": "中芯国际", "amount": 22_341_093, "market_value_cny": 2_113_914_219.66, "reported_nav_ratio_percent": 8.86},
        {"symbol": "688041.SH", "name": "海光信息", "amount": 10_447_922, "market_value_cny": 1_564_994_236.38, "reported_nav_ratio_percent": 6.56},
        {"symbol": "688256.SH", "name": "寒武纪", "amount": 2_338_982, "market_value_cny": 1_539_050_156.00, "reported_nav_ratio_percent": 6.45},
        {"symbol": "002371.SZ", "name": "北方华创", "amount": 3_579_071, "market_value_cny": 1_399_416_761.00, "reported_nav_ratio_percent": 5.87},
        {"symbol": "603501.SH", "name": "韦尔股份", "amount": 9_561_930, "market_value_cny": 998_361_111.30, "reported_nav_ratio_percent": 4.18},
        {"symbol": "688012.SH", "name": "中微公司", "amount": 4_892_554, "market_value_cny": 925_475_514.64, "reported_nav_ratio_percent": 3.88},
        {"symbol": "688008.SH", "name": "澜起科技", "amount": 12_838_104, "market_value_cny": 871_707_261.60, "reported_nav_ratio_percent": 3.65},
        {"symbol": "603986.SH", "name": "兆易创新", "amount": 7_456_399, "market_value_cny": 796_343_413.20, "reported_nav_ratio_percent": 3.34},
        {"symbol": "600584.SH", "name": "长电科技", "amount": 16_091_196, "market_value_cny": 657_486_268.56, "reported_nav_ratio_percent": 2.76},
        {"symbol": "002049.SZ", "name": "紫光国微", "amount": 7_627_257, "market_value_cny": 490_966_533.09, "reported_nav_ratio_percent": 2.06},
    ),
    "active_investment_top_5": (
        {"symbol": "301626.SZ", "name": "苏州天脉", "amount": 957, "market_value_cny": 62_951.46, "reported_nav_ratio_percent": 0.00},
        {"symbol": "688615.SH", "name": "合合信息", "amount": 289, "market_value_cny": 47_910.42, "reported_nav_ratio_percent": 0.00},
        {"symbol": "301611.SZ", "name": "珂玛科技", "amount": 804, "market_value_cny": 45_104.40, "reported_nav_ratio_percent": 0.00},
        {"symbol": "688449.SH", "name": "联芸科技", "amount": 1_406, "market_value_cny": 41_392.64, "reported_nav_ratio_percent": 0.00},
        {"symbol": "688605.SH", "name": "先锋精科", "amount": 744, "market_value_cny": 39_937.92, "reported_nav_ratio_percent": 0.00},
    ),
}
_OFFICIAL_NAV_CNY = 23_858_374_877.89
_OFFICIAL_SECTOR_SUMMARY = {
    "schema": "issuer_report_2024_q4_section_5_2",
    "classification_scope": "index_investment_only; issuer-reported categories, not SW2021",
    "denominator": "ending_fund_net_assets_cny",
    "index_manufacturing_market_value_cny": 20_230_602_474.81,
    "index_manufacturing_nav_ratio_percent": 84.79,
    "index_equity_market_value_cny": 23_783_449_728.40,
    "index_equity_nav_ratio_percent": 99.69,
    "source_url": _HOLDINGS_FILING,
    "source_section": "§5.2, printed pp.12–13",
}
_OFFICIAL_ACTIVE_INVESTMENT_SUMMARY = {
    "schema": "issuer_report_2024_q4_section_5_2_2",
    "classification_scope": "active_investment_only; issuer-reported categories, not SW2021",
    "denominator": "ending_fund_net_assets_cny",
    "active_equity_market_value_cny": 621_255.01,
    "active_equity_nav_ratio_percent": 0.00,
    "source_url": _HOLDINGS_FILING,
    "source_section": "§5.2.2, printed p.13",
}
_DIVIDEND_ANCHOR = {
    "ts_code": DIVIDEND_SYMBOL,
    "ann_date": DIVIDEND_ANNOUNCEMENT_DATE,
    "record_date": "20260120",
    "ex_date": "20260121",
    "pay_date": "20260126",
    "div_cash_cny_per_share": 0.143,
    "source_url": _DIVIDEND_FILING,
}
_SPLIT_ANCHOR = {
    "ts_code": SPLIT_SYMBOL,
    "announcement_date": "20260629",
    "registration_date": SPLIT_REGISTRATION_DATE,
    "ex_date": SPLIT_EX_DATE,
    "share_ratio": 2.0,
    "source_url": _SPLIT_FILING,
}


def fund_event_preparation_requirement(payload: dict) -> dict[str, str]:
    """Validate the three fixed event scopes; symbols and dates are not caller-selected."""
    if (not isinstance(payload, dict)
            or set(payload) != {"scope_kind", "start_date", "end_date"}
            or payload.get("scope_kind") not in FUND_EVENT_KINDS):
        raise ValueError("fund event preparation requires only scope_kind, start_date and end_date")
    start = _research_date(payload["start_date"], "start_date")
    end = _research_date(payload["end_date"], "end_date")
    kind = payload["scope_kind"]
    expected = {
        HOLDINGS_KIND: (HOLDINGS_REPORT_DATE, HOLDINGS_REPORT_DATE),
        DIVIDEND_KIND: (DIVIDEND_ANNOUNCEMENT_DATE, DIVIDEND_ANNOUNCEMENT_DATE),
        SPLIT_KIND: (SPLIT_START_DATE, SPLIT_END_DATE),
    }[kind]
    if (start, end) != expected:
        raise ValueError("fund event scope must match its exact approved symbol and date window")
    frozen = {
        "kind": kind,
        "schema_version": "fund-event-research-preparation.v1",
        "start_date": start,
        "end_date": end,
    }
    return {**frozen, "requirement_sha256": _hash(frozen)}


def fund_event_conversation_scope(kind: str, payload: dict) -> tuple[dict, dict]:
    requirement = fund_event_preparation_requirement({
        "scope_kind": kind, "start_date": payload.get("start_date"), "end_date": payload.get("end_date"),
    })
    symbol = FUND_EVENT_SYMBOLS[kind]
    if payload.get("symbols") != [symbol]:
        raise ValueError(f"fund event preparation requires only {symbol}")
    scope = {
        "asset_type": "fund", "capability_id": kind, "symbols": [symbol], "use_case": "research",
        "start_date": requirement["start_date"], "end_date": requirement["end_date"],
    }
    if kind in FUND_EVENT_DISCLOSURES:
        cutoff = _date(payload.get("as_of_date"), "as_of_date")
        if cutoff >= datetime.now(_TIMEZONE).strftime("%Y%m%d"):
            raise ValueError("as_of_date must be a completed historical Shanghai date")
        scope["as_of_date"] = cutoff
    elif "as_of_date" in payload:
        raise ValueError("ETF split research has a fixed completed window and no as_of_date")
    return scope, requirement


def _validated_requirement(requirement: dict) -> dict[str, str]:
    if not isinstance(requirement, dict):
        raise ValueError("fund event scope does not match its frozen requirement")
    try:
        frozen = fund_event_preparation_requirement({
            "scope_kind": requirement.get("kind"),
            "start_date": requirement.get("start_date"),
            "end_date": requirement.get("end_date"),
        })
    except (TypeError, ValueError) as error:
        raise ValueError("fund event scope does not match its frozen requirement") from error
    if frozen != requirement:
        raise ValueError("fund event scope does not match its frozen requirement")
    return frozen


def _date(value: object, field: str) -> str:
    normalized = _research_date(value, field)
    if isinstance(value, str) and normalized == value.replace("-", ""):
        return normalized
    raise ValueError(f"{field} must be a canonical YYYYMMDD date")


def _finite(value: object, field: str, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be finite numeric data")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be finite numeric data") from error
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"{field} must be finite{ ' positive' if positive else ''} numeric data")
    return result


def _optional_finite(value: object, field: str, *, positive: bool = False) -> float | None:
    return None if value is None else _finite(value, field, positive=positive)


def _row_dict(value: object) -> dict[str, object]:
    if hasattr(value, "as_dict"):
        row = value.as_dict()
    elif isinstance(value, dict):
        row = value
    elif hasattr(value, "__dict__"):
        row = vars(value)
    else:
        raise ValueError("fund provider returned an invalid row")
    if not isinstance(row, dict):
        raise ValueError("fund provider returned an invalid row")
    return dict(row)


def _raw_provenance(result: object, endpoint: str, row_count: int) -> dict[str, object]:
    raw = getattr(result, "provenance", None)
    if hasattr(raw, "as_dict"):
        raw = raw.as_dict()
    proof = _source_provenance(raw, endpoint=endpoint)
    if proof["row_count"] < row_count:
        raise ValueError("fund event source provenance does not cover its rows")
    return proof


def _stored_provenance(proof: dict[str, object], *, accepted_count: int) -> dict[str, object]:
    """Drop unrelated provider-wide counts while retaining exact request provenance."""
    return {
        **proof,
        "row_count": accepted_count,
        "count_scope": "accepted_research_projection_rows",
    }


def _return(first: float | None, last: float | None) -> float | None:
    if first is None or last is None or first <= 0:
        return None
    return last / first - 1.0


def _close(left: float, right: float, *, tolerance: float = 0.011) -> bool:
    return math.isclose(left, right, rel_tol=0.0, abs_tol=tolerance)


class FundEventResearchStore(PgStoreMixin):
    """Immutable storage for three issuer-verified fund-event projections."""

    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_fund_event_research_snapshots (
            data_version TEXT PRIMARY KEY CHECK (data_version ~ '^[0-9a-f]{64}$'),
            scope_kind TEXT NOT NULL CHECK (scope_kind IN (
                'fund_holdings_research','fund_dividend_research','etf_split_research')),
            start_date TEXT NOT NULL CHECK (start_date ~ '^[0-9]{8}$'),
            end_date TEXT NOT NULL CHECK (end_date ~ '^[0-9]{8}$'),
            snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """CREATE INDEX IF NOT EXISTS market_fund_event_research_scope
            ON market_fund_event_research_snapshots(scope_kind,start_date,end_date,imported_at DESC,data_version)""",
    ]

    def prepare(self, requirement: dict, *, automation, calendar, provider_factory) -> str | None:
        frozen = _validated_requirement(requirement)
        kind, start, end = frozen["kind"], frozen["start_date"], frozen["end_date"]
        today = datetime.now(_TIMEZONE).strftime("%Y%m%d")
        if end >= today:
            return "fund_event_not_historical"

        provider = None
        sessions = calendar.open_sessions(start, end)
        if sessions is None:
            provider = provider_factory()
            automation.refresh_calendar(provider, start_date=start, end_date=end, only_missing=True)
            sessions = calendar.open_sessions(start, end)
        if sessions is None:
            return "fund_event_calendar_incomplete"
        if not sessions:
            return "fund_event_no_sessions"
        expected_sessions = list(sessions)
        if kind == SPLIT_KIND and expected_sessions != list(_SPLIT_SESSIONS):
            return "fund_event_calendar_incomplete"
        if kind != SPLIT_KIND and len(expected_sessions) != 1:
            return "fund_event_calendar_incomplete"
        if provider is None:
            provider = provider_factory()

        symbol = {
            HOLDINGS_KIND: HOLDINGS_SYMBOL,
            DIVIDEND_KIND: DIVIDEND_SYMBOL,
            SPLIT_KIND: SPLIT_SYMBOL,
        }[kind]
        basic_result = provider.fetch_fund_basic(FundBasicRequest(market="E", ts_code=symbol))
        basic_rows = list(getattr(basic_result, "rows", ()))
        if (len(basic_rows) != 1 or str(getattr(basic_rows[0], "ts_code", "")).upper() != symbol
                or str(getattr(basic_rows[0], "market", "")).upper() != "E"):
            raise ValueError("fund event identity was not verified for the exact approved symbol")
        source = {"fund_basic": _stored_provenance(
            _raw_provenance(basic_result, "fund_basic", len(basic_rows)), accepted_count=1,
        )}
        identity = _row_dict(basic_rows[0])
        coverage_complete = True
        if kind == HOLDINGS_KIND:
            body, event_source, coverage_complete = self._prepare_holdings(provider, source)
            source = event_source
        elif kind == DIVIDEND_KIND:
            body, event_source, coverage_complete = self._prepare_dividend(provider, source)
            source = event_source
        else:
            body, event_source, coverage_complete = self._prepare_split(
                provider, source, expected_sessions,
            )
            source = event_source

        snapshot_content = {
            "schema_version": "fund-event-source-snapshot.v1",
            "requirement": frozen,
            "symbol": symbol,
            "identity": identity,
            "calendar": None,
            "source": source,
            "coverage_complete": coverage_complete,
            **body,
        }
        with self._transaction() as connection:
            current = calendar.open_sessions(start, end, connection=connection)
            if current != sessions:
                return "fund_event_calendar_incomplete"
            proofs = {day: calendar._verified_session(connection, day) for day in sessions}
            if any(proof.get("content_sha256") != sessions[day]
                   or _verified_calendar_document(proof) is None
                   for day, proof in proofs.items()):
                return "fund_event_calendar_incomplete"
            snapshot_content["calendar"] = proofs
            snapshot_version = _hash(snapshot_content)
            execute(connection, """INSERT INTO market_fund_event_research_snapshots
                (data_version,scope_kind,start_date,end_date,snapshot_json)
                VALUES (:version,:kind,:start,:end,:snapshot) ON CONFLICT (data_version) DO NOTHING""",
                {"version": snapshot_version, "kind": kind, "start": start,
                 "end": end, "snapshot": snapshot_content})
        return None if coverage_complete else "fund_event_coverage_incomplete"

    @staticmethod
    def _prepare_holdings(provider, source: dict[str, object]) -> tuple[dict[str, object], dict[str, object], bool]:
        result = provider.fetch_fund_portfolio(FundPortfolioRequest(HOLDINGS_SYMBOL, HOLDINGS_REPORT_DATE))
        rows = [_row_dict(row) for row in getattr(result, "rows", ())]
        proof = _raw_provenance(result, "fund_portfolio", len(rows))
        if any(str(row.get("ts_code", "")).upper() != HOLDINGS_SYMBOL
               or _date(row.get("end_date"), "end_date") != HOLDINGS_REPORT_DATE
               for row in rows):
            raise ValueError("fund portfolio rows do not match the exact report scope")
        cohort = [row for row in rows if _date(row.get("ann_date"), "ann_date") == HOLDINGS_ANNOUNCEMENT_DATE]
        cohort_by_symbol: dict[str, dict[str, object]] = {}
        conflicts = 0
        for row in cohort:
            symbol = str(row.get("symbol", "")).strip().upper()
            if symbol in cohort_by_symbol:
                conflicts += 1
                continue
            cohort_by_symbol[symbol] = row

        positions: list[dict[str, object]] = []
        missing_symbols: list[str] = []
        for group, expected in _OFFICIAL_HOLDINGS.items():
            for official in expected:
                symbol = str(official["symbol"])
                row = cohort_by_symbol.get(symbol)
                if row is None:
                    missing_symbols.append(symbol)
                    continue
                amount = _finite(row.get("amount"), "holding amount")
                market_value = _finite(row.get("mkv"), "holding market value")
                if (not _close(amount, float(official["amount"]), tolerance=0.001)
                        or not _close(market_value, float(official["market_value_cny"]), tolerance=0.01)):
                    missing_symbols.append(symbol)
                    continue
                nav_percent = market_value / _OFFICIAL_NAV_CNY * 100.0
                positions.append({
                    **official,
                    "group": group,
                    "source_announcement_date": HOLDINGS_ANNOUNCEMENT_DATE,
                    "concentration_nav_ratio_percent": nav_percent,
                })
        expected_symbols = {
            str(row["symbol"]) for group in _OFFICIAL_HOLDINGS.values() for row in group
        }
        unexpected_count = sum(symbol not in expected_symbols for symbol in cohort_by_symbol)
        complete = (
            not missing_symbols and not conflicts and not unexpected_count
            and len(positions) == sum(len(group) for group in _OFFICIAL_HOLDINGS.values())
        )
        accepted_source = _stored_provenance(proof, accepted_count=len(positions))
        source = {**source, "fund_portfolio": accepted_source}
        return {
            "report": {
                "report_period": HOLDINGS_REPORT_DATE,
                "report_type": "quarterly",
                "announcement_date": HOLDINGS_ANNOUNCEMENT_DATE,
                "disclosure_scope": {
                    "index_investment_top_10": 10,
                    "active_investment_top_5": 5,
                    "not_entire_portfolio": True,
                },
                "source_url": _HOLDINGS_FILING,
                "source_section": "§5.3.1–§5.3.2, printed pp.13–14",
            },
            "positions": positions,
            "missing_symbols": missing_symbols,
            "unmatched_cohort_count": conflicts + unexpected_count,
            "official_controls": {
                "concentration_denominator_cny": _OFFICIAL_NAV_CNY,
                "index_top_10_market_value_cny": sum(
                    float(row["market_value_cny"]) for row in _OFFICIAL_HOLDINGS["index_investment_top_10"]
                ),
                "active_top_5_market_value_cny": sum(
                    float(row["market_value_cny"]) for row in _OFFICIAL_HOLDINGS["active_investment_top_5"]
                ),
                "sector_summary": _OFFICIAL_SECTOR_SUMMARY,
                "active_investment_summary": _OFFICIAL_ACTIVE_INVESTMENT_SUMMARY,
                "source_url": _HOLDINGS_FILING,
                "source_section": "§3.1, §5.2, printed pp.4, 12–13",
            },
        }, source, complete

    @staticmethod
    def _prepare_dividend(provider, source: dict[str, object]) -> tuple[dict[str, object], dict[str, object], bool]:
        result = provider.fetch_fund_div(FundDivRequest(DIVIDEND_SYMBOL, DIVIDEND_ANNOUNCEMENT_DATE))
        rows = [_row_dict(row) for row in getattr(result, "rows", ())]
        proof = _raw_provenance(result, "fund_div", len(rows))
        canonical, conflict = _merge_dividend_rows(rows)
        matches_anchor = canonical is not None and _dividend_matches_anchor(canonical)
        event = None
        if matches_anchor:
            assert canonical is not None
            event = {
                **canonical,
                "cash_unit": "CNY_per_fund_share",
                "issuer_control": {
                    "source_url": _DIVIDEND_FILING,
                    "source_announcement_date": DIVIDEND_ANNOUNCEMENT_DATE,
                },
            }
        accepted_source = _stored_provenance(proof, accepted_count=1 if event else 0)
        source = {**source, "fund_div": {
            **accepted_source,
            "client_filter": {"ts_code": DIVIDEND_SYMBOL, "ann_date": DIVIDEND_ANNOUNCEMENT_DATE},
        }}
        return {
            "event": event,
            "event_observation_state": "verified" if event else "not_observed_or_conflicted",
            "merge_conflict": conflict or (canonical is not None and not matches_anchor),
        }, source, event is not None and not conflict

    @staticmethod
    def _prepare_split(
        provider, source: dict[str, object], sessions: list[str],
    ) -> tuple[dict[str, object], dict[str, object], bool]:
        daily_result = provider.fetch_fund_daily(FundDailyRequest(SPLIT_SYMBOL, SPLIT_START_DATE, SPLIT_END_DATE))
        daily_rows, daily_proof = _normalize_daily_result(daily_result, SPLIT_SYMBOL, sessions)
        share_result = provider.fetch_fund_share(FundShareRequest(SPLIT_SYMBOL, SPLIT_START_DATE, SPLIT_END_DATE))
        share_rows, share_proof = _normalize_share_result(share_result, SPLIT_SYMBOL, sessions)
        adj_result = provider.fetch_fund_adj(FundAdjRequest(SPLIT_SYMBOL, SPLIT_START_DATE, SPLIT_END_DATE))
        adj_rows, adj_proof = _normalize_adj_result(adj_result, SPLIT_SYMBOL, sessions)
        source = {
            **source,
            "fund_daily": _stored_provenance(daily_proof, accepted_count=len(daily_rows)),
            "fund_share": _stored_provenance(share_proof, accepted_count=len(share_rows)),
            "fund_adj": _stored_provenance(adj_proof, accepted_count=len(adj_rows)),
        }
        daily = {str(row["trade_date"]): row for row in daily_rows}
        shares = {str(row["trade_date"]): row for row in share_rows}
        factors = {str(row["trade_date"]): row for row in adj_rows}
        pre_factors = [float(factors[day]["adj_factor"]) for day in sessions
                       if day <= SPLIT_REGISTRATION_DATE and day in factors
                       and factors[day]["adj_factor"] is not None]
        post_factors = [float(factors[day]["adj_factor"]) for day in sessions
                        if day >= SPLIT_EX_DATE and day in factors
                        and factors[day]["adj_factor"] is not None]
        factor_control_valid = (
            len(pre_factors) == 4 and len(post_factors) == 4
            and all(math.isclose(value, pre_factors[0], rel_tol=1e-9, abs_tol=1e-12)
                    for value in pre_factors)
            and all(math.isclose(value, post_factors[0], rel_tol=1e-9, abs_tol=1e-12)
                    for value in post_factors)
            and math.isclose(post_factors[0] / pre_factors[0], _SPLIT_ANCHOR["share_ratio"],
                             rel_tol=0.001, abs_tol=0.001)
        )
        registration_close = daily.get(SPLIT_REGISTRATION_DATE, {}).get("close")
        ex_day = daily.get(SPLIT_EX_DATE, {})
        ex_close = ex_day.get("close")
        ex_pre_close = ex_day.get("pre_close")
        ex_pct_change = ex_day.get("pct_chg")
        price_control_valid = (
            registration_close is not None and ex_close is not None
            and ex_pre_close is not None and ex_pct_change is not None
            and _close(float(ex_pre_close), float(registration_close) / float(_SPLIT_ANCHOR["share_ratio"]),
                       tolerance=0.0051)
            and _close(float(ex_pct_change), (float(ex_close) / float(ex_pre_close) - 1.0) * 100.0,
                       tolerance=0.0051)
        )
        adjusted_allowed = factor_control_valid and price_control_valid
        observations: list[dict[str, object]] = []
        for day in sessions:
            daily_row = daily.get(day)
            factor_row = factors.get(day)
            share_row = shares.get(day)
            close = daily_row["close"] if daily_row else None
            factor = factor_row["adj_factor"] if factor_row else None
            observations.append({
                "trade_date": day,
                "raw_close_cny": close,
                "pre_close_cny": daily_row["pre_close"] if daily_row else None,
                "provider_pct_change": daily_row["pct_chg"] if daily_row else None,
                "adj_factor": factor,
                "factor_adjusted_close_cny": close * factor
                if adjusted_allowed and close is not None and factor is not None else None,
                "share_ten_thousand": share_row["share_ten_thousand"] if share_row else None,
            })
        missing = {
            "fund_daily_dates": [day for day in sessions
                                 if day not in daily or daily[day]["close"] is None],
            "fund_adj_dates": [day for day in sessions
                               if day not in factors or factors[day]["adj_factor"] is None],
            "fund_share_dates": [day for day in sessions
                                 if day not in shares or shares[day]["share_ten_thousand"] is None],
            "fund_adj_event_control_dates": [] if factor_control_valid else [SPLIT_EX_DATE],
            "fund_daily_event_control_dates": [] if price_control_valid else [SPLIT_EX_DATE],
        }
        complete = all(not values for values in missing.values()) and adjusted_allowed
        return {
            "event": _SPLIT_ANCHOR,
            "observations": observations,
            "missing": missing,
            "factor_event_control_valid": factor_control_valid,
            "price_event_control_valid": price_control_valid,
            "factor_visibility_note": "historical factor publication and revision timestamps were not qualified",
        }, source, complete and adjusted_allowed

    def assess_conversation(self, requirement: dict, scope: dict, *, calendar) -> dict[str, object]:
        frozen_scope, frozen = fund_event_conversation_scope(requirement["kind"], scope)
        if frozen != requirement or frozen_scope != {key: value for key, value in scope.items() if key != "kind"}:
            raise ValueError("fund event projection does not match its frozen request")
        result = self.read(frozen, calendar=calendar, as_of_date=scope.get("as_of_date"))
        if result["state"] == "not_disclosed":
            return {"state": "not_disclosed"}
        count = len(_SPLIT_SESSIONS) if frozen["kind"] == SPLIT_KIND else 1
        return {
            "state": result["state"], "required_session_count": count, "required_cell_count": 1,
            "missing_count": int(result["state"] != "ready"), "ready_input_sha256": result.get("data_version"),
        }

    def read(
        self, requirement: dict, *, calendar, as_of_date: str | None = None,
        data_version: str | None = None,
    ) -> dict[str, object]:
        frozen = _validated_requirement(requirement)
        kind, start, end = frozen["kind"], frozen["start_date"], frozen["end_date"]
        if data_version is not None and (not isinstance(data_version, str) or not _SHA256.fullmatch(data_version)):
            raise ValueError("data_version must be a SHA-256 digest")

        if kind == SPLIT_KIND:
            if as_of_date is not None:
                raise ValueError("ETF split research has a fixed completed window and no as_of_date")
            cutoff = None
        else:
            if as_of_date is None:
                raise ValueError("fund event research requires an explicit end-of-day as_of_date")
            cutoff = _date(as_of_date, "as_of_date")
            today = datetime.now(_TIMEZONE).strftime("%Y%m%d")
            if cutoff >= today:
                raise ValueError("as_of_date must be a completed historical Shanghai date")
            release = HOLDINGS_ANNOUNCEMENT_DATE if kind == HOLDINGS_KIND else DIVIDEND_ANNOUNCEMENT_DATE
            if cutoff < release:
                hidden = self._not_disclosed(frozen, cutoff)
                if data_version is not None and data_version != hidden["data_version"]:
                    hidden["state"] = "version_changed"
                return hidden

        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            rows = execute(connection, """SELECT data_version,snapshot_json
                FROM market_fund_event_research_snapshots
                WHERE scope_kind=:kind AND start_date=:start AND end_date=:end
                ORDER BY imported_at DESC,data_version DESC""", {
                    "kind": kind, "start": start, "end": end,
                })
            current_calendar = calendar.open_sessions(start, end, connection=connection)
        verified: list[tuple[str, dict[str, object]]] = []
        for row in rows:
            version = str(row["data_version"])
            snapshot = self._verified_snapshot(row["snapshot_json"], version, frozen)
            verified.append((version, snapshot))
        if not verified:
            return {"state": "not_prepared", "data_version": None, "as_of_date": cutoff}

        projections = [
            (self._projection_version(version, cutoff), version, snapshot)
            for version, snapshot in verified
        ]
        selected = next((item for item in projections if item[0] == data_version), None) if data_version else projections[0]
        if selected is None:
            return {"state": "version_changed", "data_version": projections[0][0], "as_of_date": cutoff}
        projection_version, snapshot_version, snapshot = selected
        snapshot_sessions = {
            day: proof.get("content_sha256") for day, proof in snapshot["calendar"].items()
        }
        if current_calendar is None or current_calendar != snapshot_sessions:
            return {
                "state": "calendar_changed", "data_version": projection_version,
                "snapshot_version": snapshot_version, "as_of_date": cutoff,
            }
        if kind == HOLDINGS_KIND:
            return self._read_holdings(snapshot, frozen, cutoff, projection_version, snapshot_version)
        if kind == DIVIDEND_KIND:
            return self._read_dividend(snapshot, frozen, cutoff, projection_version, snapshot_version)
        return self._read_split(snapshot, frozen, projection_version, snapshot_version)

    @staticmethod
    def _not_disclosed(requirement: dict[str, str], cutoff: str) -> dict[str, object]:
        # Do not let the presence, row count, source version, or announcement
        # details of a later-prepared snapshot affect this public response.
        version = _hash({
            "schema_version": "fund-event-not-disclosed.v1",
            "requirement": requirement,
            "as_of_date": cutoff,
            "state": "not_disclosed",
        })
        if requirement["kind"] == HOLDINGS_KIND:
            return {
                "state": "not_disclosed", "scope_kind": HOLDINGS_KIND,
                "as_of_date": cutoff, "data_version": version,
            }
        return {
            "state": "not_disclosed", "scope_kind": DIVIDEND_KIND,
            "as_of_date": cutoff, "data_version": version,
        }

    @staticmethod
    def _projection_version(snapshot_version: str, as_of_date: str | None) -> str:
        return _hash({
            "schema_version": "fund-event-research-projection.v1",
            "snapshot_version": snapshot_version,
            "as_of_date": as_of_date,
        })

    @staticmethod
    def _verified_snapshot(raw: object, version: str, requirement: dict[str, str]) -> dict[str, object]:
        if not isinstance(raw, dict) or _hash(raw) != version:
            raise ValueError("fund event snapshot cannot be verified")
        symbol = {
            HOLDINGS_KIND: HOLDINGS_SYMBOL,
            DIVIDEND_KIND: DIVIDEND_SYMBOL,
            SPLIT_KIND: SPLIT_SYMBOL,
        }[requirement["kind"]]
        if (raw.get("schema_version") != "fund-event-source-snapshot.v1"
                or raw.get("requirement") != requirement
                or raw.get("symbol") != symbol
                or not isinstance(raw.get("calendar"), dict)
                or not isinstance(raw.get("source"), dict)):
            raise ValueError("fund event snapshot identity cannot be verified")
        expected_sources = {
            HOLDINGS_KIND: {"fund_basic": "fund_basic", "fund_portfolio": "fund_portfolio"},
            DIVIDEND_KIND: {"fund_basic": "fund_basic", "fund_div": "fund_div"},
            SPLIT_KIND: {
                "fund_basic": "fund_basic", "fund_daily": "fund_daily",
                "fund_share": "fund_share", "fund_adj": "fund_adj",
            },
        }[requirement["kind"]]
        for name, endpoint in expected_sources.items():
            proof = raw["source"].get(name)
            normalized = _source_provenance(proof, endpoint=endpoint)
            if not isinstance(proof, dict) or proof.get("count_scope") != "accepted_research_projection_rows":
                raise ValueError("fund event source count scope cannot be verified")
            if normalized["provider"] != "tushare":
                raise ValueError("fund event source provider cannot be verified")
        if any(not isinstance(day, str) or not isinstance(proof, dict)
               or _verified_calendar_document(proof) is None
               or proof["trade_date"] != day or not proof["is_open"]
               for day, proof in raw["calendar"].items()):
            raise ValueError("fund event calendar evidence cannot be verified")
        return raw

    @staticmethod
    def _read_holdings(
        snapshot: dict[str, object], requirement: dict[str, str], cutoff: str,
        data_version: str, snapshot_version: str,
    ) -> dict[str, object]:
        positions = snapshot.get("positions")
        report = snapshot.get("report")
        controls = snapshot.get("official_controls")
        if not isinstance(positions, list) or not isinstance(report, dict) or not isinstance(controls, dict):
            raise ValueError("fund holdings projection cannot be verified")
        positions = [dict(row) for row in positions if isinstance(row, dict)]
        index_count = sum(row.get("group") == "index_investment_top_10" for row in positions)
        active_count = sum(row.get("group") == "active_investment_top_5" for row in positions)
        complete = bool(snapshot.get("coverage_complete")) and index_count == 10 and active_count == 5
        denominator = _finite(controls.get("concentration_denominator_cny"), "NAV denominator", positive=True)
        index_value = sum(float(row["market_value_cny"]) for row in positions
                          if row.get("group") == "index_investment_top_10")
        active_value = sum(float(row["market_value_cny"]) for row in positions
                           if row.get("group") == "active_investment_top_5")
        for row in positions:
            if row.get("source_announcement_date") != HOLDINGS_ANNOUNCEMENT_DATE:
                raise ValueError("fund holding announcement cannot be verified")
            market_value = _finite(row.get("market_value_cny"), "holding market value")
            row["concentration_nav_ratio_percent"] = market_value / denominator * 100.0
        return {
            "state": "ready" if complete else "partial",
            "scope_kind": HOLDINGS_KIND,
            "symbol": HOLDINGS_SYMBOL,
            "as_of_date": cutoff,
            "data_version": data_version,
            "snapshot_version": snapshot_version,
            "report_period": report["report_period"],
            "report_type": report["report_type"],
            "report_announcement_date": report["announcement_date"],
            "report_scope": report["disclosure_scope"],
            "position_count": len(positions),
            "index_top10_count": index_count,
            "active_top5_count": active_count,
            "positions": positions,
            "concentration_denominator": {
                "basis": "official_ending_fund_net_assets",
                "amount_cny": denominator,
                "source_url": _HOLDINGS_FILING,
            },
            "metrics": {
                "index_top10_nav_ratio_percent": index_value / denominator * 100.0 if complete else None,
                "active_top5_nav_ratio_percent": active_value / denominator * 100.0 if complete else None,
            },
            "official_sector_summary": controls["sector_summary"],
            "official_active_investment_summary": controls["active_investment_summary"],
            "missing_symbols": snapshot.get("missing_symbols", []),
            "coverage_scope": "issuer-disclosed index-investment top ten and active-investment top five only",
        }

    @staticmethod
    def _read_dividend(
        snapshot: dict[str, object], requirement: dict[str, str], cutoff: str,
        data_version: str, snapshot_version: str,
    ) -> dict[str, object]:
        event = snapshot.get("event")
        verified = bool(snapshot.get("coverage_complete")) and isinstance(event, dict)
        events: list[dict[str, object]] = []
        if verified:
            assert isinstance(event, dict)
            item = dict(event)
            item["timeline"] = {
                "announcement": {"date": item["ann_date"], "status": "published"},
                "record": {"date": item["record_date"], "status": "upcoming" if cutoff < item["record_date"] else "completed"},
                "ex": {"date": item["ex_date"], "status": "not_ex_date" if cutoff < item["ex_date"] else "ex_date_passed"},
                "payment": {"date": item["pay_date"], "status": "not_paid" if cutoff < item["pay_date"] else "paid"},
            }
            events.append(item)
        return {
            "state": "ready" if verified else "partial",
            "scope_kind": DIVIDEND_KIND,
            "symbol": DIVIDEND_SYMBOL,
            "as_of_date": cutoff,
            "data_version": data_version,
            "snapshot_version": snapshot_version,
            "event_count": len(events),
            "event_observation_state": "verified" if events else "not_observed_or_conflicted",
            "events": events,
            "units": {"div_cash": "CNY_per_fund_share"},
            "negative_result_semantics": "no verified event observed is not evidence of zero dividends",
        }

    @staticmethod
    def _read_split(
        snapshot: dict[str, object], requirement: dict[str, str],
        data_version: str, snapshot_version: str,
    ) -> dict[str, object]:
        observations = snapshot.get("observations")
        missing = snapshot.get("missing")
        event = snapshot.get("event")
        if not isinstance(observations, list) or not isinstance(missing, dict) or not isinstance(event, dict):
            raise ValueError("ETF split projection cannot be verified")
        rows = [dict(row) for row in observations if isinstance(row, dict)]
        factor_control_valid = bool(snapshot.get("factor_event_control_valid"))
        price_control_valid = bool(snapshot.get("price_event_control_valid"))
        adjusted_allowed = factor_control_valid and price_control_valid
        if not adjusted_allowed:
            for row in rows:
                row["factor_adjusted_close_cny"] = None
        by_date = {str(row["trade_date"]): row for row in rows}
        before, after = by_date.get(SPLIT_REGISTRATION_DATE), by_date.get(SPLIT_EX_DATE)
        raw_return = None
        adjusted_return = None
        if before is not None and after is not None:
            raw_return = _return(before.get("raw_close_cny"), after.get("raw_close_cny"))
            required_dates_complete = (
                not missing.get("fund_daily_dates") and not missing.get("fund_adj_dates")
            )
            if required_dates_complete and adjusted_allowed:
                adjusted_return = _return(
                    before.get("factor_adjusted_close_cny"),
                    after.get("factor_adjusted_close_cny"),
                )
        share_before = by_date.get("20260701")
        share_register = by_date.get(SPLIT_REGISTRATION_DATE)
        share_change = None
        share_ratio = None
        switch_at_registration = None
        if share_before and share_register:
            left = share_before.get("share_ten_thousand")
            right = share_register.get("share_ten_thousand")
            if left is not None and right is not None and float(left) > 0:
                share_change = float(right) - float(left)
                share_ratio = float(right) / float(left)
                switch_at_registration = math.isclose(share_ratio, float(event["share_ratio"]), rel_tol=0.03)
        complete = bool(snapshot.get("coverage_complete"))
        return {
            "state": "ready" if complete and adjusted_return is not None else "partial",
            "scope_kind": SPLIT_KIND,
            "symbol": SPLIT_SYMBOL,
            "start_date": requirement["start_date"],
            "end_date": requirement["end_date"],
            "data_version": data_version,
            "snapshot_version": snapshot_version,
            "event": event,
            "session_dates": sorted(str(row["trade_date"]) for row in rows),
            "rows": rows,
            "missing": missing,
            "factor_event_control_valid": factor_control_valid,
            "price_event_control_valid": price_control_valid,
            "metrics": {
                "raw_price_return_20260702_to_20260703": raw_return,
                "split_adjusted_price_reference_return_20260702_to_20260703": adjusted_return,
                "share_observation_change_20260701_to_20260702_ten_thousand": share_change,
                "share_observation_ratio_20260701_to_20260702": share_ratio,
                "share_unit_switch_at_registration_date": switch_at_registration,
            },
            "units": {
                "raw_close_cny": "CNY_per_share", "factor_adjusted_close_cny": "CNY_per_share",
                "adj_factor": "dimensionless", "share_ten_thousand": "ten_thousand_shares",
                "return_ratio": "ratio",
            },
            "share_change_is_cash_flow": False,
            "factor_visibility_note": snapshot.get("factor_visibility_note"),
        }


def _normalize_daily_result(result: object, symbol: str, sessions: list[str]) -> tuple[list[dict[str, object]], dict[str, object]]:
    raw = list(getattr(result, "bars", ()))
    rows: list[dict[str, object]] = []
    for value in raw:
        row = _row_dict(value)
        day = _date(row.get("trade_date"), "trade_date")
        if str(row.get("ts_code", "")).upper() != symbol or day not in sessions:
            raise ValueError("ETF daily row is outside the exact split scope")
        rows.append({
            "trade_date": day,
            "close": _optional_finite(row.get("close"), "ETF close", positive=True),
            "pre_close": _optional_finite(row.get("pre_close"), "ETF previous close", positive=True),
            "pct_chg": _optional_finite(row.get("pct_chg"), "ETF daily change"),
        })
    if len({row["trade_date"] for row in rows}) != len(rows):
        raise ValueError("ETF daily rows contain conflicting date versions")
    return rows, _raw_provenance(result, "fund_daily", len(raw))


def _normalize_share_result(result: object, symbol: str, sessions: list[str]) -> tuple[list[dict[str, object]], dict[str, object]]:
    raw = list(getattr(result, "rows", ()))
    rows: list[dict[str, object]] = []
    for value in raw:
        row = _row_dict(value)
        day = _date(row.get("trade_date"), "trade_date")
        if str(row.get("ts_code", "")).upper() != symbol or day not in sessions:
            raise ValueError("ETF share row is outside the exact split scope")
        rows.append({"trade_date": day, "share_ten_thousand": _optional_finite(
            row.get("share_ten_thousand"), "ETF shares", positive=True,
        )})
    if len({row["trade_date"] for row in rows}) != len(rows):
        raise ValueError("ETF share rows contain conflicting date versions")
    return rows, _raw_provenance(result, "fund_share", len(raw))


def _normalize_adj_result(result: object, symbol: str, sessions: list[str]) -> tuple[list[dict[str, object]], dict[str, object]]:
    raw = list(getattr(result, "rows", ()))
    rows: list[dict[str, object]] = []
    for value in raw:
        row = _row_dict(value)
        day = _date(row.get("trade_date"), "trade_date")
        if str(row.get("ts_code", "")).upper() != symbol or day not in sessions:
            raise ValueError("ETF adjustment factor is outside the exact split scope")
        rows.append({"trade_date": day, "adj_factor": _optional_finite(
            row.get("adj_factor"), "adjustment factor", positive=True,
        )})
    if len({row["trade_date"] for row in rows}) != len(rows):
        raise ValueError("ETF adjustment factors contain conflicting date versions")
    return rows, _raw_provenance(result, "fund_adj", len(raw))


def _merge_dividend_rows(rows: list[dict[str, object]]) -> tuple[dict[str, object] | None, bool]:
    if not rows:
        return None, False
    identity_fields = ("ts_code", "ann_date", "record_date", "ex_date", "pay_date", "div_cash")
    date_fields = ("ann_date", "imp_anndate", "base_date", "record_date", "ex_date", "pay_date",
                   "earpay_date", "net_ex_date")
    optional_fields = ("imp_anndate", "base_date", "earpay_date", "net_ex_date")
    grouped: dict[tuple[object, ...], dict[str, object]] = {}
    conflict = False
    for row in rows:
        if str(row.get("ts_code", "")).upper() != DIVIDEND_SYMBOL:
            raise ValueError("fund dividend row is outside the exact symbol")
        if _date(row.get("ann_date"), "ann_date") != DIVIDEND_ANNOUNCEMENT_DATE:
            raise ValueError("fund dividend row is outside the exact announcement cohort")
        cash = _optional_finite(row.get("div_cash"), "cash distribution")
        normalized: dict[str, object] = {"ts_code": DIVIDEND_SYMBOL, "div_cash": cash}
        for field in date_fields:
            raw_value = row.get(field)
            normalized[field] = None if raw_value in (None, "") else _date(raw_value, field)
        identity = tuple(normalized[field] for field in identity_fields)
        current = grouped.get(identity)
        if current is None:
            grouped[identity] = normalized
            continue
        for field in optional_fields:
            incoming = normalized[field]
            if incoming in (None, ""):
                continue
            incoming = _date(incoming, field)
            prior = current[field]
            if prior not in (None, "") and _date(prior, field) != incoming:
                conflict = True
            else:
                current[field] = incoming
    if conflict or len(grouped) != 1:
        return None, True
    canonical = next(iter(grouped.values()))
    canonical["ts_code"] = DIVIDEND_SYMBOL
    if canonical["div_cash"] is None:
        return None, True
    return canonical, False


def _dividend_matches_anchor(event: dict[str, object]) -> bool:
    try:
        return (
            event.get("ts_code") == _DIVIDEND_ANCHOR["ts_code"]
            and event.get("ann_date") == _DIVIDEND_ANCHOR["ann_date"]
            and event.get("record_date") == _DIVIDEND_ANCHOR["record_date"]
            and event.get("ex_date") == _DIVIDEND_ANCHOR["ex_date"]
            and event.get("pay_date") == _DIVIDEND_ANCHOR["pay_date"]
            and math.isclose(float(event["div_cash"]), float(_DIVIDEND_ANCHOR["div_cash_cny_per_share"]), abs_tol=1e-12)
        )
    except (KeyError, TypeError, ValueError):
        return False
