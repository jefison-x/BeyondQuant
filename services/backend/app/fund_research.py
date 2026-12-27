"""Bounded, immutable fund NAV and listed ETF research snapshots."""

from __future__ import annotations

import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.contracts.market_scopes import FUND_SCOPES, check_fund_symbol

from .data_provider import (
    FundBasicRequest,
    FundDailyRequest,
    FundNavRequest,
    FundShareRequest,
)
from .db import PgStoreMixin, execute, fetch_one
from .market_readiness import _hash, _research_date, _source_provenance, _verified_calendar_document


FUND_NAV_KIND = "fund_nav_research"
ETF_PRICE_SHARE_KIND = "etf_price_share_research"
FUND_NAV_SYMBOL = FUND_SCOPES[FUND_NAV_KIND]["symbol"]
ETF_SYMBOL = FUND_SCOPES[ETF_PRICE_SHARE_KIND]["symbol"]
FUND_RESEARCH_SYMBOLS = {FUND_NAV_KIND: FUND_NAV_SYMBOL, ETF_PRICE_SHARE_KIND: ETF_SYMBOL}
FUND_RESEARCH_KINDS = tuple(FUND_RESEARCH_SYMBOLS)
ETF_BENCHMARK = FUND_SCOPES[ETF_PRICE_SHARE_KIND]["benchmark_symbol"]
MAX_FUND_CALENDAR_DAYS = 60
MAX_FUND_SESSIONS = 40
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_NAV_BASES = ("unit_nav", "adj_nav")
_TIMEZONE = ZoneInfo("Asia/Shanghai")


def fund_preparation_requirement(payload: dict) -> dict[str, str]:
    """Validate the closed public preparation contract and freeze its digest."""
    if (not isinstance(payload, dict)
            or set(payload) - {"symbol"} != {"scope_kind", "start_date", "end_date"}
            or payload.get("scope_kind") not in FUND_RESEARCH_KINDS):
        raise ValueError("fund preparation requires only scope_kind, start_date, end_date and optional symbol")
    start, end = (_research_date(payload[key], key) for key in ("start_date", "end_date"))
    span = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days + 1
    if not 1 <= span <= MAX_FUND_CALENDAR_DAYS:
        raise ValueError("fund preparation requires an ordered interval of at most 60 calendar days")
    kind = payload["scope_kind"]
    # v1 binds exactly one instrument per kind. Validate supplied symbols before
    # deriving the legacy requirement so old receipts remain reproducible.
    if "symbol" in payload:
        check_fund_symbol(kind, payload["symbol"])
    frozen = {
        "kind": kind,
        "schema_version": kind.replace("_", "-") + "-preparation.v1",
        "start_date": start,
        "end_date": end,
    }
    return {**frozen, "requirement_sha256": _hash(frozen)}


def _validated_requirement(requirement: dict) -> dict[str, str]:
    if not isinstance(requirement, dict):
        raise ValueError("fund scope does not match its frozen requirement")
    try:
        frozen = fund_preparation_requirement({
            "scope_kind": requirement.get("kind"),
            "start_date": requirement.get("start_date"),
            "end_date": requirement.get("end_date"),
        })
    except (TypeError, ValueError) as error:
        raise ValueError("fund scope does not match its frozen requirement") from error
    if frozen != requirement:
        raise ValueError("fund scope does not match its frozen requirement")
    return frozen


def _date(value: object, field: str) -> str:
    normalized = _research_date(value, field)
    if normalized != value:
        # Research API dates accept the same compact ISO normalization as its
        # frozen requirement, but snapshot rows are always canonical.
        value_text = str(value).replace("-", "") if isinstance(value, str) else ""
        if normalized != value_text:
            raise ValueError(f"{field} must be a canonical YYYYMMDD date")
    return normalized


def _finite_optional(value: object, field: str, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be finite numeric data")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be finite numeric data") from error
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"{field} must be finite positive data" if positive else f"{field} must be finite numeric data")
    return number


