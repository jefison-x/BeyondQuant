"""Immutable daily SW2021 level-one snapshots owned by the Data Plane."""

from __future__ import annotations

import math
import re
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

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


class UnknownIndustryCode(ValueError):
    pass


class IndustryMarketDataStore(PgStoreMixin):
    SCHEMA_DDL = [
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
        expected = [(first + timedelta(days=offset)).strftime("%Y%m%d")
                    for offset in range((last - first).days + 1)]
        if [row["trade_date"] for row in rows] != expected:
            return None
        sessions = [_verified_calendar_document(row) for row in rows]
        if any(session is None for session in sessions):
            return None
        return {row["trade_date"]: row["content_sha256"] for row in rows if row["is_open"]}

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
            if len(sessions) > MAX_COMPARISON_SESSIONS:
                raise ValueError("SW2021 comparison allows at most 20 verified sessions")
            snapshots = {day: self._latest_session(connection, day) for day in sessions}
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
        return {
            "state": state, "data_version": version, "session_dates": dates, "base_date": dates[0],
            "industries": catalogue, "fields": fields, "units": {field: units[field] for field in fields if field in units},
            "source": {"industry": "Tushare sw_daily / SW2021", "benchmarks": "Tushare index_daily"},
            "benchmark_close_unit": "index_point",
            "industry_columns": ["trade_date", "index_code", *fields],
            "industry_rows": [[day, row["index_code"], *(row[field] for field in fields)]
                              for day, snapshot in snapshots.items() if snapshot for row in snapshot["rows"]]
            if include_rows else [],
            "benchmark_columns": ["trade_date", "symbol", "close"],
            "benchmark_rows": [[day, symbol, row["close"]] for (day, symbol), row in benchmarks.items()]
            if include_rows else [],
            "missing_industry_dates": missing_dates, "missing_industry_fields": missing,
            "missing_benchmarks": missing_benchmarks,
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
            if len(sessions) > MAX_COMPARISON_SESSIONS:
                raise ValueError("SW2021 breadth allows at most 20 verified sessions")
            try:
                result = self.read_breadth(start, end, industry_code=scope.get("industry_code"))
            except UnknownIndustryCode:
                return {"state": "unsupported_scope"}
            # A breadth snapshot verifies the cohort and exclusions as one projection.
            required = 1
            missing = int(result["state"] != "ready")
        else:
            result = self.read_comparison(start, end, scope["fields"])
            sessions = result.get("session_dates", [])
            required = len(sessions) * (SW2021_LEVEL1_COUNT * len(scope["fields"]) + len(COMPARISON_INDEXES))
            missing = (
                len(result.get("missing_industry_dates", [])) * SW2021_LEVEL1_COUNT * len(scope["fields"])
                + sum(len(gap["fields"]) for gap in result.get("missing_industry_fields", []))
                + len(result.get("missing_benchmarks", []))
            )
        return {
            "state": result["state"], "required_session_count": len(sessions),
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
            execute(connection, """INSERT INTO market_sw2021_breadth_snapshots
                (data_version,start_date,end_date,snapshot_json) VALUES (:version,:start,:end,:snapshot)
                ON CONFLICT(data_version) DO NOTHING""",
                {"version": _hash(snapshot), "start": start, "end": end, "snapshot": snapshot})
        return None

    def read_breadth(self, start, end, *, industry_code=None, offset=None, limit=None, data_version=None):
        from .industry_breadth import METHODOLOGY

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
        def version_for(snapshot_version):
            return _hash({"kind": "sw2021-breadth", "input_version": snapshot_version,
                          "industry_code": industry_code})

        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            calendar = self.open_sessions(start, end, connection=connection)
            if not calendar:
                return {"state": "not_prepared", "data_version": None}
            available = execute(connection, """SELECT data_version FROM market_sw2021_breadth_snapshots
                WHERE start_date=:start AND end_date=:end AND snapshot_json->'calendar'=:calendar
                ORDER BY imported_at DESC,data_version DESC""",
                {"start": start, "end": end, "calendar": calendar})
            if not available:
                return {"state": "not_prepared", "data_version": None}
            latest = available[0]["data_version"]
            selected = latest
            if data_version is not None:
                selected = next((item["data_version"] for item in available
                                 if version_for(item["data_version"]) == data_version), None)
                if selected is None:
                    return {"state": "version_changed", "data_version": version_for(latest)}
            row = fetch_one(connection, """SELECT snapshot_json FROM market_sw2021_breadth_snapshots
                WHERE data_version=:version""", {"version": selected})
        snapshot = row["snapshot_json"]
        if (_hash(snapshot) != selected or snapshot["methodology"] != METHODOLOGY
                or snapshot["session_dates"] != sorted(calendar)):
            raise ValueError("SW2021 breadth snapshot cannot be verified")
        statistics = snapshot["statistics"]
        if industry_code is not None and industry_code not in statistics:
            raise UnknownIndustryCode("industry_code is not in the verified SW2021 catalogue")
        version = version_for(selected)
        groups = []
        historical_gaps = []
        for entry in snapshot["industries"]:
            code = entry["index_code"]
            if industry_code is not None and code != industry_code:
                continue
            historical_rows = sum(row["is_new"] == "N" for row in snapshot["membership"][code])
            if not historical_rows:
                historical_gaps.append(code)
            groups.append({**entry, "historical_membership_rows": historical_rows,
                           **{key: value for key, value in statistics[code].items() if key != "members"}})
        response = {
            "state": "ready", "data_version": version, "methodology": METHODOLOGY,
            "session_dates": snapshot["session_dates"], "base_date": snapshot["session_dates"][0],
            "end_date": snapshot["session_dates"][-1], "industries": groups,
            "returns_unit": "ratio", "up_ratio_denominator": "participants",
            "membership_coverage": "partial" if historical_gaps else "observed_partitions",
            "historical_partitions_without_rows": historical_gaps,
            "source": {"membership": "Tushare index_member_all / SW2021",
                       "prices": "Tushare daily / adj_factor", "suspensions": "Tushare suspend_d",
                       "lifecycle": "Tushare stock_basic"},
        }
        if industry_code is not None:
            details = statistics[industry_code]["members"]
            response.update({"members":details[offset:offset + limit], "total":len(details),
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
