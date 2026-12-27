"""Immutable daily SW2021 level-one snapshots owned by the Data Plane."""

from __future__ import annotations

import math
import re
from statistics import stdev
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from . import research_progress
from .quant_metrics import decimal, display, return_ranking
from .data_provider import SW2021_LEVEL1_COUNT, SwIndustryCatalogue, SwIndustryDailyResult
from .db import PgStoreMixin, execute, fetch_one
from .market_readiness import (
    _hash, _source_provenance, _source_timestamp, _verified_calendar_document, _verified_index_daily_document,
)

from .industry_preparation import (
    BREADTH_REPAIR_KIND, COMPARISON_FIELDS as _FIELDS, COMPARISON_INDEXES,
    INDUSTRY_CODE as _CODE, MAX_COMPARISON_SESSIONS, industry_conversation_scope, industry_preparation_requirement,
)


_VERSION = re.compile(r"[0-9a-f]{64}")


def _comparison_metrics(dates, snapshots, benchmarks, fields):
    """Same-window percentages only. Do not read fields outside the requested projection."""
    if "close" not in fields:
        return None
    end = datetime.strptime(dates[-1], "%Y%m%d")
    monday = end - timedelta(days=end.weekday())
    start = monday.strftime("%Y%m%d")
    prior = (monday - timedelta(days=7)).strftime("%Y%m%d")
    latest = [d for d in dates if d >= start]
    previous = [d for d in dates if prior <= d < start]

    def change(a, b):
        if not a or a <= 0 or b is None:
            return None
        value = (Decimal(str(b)) / Decimal(str(a)) - 1) * 100
        return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    prices, amounts = {}, {}
    for day in dates:
        for row in snapshots[day]["rows"]:
            code = row["index_code"]
            prices.setdefault(code, {})[day] = row["close"]
            if "amount_ten_thousand_cny" in fields:
                amounts.setdefault(code, {})[day] = Decimal(str(row["amount_ten_thousand_cny"]))
    for (day, code), row in benchmarks.items():
        if day in dates:
            prices.setdefault(code, {})[day] = row["close"]
    rows = []
    turnover = []
    risk = []
    for code, close in prices.items():
        amount = amounts.get(code)
        values = [close[d] for d in dates]
        peak, worst = values[0], 0.0
        for value in values:
            peak = max(peak, value)
            worst = min(worst, value / peak - 1)
        returns = [b / a - 1 for a, b in zip(values, values[1:])]
        volatility = round(stdev(returns) * math.sqrt(252) * 100, 4) if len(returns) > 1 else None
        risk.append([code, round(worst * 100, 4), volatility, values[0], values[-1]])
        def average(days):
            return sum(amount[d] for d in days) / len(days) if amount and days else None
        if amount:
            turnover.append([code, *[
                float((value / 10000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                if value is not None else None
                for value in (amount[dates[0]], amount[dates[-1]], average(previous), average(latest))
            ]])
        rows.append([code,
                     change(close[dates[0]], close[dates[-1]]) if len(dates) > 1 else None,
                     change(close[latest[0]], close[latest[-1]]) if len(latest) > 1 else None,
                     change(close[previous[-1]], close[latest[-1]]) if previous else None,
                     change(amount[dates[0]], amount[dates[-1]]) if amount and len(dates) > 1 else None,
                     change(average(previous), average(latest))])
    # Compare like for like using the same displayed precision as the table.
    # Do not turn a tie, a missing benchmark or an absent base into a win.
    bases = ["window_return", "latest_first_close_return", "previous_last_close_return"]
    by_code = {row[0]: row for row in rows}
    winners = {}
    for column, base in enumerate(bases, 1):
        if not all(code in by_code and by_code[code][column] is not None for code in COMPARISON_INDEXES):
            continue
        threshold = max(by_code[code][column] for code in COMPARISON_INDEXES)
        winners[base] = [code for code, row in by_code.items() if code not in COMPARISON_INDEXES
                         and row[column] is not None and row[column] > threshold]
    result = {"unit": "percent", "previous_sessions": previous, "latest_sessions": latest,
            "above_all_three_benchmarks": winners,
            "columns": ["code", *bases,
                        "window_endpoint_amount_change", "latest_vs_previous_daily_mean_amount_change"],
            "rows": rows,
            "turnover": {"unit": "亿元", "columns": ["code", "window_first", "window_last",
                         "previous_daily_mean", "latest_daily_mean"], "rows": turnover} if turnover else None}
    if len(dates) > MAX_COMPARISON_SESSIONS:
        # Rank on unrounded prices. The drawdown peak and returns series do not reset at boundaries.
        def rank(row):
            closes = prices[row[0]]
            return -closes[dates[-1]] / closes[dates[0]]
        rows.sort(key=rank)
        risk.sort(key=rank)
        result["risk"] = {"annualization_sessions": 252, "columns": [
            "code", "max_drawdown_pct", "annualized_volatility_pct", "first_close", "last_close",
        ], "rows": risk}
    return result


def _coverage(dates):
    return {"verified_sessions": len(dates),
            "segment_count": math.ceil(len(dates) / MAX_COMPARISON_SESSIONS),
            "segment_sessions": MAX_COMPARISON_SESSIONS,
            "projection": "endpoints_only" if len(dates) > MAX_COMPARISON_SESSIONS else "all_sessions"}


class UnknownIndustryCode(ValueError):
    pass


class IndustryMarketDataStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_sw2021_range_pages (
            request_key TEXT PRIMARY KEY,
            content_sha256 TEXT NOT NULL,
            page_json JSONB NOT NULL,
            checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """CREATE TABLE IF NOT EXISTS market_sw2021_level1_sessions (
            data_version TEXT PRIMARY KEY CHECK (data_version ~ '^[0-9a-f]{64}$'),
            trade_date TEXT NOT NULL CHECK (trade_date ~ '^[0-9]{8}$'),
            snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """CREATE INDEX IF NOT EXISTS market_sw2021_level1_sessions_date
            ON market_sw2021_level1_sessions(trade_date, imported_at DESC, data_version)""",
        """CREATE TABLE IF NOT EXISTS market_sw2021_breadth_snapshots (
            data_version TEXT PRIMARY KEY CHECK (data_version ~ '^[0-9a-f]{64}$'),
            start_date TEXT NOT NULL CHECK (start_date ~ '^[0-9]{8}$'),
            end_date TEXT NOT NULL CHECK (end_date ~ '^[0-9]{8}$'),
            snapshot_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """CREATE INDEX IF NOT EXISTS market_sw2021_breadth_scope
            ON market_sw2021_breadth_snapshots(start_date, end_date, imported_at DESC, data_version)""",
    ]

    def open_sessions(self, start: str, end: str, *, connection=None) -> dict[str, str] | None:
        """Return open dates and content proofs for a verified calendar interval."""
        first, last = (datetime.strptime(value, "%Y%m%d").date() for value in (start, end))
        query = """SELECT trade_date, is_open, exchange, previous_open_date,
                data_source, request_fingerprint, retrieved_at, content_sha256
            FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date"""
        params = {"start": start, "end": end}
        rows = self._execute(query, params) if connection is None else execute(connection, query, params)
        if len(rows) != (last - first).days + 1:
            return None
        expected = [(first + timedelta(days=offset)).strftime("%Y%m%d")
                    for offset in range((last - first).days + 1)]
        if [row["trade_date"] for row in rows] != expected:
            return None
        sessions = [_verified_calendar_document(row) for row in rows]
        if any(session is None for session in sessions):
            return None
        return {row["trade_date"]: row["content_sha256"] for row in rows if row["is_open"]}

    def range_input(self, provider, code, days, calendar):
        """Persist each validated code-range independently before assembling daily rows."""
        from .data_provider import Provenance, SwIndustryDailyBar

        scope = {"code": code, "calendar": {day: calendar[day] for day in days}}
        cached = self._fetch_one("""SELECT request_key,page_json,content_sha256 FROM market_sw2021_range_pages
            WHERE page_json->>'code'=:code AND checked_at>=now()-interval '24 hours'
              AND page_json->'calendar' @> CAST(:calendar AS jsonb)
            ORDER BY checked_at DESC,request_key LIMIT 1""", scope)
        if cached:
            # A stopped assembly may have already published a prefix of this page.
            # Verify the full original page, then project the still-missing dates.
            page = cached["page_json"]
            if (_hash(page) != cached["content_sha256"]
                    or _hash({"code": code, "calendar": page["calendar"]}) != cached["request_key"]):
                raise ValueError("SW2021 cached input digest mismatch")
            result = SwIndustryDailyResult(tuple(SwIndustryDailyBar(**bar) for bar in page["bars"]),
                                           Provenance(**page["provenance"]))
        else:
            result = provider.fetch_sw2021_level1_range(code, days[0], days[-1])
        proof = _source_provenance(result.provenance.as_dict(), endpoint="sw_daily")
        expected = set(page["calendar"]) if cached else set(days)
        observed = {bar.trade_date for bar in result.bars}
        if (proof["row_count"] != len(result.bars) or len(observed) != len(result.bars)
                or not observed <= expected or any(bar.index_code != code for bar in result.bars)):
            raise ValueError("SW2021 range payload does not match the requested series")
        if cached:
            if observed != expected:
                raise ValueError("SW2021 cached input has a missing session")
            return SwIndustryDailyResult(tuple(bar for bar in result.bars if bar.trade_date in scope["calendar"]),
                                         result.provenance)
        if observed == expected:
            page = {**scope, "bars": [asdict(bar) for bar in result.bars], "provenance": result.provenance.as_dict()}
            with self._transaction() as connection:
                research_progress.guard_current(connection)
                execute(connection, """INSERT INTO market_sw2021_range_pages (request_key,content_sha256,page_json)
                    VALUES (:key,:digest,:page) ON CONFLICT (request_key) DO UPDATE
                    SET content_sha256=excluded.content_sha256,page_json=excluded.page_json,checked_at=now()""",
                    {"key": _hash(scope), "digest": _hash(page), "page": page})
        return result

    def latest_sessions(self, sessions, *, connection=None):
        """Bulk-load the calendar-bound daily versions, verifying the snapshot digest for every day."""
        if not sessions:
            return {}
        sql = """SELECT DISTINCT ON (snapshot.trade_date) snapshot.trade_date,snapshot.data_version,
                snapshot.snapshot_json FROM market_sw2021_level1_sessions snapshot
            JOIN market_trading_sessions calendar USING (trade_date)
            WHERE snapshot.trade_date BETWEEN :first AND :last AND calendar.is_open
                AND snapshot.snapshot_json->'calendar'->>'content_sha256'=calendar.content_sha256
            ORDER BY snapshot.trade_date, snapshot.imported_at DESC, snapshot.data_version DESC"""
        params = {"first": min(sessions), "last": max(sessions)}
        rows = self._execute(sql, params) if connection is None else execute(connection, sql, params)
        result = dict.fromkeys(sessions)
        for row in rows:
            day = row["trade_date"]
            if day in sessions:
                result[day] = self._read_snapshot(row["snapshot_json"], day, row["data_version"])
        return result

    def latest_session(self, trade_date: str) -> dict[str, object] | None:
        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return self._latest_session(connection, trade_date)

    def _latest_session(self, connection, trade_date: str) -> dict[str, object] | None:
        row = fetch_one(connection, """SELECT snapshot.data_version, snapshot.snapshot_json
            FROM market_sw2021_level1_sessions snapshot
            JOIN market_trading_sessions calendar USING (trade_date)
            WHERE snapshot.trade_date=:date AND calendar.is_open
                AND snapshot.snapshot_json->'calendar'->>'content_sha256'=calendar.content_sha256
            ORDER BY snapshot.imported_at DESC, snapshot.data_version DESC LIMIT 1""", {"date": trade_date})
        return self._read_snapshot(row["snapshot_json"], trade_date, row["data_version"]) if row else None

    @staticmethod
    def _verified_session(connection, trade_date: str) -> dict[str, object]:
        row = fetch_one(connection, """SELECT trade_date, is_open, exchange, previous_open_date,
                data_source, request_fingerprint, retrieved_at, content_sha256
            FROM market_trading_sessions WHERE trade_date=:date""", {"date": trade_date})
        session = _verified_calendar_document(row) if row is not None else None
        if session is None or not session["is_open"]:
            raise ValueError("SW2021 snapshot requires a verified open trading session")
        return {
            **session, "data_source": row["data_source"], "request_fingerprint": row["request_fingerprint"],
            "retrieved_at": _source_timestamp(row["retrieved_at"], "calendar retrieved_at"),
            "content_sha256": row["content_sha256"],
        }

    def import_session(
        self, trade_date: str, catalogue: SwIndustryCatalogue, daily: SwIndustryDailyResult,
    ) -> dict[str, object]:
        """Keep prior content versions while safely replaying identical observations."""
        local_now = datetime.now(ZoneInfo("Asia/Shanghai"))
        if not isinstance(trade_date, str) or not re.fullmatch(r"[0-9]{8}", trade_date):
            raise ValueError("trade_date must use YYYYMMDD")
        session_date = datetime.strptime(trade_date, "%Y%m%d").date()
        if session_date > local_now.date() or (
            session_date == local_now.date() and local_now.strftime("%H:%M") < "18:30"
        ):
            raise ValueError("SW2021 daily snapshot is outside the publication window")
        industries = sorted((asdict(item) for item in catalogue.industries), key=lambda item: item["index_code"])
        codes = {item["index_code"] for item in industries}
        if (len(codes) != SW2021_LEVEL1_COUNT or len(industries) != len(codes)
                or any(not _CODE.fullmatch(item["index_code"]) or not item["industry_name"].strip()
                       for item in industries)):
            raise ValueError("invalid SW2021 level-one catalogue")
        rows = sorted((asdict(bar) for bar in daily.bars), key=lambda item: item["index_code"])
        if (len({row["index_code"] for row in rows}) != len(rows)
                or any(row["index_code"] not in codes or row["trade_date"] != trade_date for row in rows)):
            raise ValueError("SW2021 daily rows must belong to the exact catalogue and date")
        for row in rows:
            if any(value is not None and (type(value) not in (int, float) or not math.isfinite(value))
                   for value in (row[field] for field in _FIELDS)):
                raise ValueError("SW2021 daily values must be finite or null")
            if (row["close"] is None or row["close"] <= 0
                    or row["amount_ten_thousand_cny"] is not None and row["amount_ten_thousand_cny"] < 0):
                raise ValueError("invalid SW2021 close or amount")
        provenance = {
            "catalogue": _source_provenance(catalogue.provenance.as_dict(), endpoint="index_classify"),
            "daily": _source_provenance(daily.provenance.as_dict(), endpoint="sw_daily"),
        }
        if daily.range_proofs:
            proofs = [p.as_dict() for p in daily.range_proofs]
            if (len(proofs) != len(codes) or _hash(proofs) != provenance["daily"]["request_fingerprint"]
                    or sum(_source_provenance(p, endpoint="sw_daily")["row_count"] for p in proofs)
                    != provenance["daily"]["row_count"]):
                raise ValueError("invalid SW2021 source series evidence")
            provenance["range_inputs"] = proofs
        if provenance["catalogue"]["row_count"] != len(industries) or provenance["daily"]["row_count"] < len(rows):
            raise ValueError("SW2021 provider evidence does not match imported rows")
        with self._transaction() as connection:
            snapshot = {
                "schema_version": "sw2021-level1-session.v1",
                "trade_date": trade_date,
                "calendar": self._verified_session(connection, trade_date),
                "source": provenance,
                "industries": industries,
                "rows": rows,
                "units": {"close": "index_point", "amount_ten_thousand_cny": "ten_thousand_cny",
                          "pe": "ratio", "pb": "ratio"},
            }
            data_version = _hash(snapshot)
            research_progress.guard_current(connection)
            execute(connection, """INSERT INTO market_sw2021_level1_sessions (data_version,trade_date,snapshot_json)
                VALUES (:version,:date,:snapshot) ON CONFLICT (data_version) DO NOTHING""",
                {"version": data_version, "date": trade_date, "snapshot": snapshot})
        return self._project(snapshot, data_version)

    def read_session(self, trade_date: str, data_version: str) -> dict[str, object] | None:
        if not isinstance(data_version, str) or not _VERSION.fullmatch(data_version):
            raise ValueError("data_version must be a SHA-256 digest")
        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            row = fetch_one(connection, """SELECT snapshot_json
                FROM market_sw2021_level1_sessions WHERE trade_date=:date AND data_version=:version""",
                {"date": trade_date, "version": data_version})
            if row is None:
                return None
            return self._read_snapshot(row["snapshot_json"], trade_date, data_version)

    def _read_snapshot(self, snapshot: dict, trade_date: str, data_version: str) -> dict[str, object]:
        # Explicit historical reads verify the original calendar proof, not the mutable current row.
        calendar = _verified_calendar_document(snapshot["calendar"])
        if (_hash(snapshot) != data_version or snapshot["trade_date"] != trade_date
                or calendar is None or calendar["trade_date"] != trade_date or not calendar["is_open"]):
            raise ValueError("SW2021 snapshot cannot be verified")
        _source_provenance(snapshot["source"]["catalogue"], endpoint="index_classify")
        _source_provenance(snapshot["source"]["daily"], endpoint="sw_daily")
        return self._project(snapshot, data_version)

    def read_comparison(self, start: str, end: str, fields: list[str], *, data_version=None) -> dict[str, object]:
        scope = industry_preparation_requirement({"scope_kind": "sw2021_comparison", "start_date": start, "end_date": end})
        start, end = scope["start_date"], scope["end_date"]
        if (not isinstance(fields, list) or not 1 <= len(fields) <= len(_FIELDS)
                or any(field not in _FIELDS for field in fields) or len(set(fields)) != len(fields)):
            raise ValueError("select one or more unique SW2021 research fields")
        if data_version is not None and (not isinstance(data_version, str) or not _VERSION.fullmatch(data_version)):
            raise ValueError("data_version must be a SHA-256 digest")
        fields = [field for field in _FIELDS if field in fields]
        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            sessions = self.open_sessions(start, end, connection=connection)
            if sessions is None:
                return {"state": "calendar_incomplete", "data_version": None}
            if not sessions:
                return {"state": "no_sessions", "data_version": None}
            snapshots = self.latest_sessions(sessions, connection=connection)
            catalogue = next((snapshot["industries"] for snapshot in snapshots.values() if snapshot), [])
            if any(snapshot and snapshot["industries"] != catalogue for snapshot in snapshots.values()):
                return {"state": "catalogue_changed", "data_version": None}
            rows = execute(connection, """SELECT index_symbol,trade_date,open,high,low,close,pre_close,volume,
                    amount,data_source,provenance_json,content_sha256 FROM market_index_daily
                WHERE index_symbol IN (SELECT jsonb_array_elements_text(:symbols))
                  AND trade_date BETWEEN :start AND :end ORDER BY trade_date,index_symbol""",
                {"symbols": list(COMPARISON_INDEXES), "start": start, "end": end})
            benchmarks = {(row["trade_date"], row["index_symbol"]): row for row in rows
                          if row["trade_date"] in sessions and _verified_index_daily_document(row) is not None}

        dates = list(sessions)
        missing_dates = [day for day, snapshot in snapshots.items() if snapshot is None]
        missing = [{"trade_date": day, "index_code": code, "fields": fields}
                   for day, snapshot in snapshots.items() if snapshot for code in snapshot["missing_rows"]]
        missing.extend(
            {"trade_date": day, "index_code": row["index_code"], "fields": absent}
            for day, snapshot in snapshots.items() if snapshot for row in snapshot["rows"]
            if (absent := [field for field in fields if row[field] is None])
        )
        missing_benchmarks = [{"trade_date": day, "symbol": symbol} for day in dates
                              for symbol in COMPARISON_INDEXES if (day, symbol) not in benchmarks]
        state = "partial" if missing_dates or missing or missing_benchmarks else "ready"
        version = _hash({
            "schema_version": "sw2021-comparison.v1", "scope": scope, "fields": fields,
            "calendar": sessions, "industry": [snapshot["data_version"] for snapshot in snapshots.values()],
            "benchmarks": [row["content_sha256"] for row in benchmarks.values()],
        }) if state == "ready" else None
        if state == "ready" and data_version is not None and version != data_version:
            return {"state": "version_changed", "data_version": version}
        include_rows = state == "ready" or data_version is None
        units = next((snapshot["units"] for snapshot in snapshots.values() if snapshot), {})
        shown = [dates[0], dates[-1]] if len(dates) > MAX_COMPARISON_SESSIONS else dates
        coverage = {**_coverage(dates), "missing_dates": len(missing_dates),
                    "missing_industry_fields": sum(len(gap["fields"]) for gap in missing),
                    "missing_benchmarks": len(missing_benchmarks)}
        return {
            "state": state, "data_version": version, "coverage": coverage,
            "session_dates": shown, "base_date": dates[0],
            "industries": catalogue, "fields": fields, "units": {field: units[field] for field in fields if field in units},
            "attribution_evidence": "未提供权重或个股贡献，不能从指数与广度的差异断言涨幅由权重股驱动、收益集中或分化大小。",
            "source": {"industry": "Tushare sw_daily / SW2021", "benchmarks": "Tushare index_daily"},
            "benchmark_close_unit": "index_point",
            "comparison_metrics": _comparison_metrics(dates, snapshots, benchmarks, fields) if state == "ready" else None,
            "industry_columns": ["trade_date", "index_code", *fields],
            "industry_rows": [[day, row["index_code"], *(row[field] for field in fields)]
                              for day in shown if (snapshot := snapshots[day]) for row in snapshot["rows"]]
            if include_rows else [],
            "benchmark_columns": ["trade_date", "symbol", "close"],
            "benchmark_rows": [[day, symbol, row["close"]] for (day, symbol), row in benchmarks.items() if day in shown]
            if include_rows else [],
            "missing_industry_dates": missing_dates[:20], "missing_industry_fields": missing[:20],
            "missing_benchmarks": missing_benchmarks[:20],
        }

    def assess_conversation(self, requirement: dict, scope: dict) -> dict:
        frozen_scope, frozen = industry_conversation_scope(requirement["kind"], scope)
        if frozen != requirement or frozen_scope != {key: value for key, value in scope.items() if key != "kind"}:
            raise ValueError("industry projection does not match its frozen request")
        start, end = frozen["start_date"], frozen["end_date"]
        if requirement["kind"] == BREADTH_REPAIR_KIND:
            sessions = self.open_sessions(start, end)
            if sessions is None:
                return {"state": "calendar_incomplete"}
            if len(sessions) < 2:
                return {"state": "insufficient_sessions" if sessions else "no_sessions"}
            try:
                result = self.read_breadth(start, end, industry_code=scope.get("industry_code"))
            except UnknownIndustryCode:
                return {"state": "unsupported_scope"}
            # A breadth snapshot verifies the cohort and exclusions as one projection.
            session_count = len(sessions)
            required = 1
            missing = int(result["state"] != "ready")
        else:
            result = self.read_comparison(start, end, scope["fields"])
            coverage = result.get("coverage", {})
            session_count = coverage.get("verified_sessions", 0)
            required = session_count * (SW2021_LEVEL1_COUNT * len(scope["fields"]) + len(COMPARISON_INDEXES))
            missing = (
                coverage.get("missing_dates", 0) * SW2021_LEVEL1_COUNT * len(scope["fields"])
                + coverage.get("missing_industry_fields", 0) + coverage.get("missing_benchmarks", 0)
            )
        return {
            "state": result["state"], "required_session_count": session_count,
            "required_cell_count": required, "missing_count": missing,
            "ready_input_sha256": result.get("data_version"),
        }

    def prepare_breadth(self, start, end, calendar, provider):
        from .industry_breadth import prepare_breadth_snapshot

        catalogue = provider.fetch_sw2021_level1()
        baseline = self.latest_session(min(calendar))
        if baseline is None or [asdict(row) for row in catalogue.industries] != baseline["industries"]:
            return "sw2021_coverage_incomplete"
        snapshot = prepare_breadth_snapshot(provider, catalogue, calendar)
        with self._transaction() as connection:
            if self.open_sessions(start, end, connection=connection) != calendar:
                return "sw2021_calendar_incomplete"
            research_progress.guard_current(connection)
            execute(connection, """INSERT INTO market_sw2021_breadth_snapshots
                (data_version,start_date,end_date,snapshot_json) VALUES (:version,:start,:end,:snapshot)
                ON CONFLICT(data_version) DO NOTHING""",
                {"version": _hash(snapshot), "start": start, "end": end, "snapshot": snapshot})
        return None

    def read_breadth(self, start, end, *, industry_code=None, offset=None, limit=None, data_version=None):
        from collections import Counter
        from .industry_breadth import LEGACY_METHODOLOGY, METHODOLOGY, membership_checks, project_legacy_breadth

        if industry_code is not None and (not isinstance(industry_code, str) or not _CODE.fullmatch(industry_code)):
            raise ValueError("industry_code must be a canonical SW2021 industry code")
        if industry_code is None and (offset is not None or limit is not None):
            raise ValueError("member paging requires one SW2021 industry")
        offset = 0 if offset is None else offset
        limit = 50 if limit is None else limit
        if (type(offset) is not int or not 0 <= offset <= 10000
                or type(limit) is not int or not 1 <= limit <= 200
                or (offset and data_version is None)):
            raise ValueError("invalid SW2021 member page")
        if data_version is not None and (not isinstance(data_version, str) or not _VERSION.fullmatch(data_version)):
            raise ValueError("invalid SW2021 breadth version")
        def version_for(item, *, original=False):
            # Preserve the exact digest of pinned observations, including pre-v2 pages.
            identity = {"kind": "sw2021-breadth", "input_version": item["data_version"],
                        "industry_code": industry_code}
            if not original and item["methodology"] == LEGACY_METHODOLOGY:
                identity["projection"] = METHODOLOGY
            return _hash(identity)

        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            calendar = self.open_sessions(start, end, connection=connection)
            if not calendar:
                return {"state": "not_prepared", "data_version": None}
            available = execute(connection, """SELECT data_version, snapshot_json->>'methodology' AS methodology
                FROM market_sw2021_breadth_snapshots
                WHERE start_date=:start AND end_date=:end AND snapshot_json->'calendar'=:calendar
                ORDER BY imported_at DESC,data_version DESC""",
                {"start": start, "end": end, "calendar": calendar})
            if not available:
                return {"state": "not_prepared", "data_version": None}
            selected = available[0]
            if data_version is not None:
                selected = next((item for item in available
                                 if data_version in (version_for(item), version_for(item, original=True))), None)
                if selected is None:
                    return {"state": "version_changed", "data_version": version_for(available[0])}
            row = fetch_one(connection, """SELECT snapshot_json FROM market_sw2021_breadth_snapshots
                WHERE data_version=:version""", {"version": selected["data_version"]})
        snapshot = row["snapshot_json"]
        if (_hash(snapshot) != selected["data_version"] or snapshot["methodology"] not in (METHODOLOGY, LEGACY_METHODOLOGY)
                or snapshot["session_dates"] != sorted(calendar)):
            raise ValueError("SW2021 breadth snapshot cannot be verified")
        version = data_version or version_for(selected)
        methodology = snapshot["methodology"]
        statistics = snapshot["statistics"]
        if methodology == LEGACY_METHODOLOGY and version != version_for(selected, original=True):
            if not {"member_session_inputs", "security_lifecycle"} <= snapshot.keys():
                return {"state": "not_prepared", "data_version": None}
            statistics = project_legacy_breadth(snapshot)
            methodology = METHODOLOGY
        if industry_code is not None and industry_code not in statistics:
            raise UnknownIndustryCode("industry_code is not in the verified SW2021 catalogue")
        groups = []
        empty_history = []
        lifecycle = snapshot.get("security_lifecycle", {})
        names = snapshot.get("security_names", {})
        checks = membership_checks(snapshot["membership"], lifecycle, min(calendar), max(calendar))
        for entry in snapshot["industries"]:
            code = entry["index_code"]
            if industry_code is not None and code != industry_code:
                continue
            historical_rows = sum(row["is_new"] == "N" for row in snapshot["membership"][code])
            if not historical_rows:
                empty_history.append(code)
            reasons = statistics[code].get("exclusion_reasons", {})
            ratios = {field: decimal(statistics[code].get(field)) for field in
                      ("up_ratio", "participation_ratio", "median_return")}
            groups.append({**entry, "historical_membership_rows": historical_rows,
                           **{key.removesuffix("_ratio") + "_pct": display(value * 100) if value is not None else None
                              for key, value in ratios.items()},
                           "historical_partition": "observed" if historical_rows else "empty",
                           "membership_checks": dict(Counter(reason for flags in checks[code].values()
                                                             for reason in sorted(flags))),
                           "confirmed_missing_inputs": {k: reasons[k] for k in ("missing_close", "missing_adjustment_factor")
                                                        if reasons.get(k)},
                           **{key: value for key, value in statistics[code].items() if key != "members"}})
        response = {
            "state": "ready", "data_version": version, "methodology": methodology,
            "source_methodology": snapshot["methodology"],
            "cohort_basis": "effective_listed_members" if methodology == METHODOLOGY else "raw_members",
            "attribution_evidence": "只提供固定样本的上涨面及收益统计，无法证实权重贡献、集中程度或分布偏度。",
            "detail_basis": "raw_base_members", "changes_basis": "endpoint_set_difference",
            "session_dates": snapshot["session_dates"] if len(calendar) <= MAX_COMPARISON_SESSIONS else
                             [snapshot["session_dates"][0], snapshot["session_dates"][-1]],
            "coverage": _coverage(calendar), "base_date": snapshot["session_dates"][0],
            "end_date": snapshot["session_dates"][-1],
            "returns_unit": "ratio", "up_ratio_denominator": "participants",
            "membership_coverage": "unverified" if empty_history else "observed_partitions",
            "history_completeness": "unverified",
            "historical_partitions_without_rows": empty_history,
            "membership_checks_unit": "distinct_symbols_per_industry_in_window",
            "industries": groups,
            "source": {"membership": "Tushare index_member_all / SW2021",
                       "prices": "Tushare daily / adj_factor", "suspensions": "Tushare suspend_d",
                       "lifecycle": "Tushare stock_basic"},
        }
        if industry_code is not None:
            details = statistics[industry_code]["members"]
            page = []
            for member in details[offset:offset + limit]:
                symbol = member["symbol"]
                detail = dict(member)
                if symbol in lifecycle:
                    detail["list_date"], detail["delist_date"] = lifecycle[symbol]
                if symbol in names:
                    detail["name"] = names[symbol]
                if symbol in checks[industry_code]:
                    detail["checks"] = sorted(checks[industry_code][symbol])
                page.append(detail)
            response.update({"members": page, "total": len(details),
                             "top_members": return_ranking(details, names),
                             "offset":offset, "has_more":offset + limit < len(details)})
        return response

    @staticmethod
    def _project(snapshot: dict, data_version: str) -> dict[str, object]:
        by_code = {row["index_code"]: row for row in snapshot["rows"]}
        missing_rows = [item["index_code"] for item in snapshot["industries"] if item["index_code"] not in by_code]
        missing_fields = [
            {"index_code": code, "fields": fields}
            for code, row in by_code.items()
            if (fields := [field for field in _FIELDS if row[field] is None])
        ]
        return {
            **snapshot, "data_version": data_version,
            "state": "partial" if missing_rows or missing_fields else "ready",
            "missing_rows": missing_rows, "missing_fields": missing_fields,
        }