def _provenance(result: object, endpoint: str, row_count: int) -> dict[str, object]:
    raw = getattr(result, "provenance", None)
    if hasattr(raw, "as_dict"):
        raw = raw.as_dict()
    normalized = _source_provenance(raw, endpoint=endpoint)
    if normalized["row_count"] != row_count:
        raise ValueError("fund provider provenance row count is inconsistent")
    return normalized


def _row_dict(row: object) -> dict[str, object]:
    if hasattr(row, "as_dict"):
        value = row.as_dict()
    elif isinstance(row, dict):
        value = row
    elif hasattr(row, "__dict__"):
        value = vars(row)
    else:
        raise ValueError("fund provider returned an invalid row")
    if not isinstance(value, dict):
        raise ValueError("fund provider returned an invalid row")
    return dict(value)


def _return(values: list[float]) -> float | None:
    if len(values) < 2 or values[0] <= 0:
        return None
    return values[-1] / values[0] - 1.0


def _drawdown(values: list[float], dates: list[str]) -> tuple[float | None, str | None, str | None]:
    if len(values) < 2 or len(dates) != len(values):
        return None, None, None
    peak = values[0]
    peak_date = dates[0]
    worst = 0.0
    worst_peak_date = dates[0]
    worst_trough_date = dates[0]
    for day, value in zip(dates, values, strict=True):
        if value > peak:
            peak, peak_date = value, day
        drawdown = value / peak - 1.0
        if drawdown < worst:
            worst, worst_peak_date, worst_trough_date = drawdown, peak_date, day
    return worst, worst_peak_date, worst_trough_date


