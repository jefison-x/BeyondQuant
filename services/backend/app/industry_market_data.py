"""Immutable daily SW2021 level-one snapshots owned by the Data Plane."""

from __future__ import annotations

import math
import re
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .data_provider import SW2021_LEVEL1_COUNT, SwIndustryCatalogue, SwIndustryDailyResult
from .db import PgStoreMixin, execute, fetch_one
from .market_readiness import _hash, _source_provenance, _source_timestamp, _verified_calendar_document


_CODE = re.compile(r"[0-9]{6}\.SI")
_VERSION = re.compile(r"[0-9a-f]{64}")
_FIELDS = ("close", "amount_ten_thousand_cny", "pe", "pb")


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
    ]

    def open_sessions(self, start: str, end: str) -> dict[str, str] | None:
        """Return open dates and content proofs for a verified calendar interval."""
        first, last = (datetime.strptime(value, "%Y%m%d").date() for value in (start, end))
        rows = self._execute("""SELECT trade_date, is_open, exchange, previous_open_date,
                data_source, request_fingerprint, retrieved_at, content_sha256
            FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"start": start, "end": end})
        expected = [(first + timedelta(days=offset)).strftime("%Y%m%d")
                    for offset in range((last - first).days + 1)]
        if [row["trade_date"] for row in rows] != expected:
            return None
        sessions = [_verified_calendar_document(row) for row in rows]
        if any(session is None for session in sessions):
            return None
        return {row["trade_date"]: row["content_sha256"] for row in rows if row["is_open"]}

    def latest_session(self, trade_date: str) -> dict[str, object] | None:
        row = self._fetch_one("""SELECT snapshot.data_version
            FROM market_sw2021_level1_sessions snapshot
            JOIN market_trading_sessions calendar USING (trade_date)
            WHERE snapshot.trade_date=:date AND calendar.is_open
                AND snapshot.snapshot_json->'calendar'->>'content_sha256'=calendar.content_sha256
            ORDER BY snapshot.imported_at DESC, snapshot.data_version DESC LIMIT 1""", {"date": trade_date})
        return self.read_session(trade_date, row["data_version"]) if row else None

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
            snapshot = row["snapshot_json"]
            # Historical reads validate the original calendar proof sealed at import.
            # The current calendar is used when preparing or selecting a new version.
            calendar = _verified_calendar_document(snapshot["calendar"])
            if (_hash(snapshot) != data_version or snapshot["trade_date"] != trade_date
                    or calendar is None or calendar["trade_date"] != trade_date or not calendar["is_open"]):
                raise ValueError("SW2021 snapshot cannot be verified")
            _source_provenance(snapshot["source"]["catalogue"], endpoint="index_classify")
            _source_provenance(snapshot["source"]["daily"], endpoint="sw_daily")
        return self._project(snapshot, data_version)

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
