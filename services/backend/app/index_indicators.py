"""BYQ Data Plane storage, incremental sync and readiness for index daily indicators.

Phase 100-B owns the authoritative ``index_dailybasic`` dataset: canonical
index/date identity, typed valuation/capital values with their Tushare units
recorded explicitly, per-row provenance/content hashes, an idempotent import
path, and bounded incremental sync jobs keyed by an idempotency key. It never
connects to Community storage and never exposes raw Tushare envelopes or
credentials outside Backend.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from .data_provider import (
    INDEX_DAILY_BASIC_FIELDS,
    INDEX_DAILY_BASIC_UNITS,
    IndexDailyBasicRequest,
    ProviderAuthorizationError,
    ProviderCredentialsMissing,
    ProviderError,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderUnavailable,
    TushareProvider,
)
from .db import PgStoreMixin, execute, fetch_one
from .market_readiness import _source_provenance, _verified_calendar_document
from .pg_import import CONFLICT_POLICIES, KEEP_NEW, REPORT_MISMATCH, VERIFY_EQUAL


SCHEMA_VERSION = "index-daily-basic.v1"
MAX_RANGE_DAYS = 400
MAX_READINESS_INDEXES = 32
_MAX_READINESS_SESSIONS = 400
VALUE_FIELDS = tuple(
    field for field in INDEX_DAILY_BASIC_FIELDS if field not in {"ts_code", "trade_date"}
)
_INDEX_SYMBOL = re.compile(r"^[0-9A-Z]{6,12}\.(?:SH|SZ|CSI)$")
_IDEMPOTENCY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MODES = {"range", "incremental"}
_TERMINAL = {"completed", "failed"}
_VALUATION_PRESENTATION = {
    "pe": ("PE", "PE 为市盈率，按供应商口径以总市值除以最近年报归母普通股股东净利润的合计。"),
    "pe_ttm": ("PE TTM", "PE TTM 为滚动市盈率，盈利口径覆盖最近四个季度。"),
    "pb": ("PB", "PB 为市净率，按供应商口径以总市值除以归属于母公司股东的权益合计。"),
}


class IndexIndicatorError(RuntimeError):
    pass


class IndexIndicatorNotFound(IndexIndicatorError):
    pass


class IndexIndicatorConflict(IndexIndicatorError):
    pass


class IndexIndicatorPersistenceError(IndexIndicatorError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _date(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError(f"{field} must use YYYYMMDD")
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError as error:
        raise ValueError(f"{field} must be a calendar date in YYYYMMDD") from error
    return value


def _index_symbol(value: object) -> str:
    symbol = str(value).strip().upper()
    if not _INDEX_SYMBOL.fullmatch(symbol):
        raise ValueError("index_symbol has invalid format")
    return symbol


def _provider_error(error: Exception) -> tuple[str, str]:
    if isinstance(error, ProviderCredentialsMissing):
        return "credentials_missing", "Tushare credentials are not configured"
    if isinstance(error, ProviderAuthorizationError):
        return "authorization_failed", "Tushare rejected the configured credentials"
    if isinstance(error, ProviderRateLimited):
        return "rate_limited", "Tushare request was rate limited"
    if isinstance(error, ProviderProtocolError):
        return "provider_protocol_error", "Tushare returned invalid index daily basic data"
    if isinstance(error, ProviderUnavailable):
        return "provider_unavailable", "Tushare is unavailable"
    return "sync_failed", "index daily basic synchronization failed"


def _content_sha256(row: dict[str, Any]) -> str:
    return _canonical_hash({
        key: row[key]
        for key in sorted(row)
        if key not in {"content_sha256", "imported_at", "provenance", "provenance_json"}
    })


def verified_index_valuation_row(row: dict[str, object]) -> dict[str, object] | None:
    """Return a persisted daily-basic row only when its Tushare proof and hash agree."""
    try:
        symbol = _index_symbol(row.get("index_symbol"))
        trade_date = _date(row.get("trade_date"), field="trade_date")
        if row.get("data_source") != "tushare":
            return None
        provenance = _source_provenance(row.get("provenance_json"), endpoint="index_dailybasic")
        units = row.get("units_json")
        if not isinstance(units, dict) or units != INDEX_DAILY_BASIC_UNITS:
            return None
        values: dict[str, float | None] = {}
        for field in VALUE_FIELDS:
            raw = row.get(field)
            if raw is None:
                values[field] = None
                continue
            if isinstance(raw, bool):
                return None
            value = float(raw)
            if not math.isfinite(value):
                return None
            values[field] = value
        canonical: dict[str, Any] = {
            "index_symbol": symbol,
            "trade_date": trade_date,
            **values,
            "units": dict(units),
            "data_source": "tushare",
            "provenance": provenance,
        }
        digest = str(row.get("content_sha256", ""))
        if not _SHA256.fullmatch(digest) or _content_sha256(canonical) != digest:
            return None
        return {
            "index_symbol": symbol,
            "trade_date": trade_date,
            "values": values,
            "units": dict(units),
            "data_source": "tushare",
            "provenance": provenance,
            "content_sha256": digest,
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _provenance_time(value: object) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("index daily basic provenance time is invalid")
    if parsed.tzinfo is None:
        raise ValueError("index daily basic provenance time must include a timezone")
    return parsed.astimezone(timezone.utc)


class IndexIndicatorStore(PgStoreMixin):
    """Canonical durable index-indicator store with bounded incremental sync."""

    SCHEMA_DDL: list[str] = [
        """
        CREATE TABLE IF NOT EXISTS market_index_daily_basic (
            index_symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            total_mv DOUBLE PRECISION,
            float_mv DOUBLE PRECISION,
            total_share DOUBLE PRECISION,
            float_share DOUBLE PRECISION,
            free_share DOUBLE PRECISION,
            turnover_rate DOUBLE PRECISION,
            turnover_rate_f DOUBLE PRECISION,
            pe DOUBLE PRECISION,
            pe_ttm DOUBLE PRECISION,
            pb DOUBLE PRECISION,
            units_json JSONB NOT NULL,
            data_source TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (index_symbol, trade_date)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_index_daily_basic_date_idx
            ON market_index_daily_basic(trade_date)
        """,
        """
        CREATE TABLE IF NOT EXISTS index_indicator_sync_jobs (
            job_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            index_symbol TEXT NOT NULL,
            mode TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            status TEXT NOT NULL,
            progress INTEGER NOT NULL,
            rows_received BIGINT NOT NULL DEFAULT 0,
            rows_inserted BIGINT NOT NULL DEFAULT 0,
            rows_kept BIGINT NOT NULL DEFAULT 0,
            effective_start_date TEXT,
            error_code TEXT,
            error_message TEXT,
            requested_by TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            request_sha256 TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS index_indicator_sync_jobs_created_idx
            ON index_indicator_sync_jobs(created_at DESC, job_id DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS index_indicator_sync_audit (
            audit_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES index_indicator_sync_jobs(job_id),
            actor_principal TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS index_indicator_sync_audit_created_idx
            ON index_indicator_sync_audit(created_at DESC, audit_id DESC)
        """,
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as error:
            raise IndexIndicatorPersistenceError("index indicator storage is unavailable") from error

    @classmethod
    def from_env(cls) -> "IndexIndicatorStore":
        return cls()

    @staticmethod
    def _normalize_rows(index_symbol: str, rows: list[object], provenance: dict[str, object]) -> list[dict[str, Any]]:
        if not isinstance(provenance, dict):
            raise ValueError("provenance must be an object")
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in rows:
            symbol = str(getattr(item, "ts_code", "")).strip().upper()
            if symbol != index_symbol:
                raise ProviderProtocolError("provider returned index daily basic for another index")
            trade_date = _date(str(getattr(item, "trade_date", "")), field="trade_date")
            values = getattr(item, "values", None)
            if not isinstance(values, dict) or any(field not in values for field in VALUE_FIELDS):
                raise ProviderProtocolError("provider omitted index daily basic fields")
            if trade_date in seen:
                raise ProviderProtocolError("provider returned duplicate index daily basic rows")
            seen.add(trade_date)
            row: dict[str, Any] = {
                "index_symbol": symbol,
                "trade_date": trade_date,
                "units": dict(INDEX_DAILY_BASIC_UNITS),
                "data_source": "tushare",
                "provenance": provenance,
            }
            for field in VALUE_FIELDS:
                value = values[field]
                if value is not None:
                    value = float(value)
                    if not math.isfinite(value):
                        raise ProviderProtocolError("provider returned non-finite index daily basic values")
                row[field] = value
            row["content_sha256"] = _content_sha256(row)
            normalized.append(row)
        return sorted(normalized, key=lambda item: item["trade_date"])

    def import_rows(
        self,
        index_symbol: object,
        rows: list[object],
        *,
        provenance: dict[str, object],
        conflict_policy: str = KEEP_NEW,
        _connection=None,
    ) -> dict[str, Any]:
        """Idempotent import of provider-translated index-indicator rows."""
        symbol = _index_symbol(index_symbol)
        if conflict_policy not in CONFLICT_POLICIES:
            raise ValueError(f"conflict_policy must be one of {sorted(CONFLICT_POLICIES)}")
        normalized = self._normalize_rows(symbol, rows, provenance)
        inserted = kept = 0
        mismatches: list[dict[str, Any]] = []
        context = self._transaction() if _connection is None else nullcontext(_connection)
        with context as connection:
            for row in normalized:
                existing = fetch_one(
                    connection,
                    """SELECT content_sha256 FROM market_index_daily_basic
                       WHERE index_symbol=:index_symbol AND trade_date=:trade_date FOR UPDATE""",
                    {"index_symbol": symbol, "trade_date": row["trade_date"]},
                )
                if existing is not None:
                    if conflict_policy in {VERIFY_EQUAL, REPORT_MISMATCH} and existing["content_sha256"] != row["content_sha256"]:
                        mismatches.append({
                            "index_symbol": symbol,
                            "trade_date": row["trade_date"],
                            "reason": "verify_equal_mismatch" if conflict_policy == VERIFY_EQUAL else "conflict_reported",
                        })
                    kept += 1
                    continue
                execute(connection, """INSERT INTO market_index_daily_basic
                    (index_symbol, trade_date, total_mv, float_mv, total_share, float_share,
                     free_share, turnover_rate, turnover_rate_f, pe, pe_ttm, pb, units_json,
                     data_source, content_sha256, provenance_json, imported_at)
                    VALUES (:index_symbol, :trade_date, :total_mv, :float_mv, :total_share,
                            :float_share, :free_share, :turnover_rate, :turnover_rate_f,
                            :pe, :pe_ttm, :pb, :units, :data_source, :content_sha256,
                            :provenance, now())""", row)
                inserted += 1
        return {"inserted": inserted, "kept": kept, "reported": len(mismatches), "mismatches": mismatches}

    def fill_missing_fields(
        self,
        index_symbol: object,
        rows: list[object],
        *,
        provenance: dict[str, object],
        fields: object,
        _connection=None,
    ) -> dict[str, Any]:
        """Fill null cells only when the new authoritative row agrees with every stored value."""
        symbol = _index_symbol(index_symbol)
        if (not isinstance(fields, list) or not fields
                or any(not isinstance(field, str) or field not in VALUE_FIELDS for field in fields)
                or len(set(fields)) != len(fields)):
            raise ValueError("fields must contain unique supported index daily basic fields")
        try:
            normalized_provenance = _source_provenance(provenance, endpoint="index_dailybasic")
        except (TypeError, ValueError) as error:
            raise ValueError("index daily basic provenance is invalid") from error
        if normalized_provenance != provenance:
            raise ValueError("index daily basic provenance is not canonical")
        normalized = self._normalize_rows(symbol, rows, normalized_provenance)
        filled = 0
        conflicts: list[dict[str, str]] = []
        context = self._transaction() if _connection is None else nullcontext(_connection)
        with context as connection:
            for incoming in normalized:
                existing = fetch_one(connection, """SELECT index_symbol,trade_date,total_mv,float_mv,
                        total_share,float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb,
                        units_json,data_source,content_sha256,provenance_json
                    FROM market_index_daily_basic
                    WHERE index_symbol=:symbol AND trade_date=:trade_date FOR UPDATE""",
                    {"symbol": symbol, "trade_date": incoming["trade_date"]})
                if existing is None:
                    continue
                old_values = {field: existing[field] for field in VALUE_FIELDS}
                requested_gap = any(old_values[field] is None and incoming[field] is not None for field in fields)
                if not requested_gap:
                    continue
                old_document = verified_index_valuation_row(existing)
                if old_document is None:
                    conflicts.append({
                        "index_symbol": symbol, "trade_date": str(incoming["trade_date"]),
                        "reason": "existing_row_unverified",
                    })
                    continue
                if _provenance_time(normalized_provenance["retrieved_at"]) <= _provenance_time(
                    old_document["provenance"]["retrieved_at"]
                ):
                    conflicts.append({
                        "index_symbol": symbol, "trade_date": str(incoming["trade_date"]),
                        "reason": "source_response_not_newer",
                    })
                    continue
                if any(
                    old_values[field] is not None and old_values[field] != incoming[field]
                    for field in VALUE_FIELDS
                ):
                    conflicts.append({
                        "index_symbol": symbol, "trade_date": str(incoming["trade_date"]),
                        "reason": "authoritative_source_conflict",
                    })
                    continue
                # Updating every null from this same response keeps the row and its
                # row-level provenance/hash a faithful representation of one provider row.
                assignments = ", ".join(f"{field}=:{field}" for field in VALUE_FIELDS)
                execute(connection, f"""UPDATE market_index_daily_basic SET {assignments},
                        provenance_json=:provenance,content_sha256=:content_sha256,imported_at=now()
                    WHERE index_symbol=:index_symbol AND trade_date=:trade_date""", incoming)
                filled += 1
        return {"filled": filled, "reported": len(conflicts), "mismatches": conflicts}

    def latest_trade_date(self, index_symbol: object) -> str | None:
        symbol = _index_symbol(index_symbol)
        row = self._fetch_one(
            "SELECT MAX(trade_date) AS trade_date FROM market_index_daily_basic WHERE index_symbol=:index_symbol",
            {"index_symbol": symbol},
        )
        return None if row is None or row.get("trade_date") is None else str(row["trade_date"])

    def persisted_fingerprint(self, index_symbol: object | None = None) -> dict[str, Any]:
        """Deterministic identity/content digest of persisted rows.

        Lets callers prove that a terminal sync rerun neither refetched nor
        reinserted anything: the digest is unchanged across the rerun.
        """
        params: dict[str, Any] = {}
        clause = ""
        if index_symbol is not None:
            clause = " WHERE index_symbol=:index_symbol"
            params["index_symbol"] = _index_symbol(index_symbol)
        rows = self._execute(
            f"""SELECT index_symbol, trade_date, content_sha256
                FROM market_index_daily_basic{clause}
                ORDER BY index_symbol, trade_date""",
            params,
        )
        canonical = [[str(row["index_symbol"]), str(row["trade_date"]), str(row["content_sha256"])] for row in rows]
        return {"row_count": len(canonical), "content_sha256": _canonical_hash(canonical)}

    def coverage(self) -> dict[str, Any]:
        """Coverage and quality derived from persisted rows, never from a pull."""
        totals = self._fetch_one(
            """SELECT COUNT(*)::bigint AS row_count,
                      COUNT(DISTINCT index_symbol)::bigint AS index_count,
                      MIN(trade_date) AS date_min, MAX(trade_date) AS date_max
               FROM market_index_daily_basic"""
        ) or {}
        groups = self._execute(
            """SELECT index_symbol, COUNT(*)::bigint AS row_count,
                      MIN(trade_date) AS date_min, MAX(trade_date) AS date_max,
                      COUNT(*) FILTER (WHERE total_mv < 0 OR float_mv < 0
                        OR total_share < 0 OR float_share < 0 OR free_share < 0
                        OR turnover_rate < 0 OR turnover_rate_f < 0)::bigint AS negative_issues
               FROM market_index_daily_basic GROUP BY index_symbol ORDER BY index_symbol LIMIT 64"""
        )
        row_count = int(totals.get("row_count") or 0)
        issues = sum(int(group["negative_issues"]) for group in groups)
        return {
            "schema_version": SCHEMA_VERSION,
            "provider": "tushare",
            "endpoint": "index_dailybasic",
            "scope": "persisted_observations",
            "completeness_claimed": False,
            "quality": "empty" if not row_count else "issues" if issues else "observed",
            "row_count": row_count,
            "index_count": int(totals.get("index_count") or 0),
            "date_min": totals.get("date_min"),
            "date_max": totals.get("date_max"),
            "issue_count": issues,
            "units": dict(INDEX_DAILY_BASIC_UNITS),
            "groups": groups,
        }

    def readiness(
        self,
        *,
        index_symbols: object,
        start_date: object,
        end_date: object,
        fields: object,
    ) -> dict[str, Any]:
        """Exact-session readiness from the authoritative store, fail-closed on gaps."""
        if not isinstance(index_symbols, list) or not index_symbols:
            raise ValueError("index_symbols must be a non-empty list")
        symbols = sorted({_index_symbol(symbol) for symbol in index_symbols})
        if len(symbols) != len(index_symbols):
            raise ValueError("index_symbols must be unique canonical index codes")
        if len(symbols) > MAX_READINESS_INDEXES:
            raise ValueError(f"index_symbols exceeds {MAX_READINESS_INDEXES} entries")
        start = _date(start_date, field="start_date")
        end = _date(end_date, field="end_date")
        if start > end:
            raise ValueError("start_date must not be after end_date")
        first_day = datetime.strptime(start, "%Y%m%d").date()
        expected_days = (datetime.strptime(end, "%Y%m%d").date() - first_day).days + 1
        if expected_days > _MAX_READINESS_SESSIONS:
            raise ValueError(f"readiness range must not exceed {_MAX_READINESS_SESSIONS} days")
        if not isinstance(fields, list) or not fields:
            raise ValueError("fields must be a non-empty list")
        normalized_fields = list(dict.fromkeys(fields))
        if any(field not in VALUE_FIELDS for field in normalized_fields):
            raise ValueError("fields contains an unsupported index daily basic field")
        selected = ", ".join(normalized_fields)
        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            calendar = execute(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                    data_source,request_fingerprint,retrieved_at,content_sha256
                FROM market_trading_sessions
                WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
                {"start": start, "end": end})
            rows = execute(connection,
                f"""SELECT index_symbol, trade_date, {selected}, data_source, content_sha256, provenance_json
                    FROM market_index_daily_basic
                    WHERE index_symbol IN (SELECT jsonb_array_elements_text(:symbols))
                      AND trade_date BETWEEN :start AND :end
                    ORDER BY trade_date, index_symbol LIMIT :query_limit""",
                {
                    "symbols": symbols, "start": start, "end": end,
                    "query_limit": MAX_READINESS_INDEXES * _MAX_READINESS_SESSIONS + 1,
                })
        verified_days = {
            str(document["trade_date"]): document["is_open"]
            for item in calendar if (document := _verified_calendar_document(item)) is not None
        }
        missing_calendar_dates = [
            day for offset in range(expected_days)
            if (day := (first_day + timedelta(days=offset)).strftime("%Y%m%d")) not in verified_days
        ]
        sessions = [day for day, is_open in verified_days.items() if is_open]
        if len(rows) > MAX_READINESS_INDEXES * _MAX_READINESS_SESSIONS:
            raise ValueError("index daily basic readiness window exceeds bounded rows")
        by_key = {(str(row["index_symbol"]), str(row["trade_date"])): row for row in rows}
        missing: list[dict[str, str]] = []
        missing_fields: list[dict[str, object]] = []
        for symbol in symbols:
            for session in sessions:
                if (symbol, session) not in by_key:
                    missing.append({"index_symbol": symbol, "trade_date": session, "reason": "index_daily_basic_unavailable"})
        evidence: list[dict[str, Any]] = []
        for row in rows:
            null_fields = [field for field in normalized_fields if row[field] is None]
            if null_fields:
                missing_fields.append({"index_symbol": row["index_symbol"], "trade_date": row["trade_date"], "fields": null_fields})
            evidence.append({
                "index_symbol": str(row["index_symbol"]),
                "trade_date": str(row["trade_date"]),
                "values": {field: row[field] for field in normalized_fields},
                "data_source": str(row["data_source"]),
                "content_sha256": str(row["content_sha256"]),
                "provenance": row.get("provenance_json") or {},
            })
        calendar_verified = not missing_calendar_dates
        return {
            "schema_version": "index-daily-basic-readiness.v1",
            "index_symbols": symbols,
            "start_date": start,
            "end_date": end,
            "fields": normalized_fields,
            "units": {field: INDEX_DAILY_BASIC_UNITS[field] for field in normalized_fields},
            "rows": evidence,
            "coverage": {
                "usable": calendar_verified and bool(sessions) and not missing and not missing_fields,
                "calendar_verified": calendar_verified,
                "missing_calendar_dates": missing_calendar_dates,
                "requested_sessions": sessions,
                "returned_rows": len(evidence),
                "missing": missing[:200],
                "missing_fields": missing_fields[:200],
            },
        }

    def _history_assess_in_connection(
        self, requirement: dict[str, object], connection,
    ) -> tuple[dict[str, Any], list[dict[str, object]]]:
        from .index_valuation import validate_index_valuation_requirement

        frozen = validate_index_valuation_requirement(requirement)
        first = datetime.strptime(str(frozen["start_date"]), "%Y%m%d").date()
        last = datetime.strptime(str(frozen["end_date"]), "%Y%m%d").date()
        expected_days = (last - first).days + 1
        if expected_days > 1828:
            raise ValueError("index valuation range exceeds its bounded calendar window")
        calendar_rows = execute(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                data_source,request_fingerprint,retrieved_at,content_sha256
            FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"start": frozen["start_date"], "end": frozen["end_date"]})
        calendar_documents: dict[str, dict[str, object]] = {}
        calendar_hashes: dict[str, str] = {}
        for row in calendar_rows:
            document = _verified_calendar_document(row)
            if document is None:
                continue
            trade_date = str(document["trade_date"])
            calendar_documents[trade_date] = document
            calendar_hashes[trade_date] = str(row["content_sha256"])
        expected_dates = {
            (first + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(expected_days)
        }
        missing_calendar_dates = sorted(expected_dates - set(calendar_documents))
        calendar_complete = (
            len(calendar_rows) == expected_days
            and set(calendar_documents) == expected_dates
            and not missing_calendar_dates
        )
        session_dates = sorted(
            day for day, document in calendar_documents.items() if document.get("is_open") is True
        )
        source_rows = execute(connection, """SELECT index_symbol,trade_date,total_mv,float_mv,total_share,
                float_share,free_share,turnover_rate,turnover_rate_f,pe,pe_ttm,pb,units_json,
                data_source,content_sha256,provenance_json
            FROM market_index_daily_basic WHERE index_symbol=:symbol
              AND trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"symbol": frozen["symbols"][0], "start": frozen["start_date"], "end": frozen["end_date"]})
        valid_rows: dict[str, dict[str, object]] = {}
        invalid_row_count = 0
        session_set = set(session_dates)
        for source_row in source_rows:
            document = verified_index_valuation_row(source_row)
            if document is None:
                invalid_row_count += 1
                continue
            trade_date = str(document["trade_date"])
            if document["index_symbol"] != frozen["symbols"][0] or trade_date not in session_set:
                invalid_row_count += 1
                continue
            valid_rows[trade_date] = document

        fields = list(frozen["fields"])
        missing: list[dict[str, object]] = [
            {"dataset": "trade_calendar", "trade_date": day, "reason": "unverified_or_missing"}
            for day in missing_calendar_dates
        ]
        missing_trade_dates: list[str] = []
        ready_cells: list[dict[str, object]] = []
        missing_value_cells = 0
        ready_cell_count = 0
        for trade_date in session_dates:
            row = valid_rows.get(trade_date)
            if row is None:
                missing_trade_dates.append(trade_date)
                missing_value_cells += len(fields)
                missing.append({
                    "dataset": "index_daily_basic", "symbol": frozen["symbols"][0],
                    "trade_date": trade_date, "fields": list(fields),
                    "reason": "index_daily_basic_unavailable",
                })
                continue
            values = row["values"]
            assert isinstance(values, dict)
            null_fields = [field for field in fields if values.get(field) is None]
            if null_fields:
                missing_trade_dates.append(trade_date)
                missing_value_cells += len(null_fields)
                missing.append({
                    "dataset": "index_daily_basic", "symbol": frozen["symbols"][0],
                    "trade_date": trade_date, "fields": null_fields,
                    "reason": "index_daily_basic_fields_missing",
                })
            ready_values = {field: values[field] for field in fields if values.get(field) is not None}
            ready_cell_count += len(ready_values)
            if ready_values:
                ready_cells.append({
                    "symbol": frozen["symbols"][0], "trade_date": trade_date,
                    "values": ready_values,
                    "content_sha256": str(row["content_sha256"]),
                })

        required_session_count = len(session_dates)
        required_cell_count = required_session_count * len(fields)
        local_date = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
        future_only = bool(missing_trade_dates) and all(day > local_date for day in missing_trade_dates)
        if calendar_complete and required_session_count == 0:
            state = "no_sessions"
        elif calendar_complete and future_only:
            state = "not_published"
        elif calendar_complete and required_session_count > 0 and missing_value_cells == 0:
            state = "ready"
        elif ready_cell_count:
            state = "partial"
        else:
            state = "missing"
        ready_identity = None
        if state == "ready" and required_session_count > 0:
            ready_identity = _canonical_hash({
                "schema_version": "index-valuation-ready-input.v1",
                "requirement_sha256": frozen["requirement_sha256"],
                "calendar": [
                    {"trade_date": day, "content_sha256": calendar_hashes[day]}
                    for day in sorted(calendar_hashes)
                ],
                "index_daily_basic": [
                    {
                        "symbol": frozen["symbols"][0], "trade_date": day,
                        "values": {field: valid_rows[day]["values"][field] for field in fields},
                        "content_sha256": str(valid_rows[day]["content_sha256"]),
                    }
                    for day in session_dates
                ],
            })
        missing_by_dataset: dict[str, int] = {}
        if missing_calendar_dates:
            missing_by_dataset["trade_calendar"] = len(missing_calendar_dates)
        if missing_value_cells:
            missing_by_dataset["index_daily_basic"] = missing_value_cells
        assessment: dict[str, Any] = {
            "schema_version": "index-valuation-readiness.v1",
            "kind": "index_valuation",
            "state": state,
            "symbols": list(frozen["symbols"]),
            "start_date": frozen["start_date"],
            "end_date": frozen["end_date"],
            "fields": fields,
            "units": {field: INDEX_DAILY_BASIC_UNITS[field] for field in fields},
            "required_session_count": required_session_count,
            "required_cell_count": required_cell_count,
            "missing_count": len(missing_calendar_dates) + missing_value_cells,
            "missing": missing,
            "missing_by_dataset": missing_by_dataset,
            "missing_trade_dates": sorted(missing_trade_dates),
            "missing_calendar_dates": missing_calendar_dates,
            "repair_plan": {
                "calendar_missing_dates": missing_calendar_dates,
                "index_daily_basic_dates": sorted(missing_trade_dates),
                "session_dates": session_dates,
            },
            "calendar_complete": calendar_complete,
            "ready_input_sha256": ready_identity,
            "requirement_sha256": frozen["requirement_sha256"],
            "invalid_calendar_count": len(calendar_rows) - len(calendar_documents),
            "invalid_index_daily_basic_count": invalid_row_count,
        }
        rows = [valid_rows[day] for day in session_dates if day in valid_rows]
        return assessment, rows

    def history_assess(
        self, requirement: dict[str, object], *, connection=None,
    ) -> dict[str, Any]:
        """Assess the complete bounded valuation span against verified calendar and rows."""
        from .index_valuation import validate_index_valuation_requirement

        frozen = validate_index_valuation_requirement(requirement)
        if connection is not None:
            assessment, _ = self._history_assess_in_connection(frozen, connection)
            return assessment
        with self._transaction() as active_connection:
            execute(active_connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            assessment, _ = self._history_assess_in_connection(frozen, active_connection)
        return assessment

    def history_query(
        self, requirement: dict[str, object], *, offset: int = 0, limit: int = 200,
        data_version: str | None = None, connection=None,
    ) -> dict[str, Any]:
        """Read a version-pinned page of verified valuation data and its percentile summary."""
        from .index_history import INDEX_PAGE_MAX, INDEX_PAGE_MAX_OFFSET
        from .index_valuation import validate_index_valuation_requirement

        frozen = validate_index_valuation_requirement(requirement)
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= INDEX_PAGE_MAX_OFFSET:
            raise ValueError(f"offset must be between 0 and {INDEX_PAGE_MAX_OFFSET}")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= INDEX_PAGE_MAX:
            raise ValueError(f"limit must be between 1 and {INDEX_PAGE_MAX}")
        if offset > 0 and data_version is None:
            raise ValueError("data_version is required when offset is greater than zero")
        if data_version is not None and (
            not isinstance(data_version, str) or not _SHA256.fullmatch(data_version)
        ):
            raise ValueError("data_version must be a SHA-256 digest")

        context = nullcontext(connection) if connection is not None else self._transaction()
        with context as active_connection:
            if connection is None:
                execute(active_connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            assessment, stored_rows = self._history_assess_in_connection(frozen, active_connection)
            ready_version = assessment.get("ready_input_sha256")
            response: dict[str, Any] = {
                **assessment,
                "missing": assessment["missing"][:20],
                "missing_trade_dates": assessment["missing_trade_dates"][:20],
                "missing_calendar_dates": assessment["missing_calendar_dates"][:20],
                "repair_plan": {
                    "calendar_missing_count": len(assessment["repair_plan"]["calendar_missing_dates"]),
                    "index_daily_basic_missing_count": len(assessment["repair_plan"]["index_daily_basic_dates"]),
                },
                "missing_truncated": (
                    len(assessment["missing"]) > 20
                    or len(assessment["missing_trade_dates"]) > 20
                    or len(assessment["missing_calendar_dates"]) > 20
                ),
                "requirement_sha256": frozen["requirement_sha256"],
                "data_version": None,
                "source": "Tushare index_dailybasic",
                "offset": offset,
                "limit": limit,
                "total": 0,
                "has_more": False,
                "rows": [],
                "verified_summary_markdown": None,
            }
            if assessment["state"] != "ready" or not isinstance(ready_version, str):
                return response
            if data_version is not None and data_version != ready_version:
                response.update({
                    "state": "version_changed",
                    "requested_data_version": data_version,
                    "current_data_version": ready_version,
                })
                return response

            sorted_rows = sorted(stored_rows, key=lambda item: str(item["trade_date"]))
            latest = sorted_rows[-1]
            latest_values = latest["values"]
            assert isinstance(latest_values, dict)
            fields = frozen["fields"]
            session_count = len(sorted_rows)
            start = date.fromisoformat(frozen["start_date"])
            end = date.fromisoformat(frozen["end_date"])
            observed_on = date.fromisoformat(latest["trade_date"])
            table = [
                f"中证 500（{latest['index_symbol']}）的核验区间为 {start} 至 {end}。"
                f"所查字段覆盖区间内全部 {session_count:,} 个交易日。",
                "",
                "| 指标 | 最新值 | 数据日期 | 不高于最新值的样本/有效样本 | 区间分位 |",
                "| --- | ---: | --- | ---: | ---: |",
            ]
            for field in fields:
                samples = [
                    float(item["values"][field]) for item in sorted_rows
                    if item["values"][field] is not None
                ]
                current_value = float(latest_values[field])
                at_or_below = sum(value <= current_value for value in samples)
                percentile = 100.0 * at_or_below / len(samples)
                table.append(
                    f"| {_VALUATION_PRESENTATION[field][0]} | {current_value:.4f} | {observed_on} | "
                    f"{at_or_below:,}/{len(samples):,} | {percentile:.2f}% |"
                )
            table.extend([
                "",
                "各指标使用整个核验区间的有效样本计算分位。与最新值相等的样本也计入分子。"
                "最新值达到区间最高值时，分位为 100%。",
                "",
                "".join(_VALUATION_PRESENTATION[field][1] for field in fields),
                "",
                "数据来自 BYQ 数据中心保存的 Tushare 指数每日指标，单位为倍。"
                "本次核验覆盖交易日和字段取值。"
                "[Tushare 字段说明](https://tushare.pro/document/2?doc_id=128)",
            ])
            page = sorted_rows[offset:offset + limit]
            response.update({
                "state": "ready",
                "data_version": ready_version,
                "total": len(sorted_rows),
                "has_more": offset + len(page) < len(sorted_rows),
                "rows": [{
                    "symbol": str(row["index_symbol"]),
                    "trade_date": str(row["trade_date"]),
                    "values": {field: row["values"][field] for field in frozen["fields"]},
                    "units": {field: INDEX_DAILY_BASIC_UNITS[field] for field in frozen["fields"]},
                    "data_source": str(row["data_source"]),
                    "provenance": dict(row["provenance"]),
                    "content_sha256": str(row["content_sha256"]),
                } for row in page],
                "verified_summary_markdown": "\n".join(table),
            })
            return response

    def create_sync_job(self, payload: object, *, actor: object) -> tuple[dict[str, Any], bool]:
        if not isinstance(payload, dict):
            raise ValueError("index indicator sync request must be an object")
        allowed = {"index_symbol", "mode", "start_date", "end_date", "idempotency_key"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"index indicator sync request has unknown fields: {', '.join(unknown)}")
        actor_text = str(actor).strip()
        if not actor_text or len(actor_text) > 128:
            raise ValueError("actor principal is invalid")
        index_symbol = _index_symbol(payload.get("index_symbol"))
        mode = payload.get("mode", "incremental")
        if mode not in _MODES:
            raise ValueError("index indicator sync mode must be range or incremental")
        start = _date(payload.get("start_date"), field="start_date")
        end = _date(payload.get("end_date"), field="end_date")
        if start > end:
            raise ValueError("start_date must not be after end_date")
        if (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > MAX_RANGE_DAYS:
            raise ValueError(f"index indicator sync range must not exceed {MAX_RANGE_DAYS} days")
        idempotency_key = payload.get("idempotency_key")
        if not isinstance(idempotency_key, str) or not _IDEMPOTENCY.fullmatch(idempotency_key):
            raise ValueError("idempotency_key is invalid")
        request = {
            "provider": "tushare", "index_symbol": index_symbol, "mode": mode,
            "start_date": start, "end_date": end,
        }
        request_sha256 = _canonical_hash(request)
        job_id = f"indexsync_{uuid.uuid4().hex}"
        now = _now()
        try:
            with self._transaction() as connection:
                existing = fetch_one(
                    connection,
                    "SELECT * FROM index_indicator_sync_jobs WHERE idempotency_key=:key",
                    {"key": idempotency_key},
                )
                if existing is not None:
                    if existing["request_sha256"] != request_sha256:
                        raise IndexIndicatorConflict("index indicator idempotency key was reused")
                    return self._public_job(existing), False
                execute(connection, """INSERT INTO index_indicator_sync_jobs
                    (job_id, provider, index_symbol, mode, start_date, end_date, status,
                     progress, requested_by, idempotency_key, request_sha256, created_at, updated_at)
                    VALUES (:job_id, 'tushare', :index_symbol, :mode, :start_date, :end_date,
                            'queued', 0, :actor, :idempotency_key, :request_sha256, :now, :now)""", {
                    "job_id": job_id,
                    "index_symbol": index_symbol,
                    "mode": mode,
                    "start_date": start,
                    "end_date": end,
                    "actor": actor_text,
                    "idempotency_key": idempotency_key,
                    "request_sha256": request_sha256,
                    "now": now,
                })
                self._audit(connection, job_id, actor_text, "created", "queued", {
                    "mode": mode, "index_symbol": index_symbol,
                })
        except IntegrityError as error:
            raise IndexIndicatorConflict("index indicator sync conflicts with existing state") from error
        return self.get_sync_job(job_id), True

    def run_sync_job(
        self,
        job_id: object,
        *,
        provider_factory: Callable[[], TushareProvider],
    ) -> dict[str, Any]:
        job_id = str(job_id)
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM index_indicator_sync_jobs WHERE job_id=:job_id FOR UPDATE",
                {"job_id": job_id},
            )
            if row is None:
                raise IndexIndicatorNotFound("index indicator sync job not found")
            if row["status"] in _TERMINAL:
                return self._public_job(row)
            if row["status"] != "queued":
                raise IndexIndicatorConflict("index indicator sync job is already running")
            execute(connection, """UPDATE index_indicator_sync_jobs
                SET status='running', progress=10, started_at=:now, updated_at=:now
                WHERE job_id=:job_id""", {"job_id": job_id, "now": _now()})

        index_symbol = str(row["index_symbol"])
        effective_start = str(row["start_date"])
        if row["mode"] == "incremental":
            latest = self.latest_trade_date(index_symbol)
            if latest is not None:
                next_date = (datetime.strptime(latest, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
                effective_start = max(effective_start, next_date)
        if effective_start > str(row["end_date"]):
            return self._finish_job(
                job_id, status="completed", symbol=index_symbol, effective_start=effective_start,
                received=0, inserted=0, kept=0,
            )
        try:
            provider = provider_factory()
        except (ProviderError, ValueError) as error:
            code, message = _provider_error(error)
            return self._finish_job(
                job_id, status="failed", symbol=index_symbol, effective_start=effective_start,
                received=0, inserted=0, kept=0, error_code=code, error_message=message,
            )
        try:
            result = provider.fetch_index_daily_basic(IndexDailyBasicRequest(
                ts_code=index_symbol, start_date=effective_start, end_date=str(row["end_date"]),
            ))
            report = self.import_rows(index_symbol, list(result.rows), provenance=result.provenance.as_dict())
        except (ProviderError, ValueError, SQLAlchemyError) as error:
            code, message = _provider_error(error)
            return self._finish_job(
                job_id, status="failed", symbol=index_symbol, effective_start=effective_start,
                received=0, inserted=0, kept=0, error_code=code, error_message=message,
            )
        return self._finish_job(
            job_id, status="completed", symbol=index_symbol, effective_start=effective_start,
            received=len(result.rows), inserted=int(report["inserted"]), kept=int(report["kept"]),
        )

    def list_sync_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        return [self._public_job(row) for row in self._execute(
            """SELECT * FROM index_indicator_sync_jobs
               ORDER BY created_at DESC, job_id DESC LIMIT :limit""",
            {"limit": limit},
        )]

    def get_sync_job(self, job_id: object) -> dict[str, Any]:
        row = self._fetch_one(
            "SELECT * FROM index_indicator_sync_jobs WHERE job_id=:job_id",
            {"job_id": str(job_id)},
        )
        if row is None:
            raise IndexIndicatorNotFound("index indicator sync job not found")
        return self._public_job(row)

    def _finish_job(
        self, job_id: str, *, status: str, symbol: str, effective_start: str,
        received: int, inserted: int, kept: int,
        error_code: str | None = None, error_message: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._transaction() as connection:
            row = fetch_one(connection, "SELECT * FROM index_indicator_sync_jobs WHERE job_id=:job_id", {"job_id": job_id})
            if row is None:
                raise IndexIndicatorNotFound("index indicator sync job not found")
            execute(connection, """UPDATE index_indicator_sync_jobs SET
                status=:status, progress=100, rows_received=:received, rows_inserted=:inserted,
                rows_kept=:kept, effective_start_date=:effective_start, error_code=:error_code,
                error_message=:error_message, completed_at=:now, updated_at=:now
                WHERE job_id=:job_id""", {
                "job_id": job_id, "status": status, "received": received, "inserted": inserted,
                "kept": kept, "effective_start": effective_start, "error_code": error_code,
                "error_message": error_message, "now": now,
            })
            self._audit(connection, job_id, str(row["requested_by"]), "finished", status, {
                "index_symbol": symbol, "effective_start_date": effective_start,
                "rows_received": received, "rows_inserted": inserted, "rows_kept": kept,
            })
        return self.get_sync_job(job_id)

    @staticmethod
    def _audit(connection, job_id: str, actor: str, action: str, outcome: str, detail: dict[str, object]) -> None:
        execute(connection, """INSERT INTO index_indicator_sync_audit
            (audit_id, job_id, actor_principal, action, outcome, detail_json, created_at)
            VALUES (:audit_id, :job_id, :actor, :action, :outcome, :detail, :now)""", {
            "audit_id": f"indexaudit_{uuid.uuid4().hex}",
            "job_id": job_id, "actor": actor, "action": action, "outcome": outcome,
            "detail": detail, "now": _now(),
        })

    @staticmethod
    def _public_job(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "provider": row["provider"],
            "index_symbol": row["index_symbol"],
            "mode": row["mode"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "status": row["status"],
            "progress": row["progress"],
            "rows_received": row["rows_received"],
            "rows_inserted": row["rows_inserted"],
            "rows_kept": row["rows_kept"],
            "effective_start_date": row["effective_start_date"],
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "requested_by": row["requested_by"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "updated_at": row["updated_at"],
        }