class FundResearchStore(PgStoreMixin):
    """Persist immutable source bundles and project bounded historical metrics."""

    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_fund_research_snapshots (
            data_version TEXT PRIMARY KEY CHECK (data_version ~ '^[0-9a-f]{64}$'),
            scope_kind TEXT NOT NULL CHECK (scope_kind IN ('fund_nav_research','etf_price_share_research')),
            start_date TEXT NOT NULL CHECK (start_date ~ '^[0-9]{8}$'),
            end_date TEXT NOT NULL CHECK (end_date ~ '^[0-9]{8}$'),
            snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """CREATE INDEX IF NOT EXISTS market_fund_research_snapshots_scope
            ON market_fund_research_snapshots(scope_kind,start_date,end_date,imported_at DESC,data_version)""",
    ]

    def prepare(self, requirement: dict, *, automation, calendar, provider_factory) -> str | None:
        """Fetch and atomically freeze one exact, historical source bundle.

        The method only prepares the two ADR-approved symbols. Partial provider
        coverage is retained for transparent reads; metrics are withheld later
        unless the visible session set is complete.
        """
        frozen = _validated_requirement(requirement)
        start, end, kind = frozen["start_date"], frozen["end_date"], frozen["kind"]
        today = datetime.now(_TIMEZONE).strftime("%Y%m%d")
        if end >= today:
            return "fund_not_historical"

        provider = None
        sessions = calendar.open_sessions(start, end)
        if sessions is None:
            provider = provider_factory()
            automation.refresh_calendar(provider, start_date=start, end_date=end, only_missing=True)
            sessions = calendar.open_sessions(start, end)
        if sessions is None:
            return "fund_calendar_incomplete"
        if not sessions:
            return "fund_no_sessions"
        if len(sessions) < 2:
            return "fund_requires_two_sessions"
        if len(sessions) > MAX_FUND_SESSIONS:
            return "fund_too_many_sessions"

        if provider is None:
            provider = provider_factory()
        if kind == FUND_NAV_KIND:
            symbol, market = FUND_NAV_SYMBOL, "O"
        else:
            symbol, market = ETF_SYMBOL, "E"

        basic_result = provider.fetch_fund_basic(FundBasicRequest(market=market, ts_code=symbol))
        basic_rows = list(getattr(basic_result, "rows", ()))
        if (len(basic_rows) != 1 or str(getattr(basic_rows[0], "ts_code", "")).upper() != symbol
                or str(getattr(basic_rows[0], "market", "")).upper() != market):
            raise ValueError("fund identity was not verified for the exact approved symbol")
        basic = _row_dict(basic_rows[0])
        sources = {"fund_basic": _provenance(basic_result, "fund_basic", len(basic_rows))}
        observations: dict[str, list[dict[str, object]]] = {}
        coverage_complete = True

        if kind == FUND_NAV_KIND:
            result = provider.fetch_fund_nav(FundNavRequest(ts_code=symbol, start_date=start, end_date=end))
            rows = [_row_dict(item) for item in getattr(result, "rows", ())]
            normalized: list[dict[str, object]] = []
            for row in rows:
                if str(row.get("ts_code", "")).upper() != symbol:
                    raise ValueError("provider returned NAV for another fund")
                nav_date = _date(row.get("nav_date"), "nav_date")
                ann_raw = row.get("ann_date")
                ann_date = None if ann_raw in (None, "") else _date(ann_raw, "ann_date")
                if not start <= nav_date <= end or nav_date not in sessions:
                    raise ValueError("provider returned NAV outside the exact verified sessions")
                if ann_date is not None and ann_date < nav_date:
                    raise ValueError("provider returned NAV announced before its NAV date")
                normalized.append({
                    "ts_code": symbol, "nav_date": nav_date, "ann_date": ann_date,
                    "unit_nav": _finite_optional(row.get("unit_nav"), "unit_nav", positive=True),
                    "accum_nav": _finite_optional(row.get("accum_nav"), "accum_nav", positive=True),
                    "adj_nav": _finite_optional(row.get("adj_nav"), "adj_nav", positive=True),
                })
            if len({row["nav_date"] for row in normalized}) != len(normalized):
                raise ValueError("provider returned conflicting NAV versions for one date")
            observations["nav"] = sorted(normalized, key=lambda row: str(row["nav_date"]))
            sources["fund_nav"] = _provenance(result, "fund_nav", len(normalized))
            nav_by_date = {str(row["nav_date"]): row for row in normalized}
            coverage_complete = all(
                day in nav_by_date
                and nav_by_date[day]["ann_date"] is not None
                and str(nav_by_date[day]["ann_date"]) <= today
                and nav_by_date[day]["unit_nav"] is not None
                for day in sessions
            )
        else:
            daily_result = provider.fetch_fund_daily(FundDailyRequest(symbol, start, end))
            daily_rows: list[dict[str, object]] = []
            for raw in getattr(daily_result, "bars", ()):
                row = _row_dict(raw)
                trade_date = _date(row.get("trade_date"), "trade_date")
                if str(row.get("ts_code", "")).upper() != symbol or trade_date not in sessions:
                    raise ValueError("provider returned ETF prices outside the exact verified sessions")
                close = _finite_optional(row.get("close"), "ETF close", positive=True)
                daily_rows.append({"trade_date": trade_date, "close": close})
            if len({row["trade_date"] for row in daily_rows}) != len(daily_rows):
                raise ValueError("provider returned conflicting ETF price versions for one date")
            observations["fund_daily"] = sorted(daily_rows, key=lambda row: str(row["trade_date"]))
            sources["fund_daily"] = _provenance(daily_result, "fund_daily", len(daily_rows))

            share_result = provider.fetch_fund_share(FundShareRequest(symbol, start, end))
            share_rows: list[dict[str, object]] = []
            for raw in getattr(share_result, "rows", ()):
                row = _row_dict(raw)
                trade_date = _date(row.get("trade_date"), "trade_date")
                if str(row.get("ts_code", "")).upper() != symbol or trade_date not in sessions:
                    raise ValueError("provider returned ETF shares outside the exact verified sessions")
                share = _finite_optional(row.get("share_ten_thousand"), "ETF shares", positive=True)
                if share is None:
                    raise ValueError("provider returned a missing ETF share count")
                share_rows.append({"trade_date": trade_date, "share_ten_thousand": share})
            if len({row["trade_date"] for row in share_rows}) != len(share_rows):
                raise ValueError("provider returned conflicting ETF share versions for one date")
            observations["fund_share"] = sorted(share_rows, key=lambda row: str(row["trade_date"]))
            sources["fund_share"] = _provenance(share_result, "fund_share", len(share_rows))

            index_result = provider.fetch_index_daily(ETF_BENCHMARK, start, end)
            index_rows: list[dict[str, object]] = []
            for raw in getattr(index_result, "bars", ()):
                row = _row_dict(raw)
                trade_date = _date(row.get("trade_date"), "trade_date")
                if str(row.get("ts_code", "")).upper() != ETF_BENCHMARK or trade_date not in sessions:
                    raise ValueError("provider returned benchmark outside the exact verified sessions")
                close = _finite_optional(row.get("close"), "benchmark close", positive=True)
                if close is None:
                    raise ValueError("provider returned a missing benchmark close")
                index_rows.append({"trade_date": trade_date, "close": close})
            if len({row["trade_date"] for row in index_rows}) != len(index_rows):
                raise ValueError("provider returned conflicting benchmark versions for one date")
            observations["benchmark_daily"] = sorted(index_rows, key=lambda row: str(row["trade_date"]))
            sources["index_daily"] = _provenance(index_result, "index_daily", len(index_rows))
            daily_dates = {str(row["trade_date"]): row for row in daily_rows}
            index_dates = {str(row["trade_date"]): row for row in index_rows}
            share_dates = {str(row["trade_date"]): row for row in share_rows}
            coverage_complete = all(
                day in daily_dates and daily_dates[day]["close"] is not None
                and day in index_dates and index_dates[day]["close"] is not None
                and day in share_dates and share_dates[day]["share_ten_thousand"] is not None
                for day in sessions
            )

        snapshot_content = {
            "schema_version": "fund-research-source-snapshot.v1",
            "requirement": frozen,
            "symbol": symbol,
            "market": market,
            "identity": basic,
            "calendar": None,
            "source": sources,
            "observations": observations,
            "units": ({"nav": "CNY_per_share"} if kind == FUND_NAV_KIND else {
                "etf_close": "CNY_per_share", "benchmark_close": "index_point",
                "fund_share": "ten_thousand_shares",
            }),
            "prepared_on": today,
        }

        # Calendar is verified again under the same transaction as immutable
        # snapshot persistence, so a concurrent repair cannot mix generations.
        with self._transaction() as connection:
            current_sessions = calendar.open_sessions(start, end, connection=connection)
            if current_sessions != sessions:
                return "fund_calendar_incomplete"
            calendar_proofs = {
                day: calendar._verified_session(connection, day) for day in sessions
            }
            if any(proof.get("content_sha256") != sessions[day]
                   or _verified_calendar_document(proof) is None
                   for day, proof in calendar_proofs.items()):
                return "fund_calendar_incomplete"
            snapshot_content["calendar"] = calendar_proofs
            version = _hash(snapshot_content)
            execute(connection, """INSERT INTO market_fund_research_snapshots
                (data_version,scope_kind,start_date,end_date,snapshot_json)
                VALUES (:version,:kind,:start,:end,:snapshot) ON CONFLICT (data_version) DO NOTHING""",
                {"version": version, "kind": kind, "start": start, "end": end,
                 "snapshot": snapshot_content})
        return None if coverage_complete else "fund_coverage_incomplete"

    def assess_conversation(self, requirement: dict, *, calendar) -> dict[str, object]:
        frozen = _validated_requirement(requirement)
        nav = frozen["kind"] == FUND_NAV_KIND
        start, end = frozen["start_date"], frozen["end_date"]
        if end >= datetime.now(_TIMEZONE).strftime("%Y%m%d"):
            return {"state": "not_published"}
        sessions = calendar.open_sessions(start, end)
        if sessions is None:
            return {"state": "calendar_incomplete"}
        count = len(sessions)
        if count < 2:
            return {"state": "no_sessions" if not count else "insufficient_sessions"}
        if count > MAX_FUND_SESSIONS:
            # A known calendar limit is a no-job outcome, not an uncertain write.
            return {"state": "fund_too_many_sessions", "verified_sessions": count,
                    "max_sessions": MAX_FUND_SESSIONS}
        if nav:
            result = self.read(frozen, calendar=calendar, as_of_date=end, nav_basis="unit_nav")
            required_cells = count
            missing_cells = max(0, count - int(result.get("visible_value_count", 0)))
        else:
            result = self.read(frozen, calendar=calendar)
            required_cells = 3 * count
            gaps = result.get("missing")
            missing_cells = sum(len(days) for days in gaps.values()) if isinstance(gaps, dict) else required_cells
        state = "not_published" if result.get("unpublished_nav_dates") else result["state"]
        return {
            "state": state, "required_session_count": count, "required_cell_count": required_cells,
            "missing_count": missing_cells, "ready_input_sha256": result.get("data_version"),
        }

    def read(
        self, requirement: dict, *, calendar, as_of_date: str | None = None,
        nav_basis: str | None = None, data_version: str | None = None,
    ) -> dict[str, object]:
        frozen = _validated_requirement(requirement)
        kind, start, end = frozen["kind"], frozen["start_date"], frozen["end_date"]
        if data_version is not None and (not isinstance(data_version, str) or not _SHA256.fullmatch(data_version)):
            raise ValueError("data_version must be a SHA-256 digest")
        if kind == FUND_NAV_KIND:
            if as_of_date is None:
                raise ValueError("NAV research requires an explicit end-of-day as_of_date")
            cutoff = _date(as_of_date, "as_of_date")
            if cutoff >= datetime.now(_TIMEZONE).strftime("%Y%m%d"):
                raise ValueError("NAV as_of_date must be a completed historical date")
            basis = "unit_nav" if nav_basis is None else nav_basis
            if basis not in _NAV_BASES:
                raise ValueError("nav_basis must be unit_nav or adj_nav")
        else:
            if as_of_date is not None or nav_basis is not None:
                raise ValueError("ETF price and share research does not accept NAV visibility arguments")
            cutoff = None
            basis = None

        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            rows = execute(connection, """SELECT data_version,snapshot_json
                FROM market_fund_research_snapshots
                WHERE scope_kind=:kind AND start_date=:start AND end_date=:end
                ORDER BY imported_at DESC,data_version DESC""", {
                    "kind": kind, "start": start, "end": end,
                })
            current_calendar = calendar.open_sessions(start, end, connection=connection)
        verified: list[tuple[str, dict[str, object]]] = []
        for row in rows:
            snapshot_version = str(row["data_version"])
            snapshot = self._verified_snapshot(row["snapshot_json"], snapshot_version, frozen)
            verified.append((snapshot_version, snapshot))
        if not verified:
            if current_calendar is not None and len(current_calendar) > MAX_FUND_SESSIONS:
                return {"state": "fund_too_many_sessions", "data_version": None,
                        "verified_sessions": len(current_calendar), "max_sessions": MAX_FUND_SESSIONS}
            return {"state": "not_prepared", "data_version": None}

        # Version binds the projection's visibility and NAV series in addition
        # to the immutable source snapshot. Older projections remain readable.
        projected = [
            (self._projection_version(snapshot_version, cutoff, basis), snapshot_version, snapshot)
            for snapshot_version, snapshot in verified
        ]
        selected = next((entry for entry in projected if entry[0] == data_version), None) if data_version else projected[0]
        if selected is None:
            current = projected[0][0]
            return {"state": "version_changed", "data_version": current}
        projection_version, snapshot_version, snapshot = selected
        snapshot_sessions = {
            day: proof.get("content_sha256") for day, proof in snapshot["calendar"].items()
        }
        if current_calendar is None or current_calendar != snapshot_sessions:
            return {
                "state": "calendar_changed",
                "data_version": projection_version,
                "snapshot_version": snapshot_version,
            }
        session_dates = sorted(snapshot["calendar"])
        if len(session_dates) < 2 or len(session_dates) > MAX_FUND_SESSIONS:
            raise ValueError("fund snapshot session count cannot be verified")
        for day, proof in snapshot["calendar"].items():
            document = _verified_calendar_document(proof)
            if (document is None or document["trade_date"] != day or not document["is_open"]
                    or not _SHA256.fullmatch(str(proof.get("content_sha256", "")))):
                raise ValueError("fund snapshot calendar proof cannot be verified")
        for name, endpoint in self._expected_sources(kind).items():
            _source_provenance(snapshot["source"].get(name), endpoint=endpoint)
        if kind == FUND_NAV_KIND:
            return self._read_nav(snapshot, projection_version, snapshot_version, frozen, cutoff, basis)
        return self._read_etf(snapshot, projection_version, snapshot_version, frozen, session_dates)

    @staticmethod
    def _expected_sources(kind: str) -> dict[str, str]:
        if kind == FUND_NAV_KIND:
            return {"fund_basic": "fund_basic", "fund_nav": "fund_nav"}
        return {
            "fund_basic": "fund_basic", "fund_daily": "fund_daily",
            "fund_share": "fund_share", "index_daily": "index_daily",
        }

    @staticmethod
    def _projection_version(snapshot_version: str, as_of_date: str | None, nav_basis: str | None) -> str:
        return _hash({
            "schema_version": "fund-research-projection.v1",
            "snapshot_version": snapshot_version,
            "as_of_date": as_of_date,
            "nav_basis": nav_basis,
        })

    @staticmethod
    def _verified_snapshot(raw: object, version: str, requirement: dict[str, str]) -> dict[str, object]:
        if not isinstance(raw, dict) or _hash(raw) != version:
            raise ValueError("fund research snapshot cannot be verified")
        if (raw.get("schema_version") != "fund-research-source-snapshot.v1"
                or raw.get("requirement") != requirement
                or raw.get("symbol") != FUND_RESEARCH_SYMBOLS[requirement["kind"]]
                or not isinstance(raw.get("identity"), dict)
                or str(raw["identity"].get("ts_code")).upper() != raw["symbol"]
                or str(raw["identity"].get("market")).upper() != ("O" if requirement["kind"] == FUND_NAV_KIND else "E")
                or not isinstance(raw.get("calendar"), dict)
                or not isinstance(raw.get("source"), dict)
                or not isinstance(raw.get("observations"), dict)):
            raise ValueError("fund research snapshot identity cannot be verified")
        calendar = raw["calendar"]
        if any(not isinstance(day, str) or not isinstance(proof, dict) for day, proof in calendar.items()):
            raise ValueError("fund research snapshot calendar cannot be verified")
        if sorted(calendar) != sorted(day for day in calendar if requirement["start_date"] <= day <= requirement["end_date"]):
            raise ValueError("fund research snapshot calendar dates are outside the requirement")
        return raw

    @staticmethod
    def _read_nav(
        snapshot: dict[str, object], data_version: str, snapshot_version: str,
        requirement: dict[str, str], as_of_date: str, basis: str,
    ) -> dict[str, object]:
        sessions = sorted(day for day in snapshot["calendar"] if day <= as_of_date)
        all_rows = snapshot["observations"].get("nav", [])
        if not isinstance(all_rows, list):
            raise ValueError("fund NAV observations cannot be verified")
        visible: dict[str, dict[str, object]] = {}
        missing_announcements: list[str] = []
        unpublished: list[str] = []
        for row in all_rows:
            if not isinstance(row, dict):
                raise ValueError("fund NAV observations cannot be verified")
            day = _date(row.get("nav_date"), "nav_date")
            if day > as_of_date:
                continue
            ann = row.get("ann_date")
            if ann is None:
                missing_announcements.append(day)
                continue
            ann_date = _date(ann, "ann_date")
            if ann_date < day:
                raise ValueError("fund NAV announcement date cannot be verified")
            if ann_date > as_of_date:
                unpublished.append(day)
                continue
            if day not in snapshot["calendar"] or day > requirement["end_date"]:
                raise ValueError("fund NAV date is outside the frozen calendar")
            if day in visible:
                raise ValueError("fund NAV has conflicting versions for one date")
            value = _finite_optional(row.get(basis), basis, positive=True)
            visible[day] = {
                "nav_date": day, "ann_date": ann_date,
                "unit_nav": _finite_optional(row.get("unit_nav"), "unit_nav", positive=True),
                "accum_nav": _finite_optional(row.get("accum_nav"), "accum_nav", positive=True),
                "adj_nav": _finite_optional(row.get("adj_nav"), "adj_nav", positive=True),
                "value": value,
            }
        missing = [day for day in sessions if day not in visible or visible[day]["value"] is None]
        eligible_dates = [day for day in sessions
                          if day in visible and visible[day]["value"] is not None]
        values = [float(visible[day]["value"]) for day in eligible_dates]
        complete = bool(sessions) and not missing and len(values) == len(sessions)
        enough = len(values) >= 2
        max_drawdown, peak_date, trough_date = _drawdown(values, eligible_dates)
        comparison_note = None
        if complete and enough and peak_date is not None and max_drawdown is not None and max_drawdown < 0:
            peak_value = values[eligible_dates.index(peak_date)]
            relation = "高于" if values[-1] > peak_value else "低于" if values[-1] < peak_value else "等于"
            comparison_note = (
                f"区间末日 {eligible_dates[-1]} 净值 {values[-1]} {relation}最大回撤起点 "
                f"{peak_date} 的净值 {peak_value}。回撤起点不一定是全区间最高点。"
            )
        metrics = {
            "return_ratio": _return(values) if complete and enough else None,
            "maximum_drawdown_ratio": max_drawdown if complete and enough else None,
            "maximum_drawdown_peak_date": peak_date if complete and enough else None,
            "maximum_drawdown_trough_date": trough_date if complete and enough else None,
        }
        state = "ready" if complete and enough else ("insufficient_observations" if not enough else "partial")
        rows = [visible[day] for day in sessions if day in visible]
        return {
            "state": state,
            "data_version": data_version,
            "snapshot_version": snapshot_version,
            "scope_kind": FUND_NAV_KIND,
            "symbol": FUND_NAV_SYMBOL,
            "fund_name": snapshot["identity"].get("name"),
            "start_date": requirement["start_date"],
            "end_date": requirement["end_date"],
            "as_of_date": as_of_date,
            "visibility": "end_of_day",
            "visibility_note": "按公告日期筛选至截止日日终。公告时刻和历史修订链未核验，无法确认收盘时已可见或数值未经修订。",
            "nav_basis": basis,
            "session_dates": sessions,
            "rows": rows,
            "eligible_session_count": len(sessions),
            "visible_nav_count": len(visible),
            "visible_value_count": len(values),
            "missing_nav_dates": missing,
            "unpublished_nav_dates": sorted(unpublished),
            "missing_announcement_dates": sorted(missing_announcements),
            "metrics": metrics,
            "comparison_note": comparison_note,
            "units": {"nav": "CNY_per_share", "return_ratio": "ratio", "maximum_drawdown_ratio": "ratio"},
            "source": {"provider": "Tushare", "nav_endpoint": "fund_nav"},
        }

    @staticmethod
    def _read_etf(
        snapshot: dict[str, object], data_version: str, snapshot_version: str,
        requirement: dict[str, str], session_dates: list[str],
    ) -> dict[str, object]:
        observations = snapshot["observations"]
        etf_raw = observations.get("fund_daily", [])
        benchmark_raw = observations.get("benchmark_daily", [])
        share_raw = observations.get("fund_share", [])
        if not all(isinstance(value, list) for value in (etf_raw, benchmark_raw, share_raw)):
            raise ValueError("ETF research observations cannot be verified")
        def by_date(items: list[dict[str, object]], field: str) -> dict[str, float | None]:
            result: dict[str, float | None] = {}
            for row in items:
                if not isinstance(row, dict):
                    raise ValueError("ETF research observation cannot be verified")
                day = _date(row.get("trade_date"), "trade_date")
                if day not in session_dates or day in result:
                    raise ValueError("ETF research observation date cannot be verified")
                result[day] = _finite_optional(row.get(field), field, positive=True)
            return result
        etf = by_date(etf_raw, "close")
        benchmark = by_date(benchmark_raw, "close")
        shares = by_date(share_raw, "share_ten_thousand")
        price_common = [day for day in session_dates if day in etf and etf[day] is not None
                        and day in benchmark and benchmark[day] is not None]
        share_dates = [day for day in session_dates if day in shares and shares[day] is not None]
        missing = {
            "etf_price_dates": [day for day in session_dates if day not in etf or etf[day] is None],
            "benchmark_dates": [day for day in session_dates if day not in benchmark or benchmark[day] is None],
            "share_dates": [day for day in session_dates if day not in shares or shares[day] is None],
        }
        price_complete = not missing["etf_price_dates"] and not missing["benchmark_dates"]
        share_complete = not missing["share_dates"]
        price_enough = len(price_common) >= 2
        share_enough = len(share_dates) >= 2
        etf_values = [float(etf[day]) for day in price_common if etf[day] is not None]
        benchmark_values = [float(benchmark[day]) for day in price_common if benchmark[day] is not None]
        share_values = [float(shares[day]) for day in share_dates if shares[day] is not None]
        share_change = share_values[-1] - share_values[0] if share_complete and share_enough else None
        rows = [{
            "trade_date": day,
            "etf_close": etf[day],
            "benchmark_close": benchmark[day],
            "share_ten_thousand": shares.get(day),
        } for day in price_common]
        complete = price_complete and share_complete
        enough = price_enough and share_enough
        return {
            "state": "ready" if complete and enough else ("insufficient_observations" if not enough else "partial"),
            "data_version": data_version,
            "snapshot_version": snapshot_version,
            "scope_kind": ETF_PRICE_SHARE_KIND,
            "symbol": ETF_SYMBOL,
            "benchmark_symbol": ETF_BENCHMARK,
            "fund_name": snapshot["identity"].get("name"),
            "start_date": requirement["start_date"],
            "end_date": requirement["end_date"],
            "session_dates": session_dates,
            "price_common_dates": price_common,
            "share_observation_dates": share_dates,
            "rows": rows,
            "share_rows": [{"trade_date": day, "share_ten_thousand": shares[day]} for day in share_dates],
            "missing": missing,
            "metrics": {
                "etf_price_return_ratio": _return(etf_values) if price_complete and price_enough else None,
                "benchmark_price_return_ratio": _return(benchmark_values) if price_complete and price_enough else None,
                "share_change_ten_thousand": share_change,
                "share_change_ratio": _return(share_values) if share_complete and share_enough else None,
            },
            "units": {
                "etf_close": "CNY_per_share", "benchmark_close": "index_point",
                "share_ten_thousand": "ten_thousand_shares",
                "price_return_ratio": "ratio", "share_change_ten_thousand": "ten_thousand_shares",
                "share_change_ratio": "ratio",
            },
            "price_return_includes_dividend_reinvestment": False,
            "share_change_is_cash_flow": False,
            "share_observation_visibility": "historical_completed_window_only",
            "source": {"provider": "Tushare", "price_endpoint": "fund_daily",
                       "benchmark_endpoint": "index_daily", "share_endpoint": "fund_share"},
        }
