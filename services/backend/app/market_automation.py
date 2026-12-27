"""Durable daily market synchronization scheduler and worker contracts.

The Backend owns configuration and public projections.  A separate trusted
Data Plane worker refreshes the trading calendar, creates one idempotent job
per open session, and imports one full-market Tushare ``daily`` snapshot.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from calendar import monthrange
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from .data_provider import (
    DailyRequest,
    IndexDailyBasicRequest,
    ProviderError,
    ProviderProtocolError,
    TradingCalendarRequest,
    TushareProvider,
)
from .data_sync import DataSyncStore, _safe_provider_error
from .db import PgStoreMixin, execute, fetch_one
from .market_data import MarketDataStore
from .index_catalog import INDEX_WEIGHT_LOOKBACK_DAYS, SUPPORTED_INDEXES
from .market_readiness import MarketReadinessStore, _verified_calendar_document
from .pg_import import KEEP_NEW


TIMEZONE = "Asia/Shanghai"
DEFAULT_SCHEDULE_TIME = "18:30"
DEFAULT_CATCHUP_DAYS = 7
MAX_CATCHUP_DAYS = 30
MAX_ATTEMPTS = 4
LEASE_SECONDS = 900
REPAIR_LEASE_SECONDS = 30
CORE_BENCHMARK = "000300.SH"
_TIME = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_IDEMPOTENCY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


RESEARCH_SYNC_CAPABILITIES = {
    "market_series": "个股、基金、指数与宏观序列",
    "conversation_research": "个股日线、估值与财务",
    "index_daily": "宽基指数日线", "index_valuation": "中证 500 估值",
    "sw2021_comparison": "申万一级与宽基对照", "sw2021_breadth": "申万历史成分与广度",
    "fund_nav_research": "场外基金净值", "etf_price_share_research": "ETF 场内价格与份额",
    "fund_holdings_research": "基金持仓披露", "fund_dividend_research": "基金现金分红",
    "etf_split_research": "ETF 份额拆分", "cn_macro_release_research": "中国宏观官方发布",
}


def _research_repair_capability(requirement: dict) -> str:
    kind = requirement.get("kind")
    if kind == "index_history":
        return "index_daily"
    return kind if kind in RESEARCH_SYNC_CAPABILITIES else "conversation_research"


class MarketAutomationError(RuntimeError):
    pass


class RepairLeaseLost(MarketAutomationError):
    """This execution can no longer publish a repair checkpoint."""


class MarketAutomationConflict(MarketAutomationError):
    pass


class ResearchSyncAdmissionBlocked(MarketAutomationConflict):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class MarketAutomationNotFound(MarketAutomationError):
    pass


class MarketAutomationPersistenceError(MarketAutomationError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _local_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(ZoneInfo(TIMEZONE))


def _iso_timestamp(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def data_repair_terminal_revision(record: dict[str, object]) -> str | None:
    """Return an opaque receipt revision usable only for one terminal-state retry."""

    status = record.get("status")
    completed_at = record.get("completed_at")
    request_id = record.get("request_id")
    requirement_sha256 = record.get("requirement_sha256")
    if status not in {"completed", "failed"} or not completed_at or not request_id or not requirement_sha256:
        return None
    return _hash({
        "schema_version": "market-data-repair-terminal-revision.v1",
        "request_id": str(request_id),
        "requirement_sha256": str(requirement_sha256),
        "status": str(status),
        "completed_at": _iso_timestamp(completed_at),
        "error_message": record.get("error_message"),
    })


CONVERSATION_REPAIR_ACTOR = "conversation-research"
CONVERSATION_REPAIR_MAX_BULK_DATES = 5
_CONVERSATION_REPAIR_RETRY_COOLDOWN = timedelta(minutes=5)


def conversation_repair_retry_revision(record: dict[str, object]) -> str | None:
    if (record.get("status") not in {"completed", "failed"} or record.get("self_service_retry_evidence")
            or record.get("error_message") in {"self_service_scope_exceeds_bulk_dates", "research_sync_stopped"}):
        return None
    completed_at = record.get("completed_at")
    if not completed_at:
        return None
    age = datetime.now(timezone.utc) - datetime.fromisoformat(str(completed_at))
    if age < _CONVERSATION_REPAIR_RETRY_COOLDOWN:
        return None
    return data_repair_terminal_revision(record)


def conversation_repair_bulk_dates(requirement, assessment, readiness_store) -> set[str]:
    """Count every date needing a market-wide fetch, including declared valuation."""
    plan = assessment.get("repair_plan") or {}
    dates = set(plan.get("full_sessions") or ()) | set(plan.get("session_supplements") or ())
    if (requirement.get("declared") or {}).get("daily_basic"):
        rows = readiness_store._execute("""SELECT s.trade_date FROM market_trading_sessions s
            LEFT JOIN market_daily_basic_completeness b ON b.trade_date=s.trade_date
            WHERE s.is_open=TRUE AND s.trade_date BETWEEN :start AND :end AND b.trade_date IS NULL""",
            {"start": requirement["start_date"], "end": requirement["end_date"]})
        dates.update(row["trade_date"] for row in rows)
    return dates


class MarketAutomationStore(PgStoreMixin):
    SCHEMA_DDL: list[str] = [
        """
        CREATE TABLE IF NOT EXISTS market_sync_config (
            config_id TEXT PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            schedule_time TEXT NOT NULL DEFAULT '18:30',
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            catchup_days INTEGER NOT NULL DEFAULT 7,
            security_master_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            version INTEGER NOT NULL DEFAULT 1,
            updated_by TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        INSERT INTO market_sync_config
            (config_id, enabled, schedule_time, timezone, catchup_days,
             security_master_enabled, version, updated_by, updated_at)
        VALUES ('default', FALSE, '18:30', 'Asia/Shanghai', 7, TRUE, 1, 'system', now())
        ON CONFLICT (config_id) DO NOTHING
        """,
        """
        CREATE TABLE IF NOT EXISTS market_sync_config_requests (
            idempotency_key TEXT PRIMARY KEY,
            request_sha256 TEXT NOT NULL,
            result_json JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_trading_sessions (
            trade_date TEXT PRIMARY KEY,
            exchange TEXT NOT NULL,
            is_open BOOLEAN NOT NULL,
            previous_open_date TEXT,
            data_source TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            retrieved_at TIMESTAMPTZ NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_trading_calendar_import_proofs (
            source_bundle_sha256 TEXT PRIMARY KEY,
            exchange TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            retrieved_at TIMESTAMPTZ NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_trading_sessions_open_idx
            ON market_trading_sessions(is_open, trade_date DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS market_session_sync_jobs (
            job_id TEXT PRIMARY KEY,
            trade_date TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 4,
            rows_received BIGINT NOT NULL DEFAULT 0,
            rows_inserted BIGINT NOT NULL DEFAULT 0,
            rows_kept BIGINT NOT NULL DEFAULT 0,
            dataset_sha256 TEXT,
            error_code TEXT,
            error_message TEXT,
            scheduled_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            next_attempt_at TIMESTAMPTZ,
            lease_until TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        ALTER TABLE market_session_sync_jobs ADD COLUMN IF NOT EXISTS self_service_requeue_evidence JSONB
        """,
        """
        CREATE INDEX IF NOT EXISTS market_session_sync_jobs_claim_idx
            ON market_session_sync_jobs(status, next_attempt_at, trade_date)
        """,
        """
        CREATE TABLE IF NOT EXISTS market_session_completeness (
            trade_date TEXT PRIMARY KEY REFERENCES market_trading_sessions(trade_date),
            state TEXT NOT NULL,
            row_count BIGINT NOT NULL,
            dataset_sha256 TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            job_id TEXT NOT NULL REFERENCES market_session_sync_jobs(job_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_sync_worker_state (
            worker_id TEXT PRIMARY KEY,
            heartbeat_at TIMESTAMPTZ NOT NULL,
            last_scheduler_check_at TIMESTAMPTZ,
            last_calendar_refresh_at TIMESTAMPTZ,
            last_job_id TEXT,
            last_scheduled_date TEXT,
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        ALTER TABLE market_sync_worker_state
            ADD COLUMN IF NOT EXISTS last_scheduled_date TEXT
        """,
        """
        CREATE TABLE IF NOT EXISTS market_sync_run_requests (
            request_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            requested_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            claimed_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            result_json JSONB,
            error_message TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_data_repair_requests (
            request_id TEXT PRIMARY KEY,
            requirement_sha256 TEXT NOT NULL UNIQUE,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            requirement_json JSONB NOT NULL,
            status TEXT NOT NULL,
            requested_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            claimed_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            error_message TEXT
        )
        """,
        """
        ALTER TABLE market_data_repair_requests ADD COLUMN IF NOT EXISTS self_service_retry_evidence JSONB
        """,
        """ALTER TABLE market_data_repair_requests ADD COLUMN IF NOT EXISTS attempt INTEGER NOT NULL DEFAULT 1,
            ADD COLUMN IF NOT EXISTS stop_requested BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS repair_generation BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS research_progress JSONB,
            ADD COLUMN IF NOT EXISTS research_hold BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS research_retries INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS retry_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS repair_lease_until TIMESTAMPTZ""",
        """CREATE TABLE IF NOT EXISTS market_research_sync_stops (
            request_id TEXT NOT NULL, attempt INTEGER NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL,
            previous_status TEXT NOT NULL, requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            stopped_at TIMESTAMPTZ, affected INTEGER NOT NULL, PRIMARY KEY(request_id,attempt)
        )""",
        """CREATE TABLE IF NOT EXISTS market_research_sync_controls (
            capability_id TEXT PRIMARY KEY, paused BOOLEAN NOT NULL, max_active INTEGER,
            revision INTEGER NOT NULL CHECK (revision > 0),
            CHECK (max_active BETWEEN 1 AND 1000)
        )""",
        """CREATE TABLE IF NOT EXISTS market_research_sync_control_audit (
            audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, capability_id TEXT NOT NULL,
            actor TEXT NOT NULL, reason TEXT NOT NULL, previous_json JSONB NOT NULL, current_json JSONB NOT NULL,
            changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""",
        """ALTER TABLE market_data_repair_requests ADD COLUMN IF NOT EXISTS research_capability TEXT""",
        """UPDATE market_data_repair_requests SET research_capability=CASE requirement_json->>'kind'
            WHEN 'index_history' THEN 'index_daily'
            WHEN 'index_valuation' THEN 'index_valuation'
            WHEN 'sw2021_comparison' THEN 'sw2021_comparison' WHEN 'sw2021_breadth' THEN 'sw2021_breadth'
            WHEN 'fund_nav_research' THEN 'fund_nav_research'
            WHEN 'etf_price_share_research' THEN 'etf_price_share_research'
            WHEN 'fund_holdings_research' THEN 'fund_holdings_research'
            WHEN 'fund_dividend_research' THEN 'fund_dividend_research'
            WHEN 'etf_split_research' THEN 'etf_split_research'
            WHEN 'market_series' THEN 'market_series'
            WHEN 'cn_macro_release_research' THEN 'cn_macro_release_research'
            ELSE 'conversation_research' END
            WHERE research_capability IS NULL AND requested_by='conversation-research'""",
        """CREATE INDEX IF NOT EXISTS market_data_repair_research_capacity
            ON market_data_repair_requests(research_capability,status)
            WHERE research_capability IS NOT NULL""",

        """
        CREATE TABLE IF NOT EXISTS market_index_catalog_sync_runs (
            run_id TEXT PRIMARY KEY,
            requested_as_of TEXT NOT NULL,
            status TEXT NOT NULL,
            result_json JSONB NOT NULL,
            requested_by TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            completed_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_index_catalog_sync_runs_date_idx
            ON market_index_catalog_sync_runs(requested_as_of DESC, created_at DESC)
        """,
    ]

    def __init__(self, database_url: str | None = None) -> None:
        try:
            super().__init__(database_url)
        except SQLAlchemyError as error:
            raise MarketAutomationPersistenceError("market automation storage is unavailable") from error

    def get_config(self) -> dict[str, object]:
        row = self._fetch_one("SELECT * FROM market_sync_config WHERE config_id = 'default'")
        if row is None:
            raise MarketAutomationNotFound("market sync configuration not found")
        return self._public_config(row)

    def update_config(self, payload: object, *, actor: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("market sync configuration must be an object")
        allowed = {
            "enabled", "schedule_time", "catchup_days", "security_master_enabled",
            "expected_version", "idempotency_key",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"market sync configuration has unknown fields: {', '.join(unknown)}")
        if not isinstance(payload.get("enabled"), bool):
            raise ValueError("enabled must be boolean")
        schedule_time = payload.get("schedule_time")
        if not isinstance(schedule_time, str) or not _TIME.fullmatch(schedule_time):
            raise ValueError("schedule_time must use HH:MM")
        catchup_days = payload.get("catchup_days")
        if isinstance(catchup_days, bool) or not isinstance(catchup_days, int) or not 1 <= catchup_days <= MAX_CATCHUP_DAYS:
            raise ValueError(f"catchup_days must be between 1 and {MAX_CATCHUP_DAYS}")
        if not isinstance(payload.get("security_master_enabled"), bool):
            raise ValueError("security_master_enabled must be boolean")
        expected_version = payload.get("expected_version")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ValueError("expected_version must be a positive integer")
        key = payload.get("idempotency_key")
        if not isinstance(key, str) or not _IDEMPOTENCY.fullmatch(key):
            raise ValueError("idempotency_key is invalid")
        actor_text = str(actor).strip()
        if not actor_text or len(actor_text) > 128:
            raise ValueError("actor principal is invalid")
        request = {
            "enabled": payload["enabled"],
            "schedule_time": schedule_time,
            "catchup_days": catchup_days,
            "security_master_enabled": payload["security_master_enabled"],
            "expected_version": expected_version,
        }
        request_sha = _hash(request)
        with self._transaction() as connection:
            replay = fetch_one(
                connection,
                "SELECT * FROM market_sync_config_requests WHERE idempotency_key = :key",
                {"key": key},
            )
            if replay is not None:
                if replay["request_sha256"] != request_sha:
                    raise MarketAutomationConflict("market sync configuration idempotency key was reused")
                return dict(replay["result_json"])
            current = fetch_one(
                connection,
                "SELECT * FROM market_sync_config WHERE config_id = 'default' FOR UPDATE",
            )
            if current is None:
                raise MarketAutomationNotFound("market sync configuration not found")
            if int(current["version"]) != expected_version:
                raise MarketAutomationConflict("market sync configuration version conflict")
            now = _now()
            execute(
                connection,
                """UPDATE market_sync_config SET enabled = :enabled,
                   schedule_time = :schedule_time, catchup_days = :catchup_days,
                   security_master_enabled = :security_master_enabled,
                   version = version + 1, updated_by = :actor, updated_at = :now
                   WHERE config_id = 'default'""",
                {**request, "actor": actor_text, "now": now},
            )
            updated = fetch_one(connection, "SELECT * FROM market_sync_config WHERE config_id = 'default'")
            assert updated is not None
            result = self._public_config(updated)
            execute(
                connection,
                """INSERT INTO market_sync_config_requests
                   (idempotency_key, request_sha256, result_json, created_at)
                   VALUES (:key, :sha, :result, :now)""",
                {"key": key, "sha": request_sha, "result": result, "now": now},
            )
        return result

    def _persist_calendar_result(
        self, connection, result, *, now: str, only_if_unverified: bool,
    ) -> tuple[int, int]:
        persisted = 0
        open_count = 0
        for session in result.sessions:
            if only_if_unverified:
                current = fetch_one(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                        data_source,request_fingerprint,retrieved_at,content_sha256
                    FROM market_trading_sessions WHERE trade_date=:date FOR UPDATE""",
                    {"date": session.trade_date})
                if current is not None and _verified_calendar_document(current) is not None:
                    continue
            content = session.as_dict()
            execute(
                connection,
                """INSERT INTO market_trading_sessions
                   (trade_date, exchange, is_open, previous_open_date, data_source,
                    request_fingerprint, retrieved_at, content_sha256, updated_at)
                   VALUES (:trade_date, :exchange, :is_open, :previous_open_date,
                           'tushare', :request_fingerprint, :retrieved_at, :sha, :now)
                   ON CONFLICT (trade_date) DO UPDATE SET
                     exchange = excluded.exchange, is_open = excluded.is_open,
                     previous_open_date = excluded.previous_open_date,
                     data_source = excluded.data_source,
                     request_fingerprint = excluded.request_fingerprint,
                     retrieved_at = excluded.retrieved_at,
                     content_sha256 = excluded.content_sha256,
                     updated_at = excluded.updated_at""",
                {
                    **content,
                    "request_fingerprint": result.provenance.request_fingerprint,
                    "retrieved_at": result.provenance.retrieved_at,
                    "sha": _hash(content),
                    "now": now,
                },
            )
            persisted += 1
            open_count += int(bool(session.is_open))
        if persisted:
            imported_dates = [str(item.trade_date) for item in result.sessions]
            execute(connection, """DELETE FROM market_trading_calendar_import_proofs
                WHERE start_date <= :end_date AND end_date >= :start_date""",
                {"start_date": min(imported_dates), "end_date": max(imported_dates)})
        return persisted, open_count

    def refresh_calendar(
        self,
        provider: TushareProvider,
        *,
        start_date: str,
        end_date: str,
        only_missing: bool = False,
    ) -> dict[str, object]:
        request = TradingCalendarRequest(start_date, end_date).normalized()
        if not only_missing:
            result = provider.fetch_trading_calendar(request)
            if not result.sessions:
                raise ProviderProtocolError("provider returned an empty trading calendar")
            now = _now()
            with self._transaction() as connection:
                self._persist_calendar_result(connection, result, now=now, only_if_unverified=False)
                from .research_progress import guard_current
                guard_current(connection)
            return {
                "start_date": request.start_date,
                "end_date": request.end_date,
                "row_count": len(result.sessions),
                "open_count": sum(item.is_open for item in result.sessions),
                "request_fingerprint": result.provenance.request_fingerprint,
            }

        first = datetime.strptime(request.start_date, "%Y%m%d").date()
        last = datetime.strptime(request.end_date, "%Y%m%d").date()
        imported_count = 0
        imported_open_count = 0
        request_fingerprint = None
        with self._transaction() as connection:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                    {"key": "market-trading-calendar.v1"})
            existing_rows = execute(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                    data_source,request_fingerprint,retrieved_at,content_sha256
                FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
                {"start": request.start_date, "end": request.end_date})
            verified_dates = {
                str(row["trade_date"]) for row in existing_rows
                if _verified_calendar_document(row) is not None
            }
            gaps: list[tuple[date, date]] = []
            gap_start: date | None = None
            gap_end: date | None = None
            for offset in range((last - first).days + 1):
                current = first + timedelta(days=offset)
                compact = current.strftime("%Y%m%d")
                if compact in verified_dates:
                    if gap_start is not None and gap_end is not None:
                        gaps.append((gap_start, gap_end))
                    gap_start = gap_end = None
                    continue
                if gap_start is None:
                    gap_start = gap_end = current
                else:
                    gap_end = current
            if gap_start is not None and gap_end is not None:
                gaps.append((gap_start, gap_end))
            now = _now()
            for gap_start, gap_end in gaps:
                gap_first = gap_start.strftime("%Y%m%d")
                gap_last = gap_end.strftime("%Y%m%d")
                result = provider.fetch_trading_calendar(TradingCalendarRequest(gap_first, gap_last))
                expected_dates = {
                    (gap_start + timedelta(days=offset)).strftime("%Y%m%d")
                    for offset in range((gap_end - gap_start).days + 1)
                }
                fetched_dates = [str(item.trade_date) for item in result.sessions]
                if not result.sessions or set(fetched_dates) != expected_dates or len(fetched_dates) != len(set(fetched_dates)):
                    raise ProviderProtocolError("provider returned incomplete trading calendar coverage")
                request_fingerprint = result.provenance.request_fingerprint
                persisted, opened = self._persist_calendar_result(
                    connection, result, now=now, only_if_unverified=True,
                )
                imported_count += persisted
                imported_open_count += opened
            from .research_progress import guard_current
            guard_current(connection)
        return {
            "start_date": request.start_date,
            "end_date": request.end_date,
            "row_count": imported_count,
            "open_count": imported_open_count,
            "reused_count": max(0, (last - first).days + 1 - imported_count),
            "request_fingerprint": request_fingerprint,
        }

    def refresh_current_calendar_if_missing(
        self,
        provider_factory: Callable[[], TushareProvider],
        *,
        now: datetime | None = None,
    ) -> bool:
        """Persist today's verified SSE calendar before the close-time scheduler.

        Calendar availability is independent of the configured full-market
        import time. The existing automation switch still controls this worker
        refresh, and an already-persisted open or closed date is sufficient.
        """

        if not self.get_config()["enabled"]:
            return False
        local_date = _local_now(now).strftime("%Y%m%d")
        if self._fetch_one(
            "SELECT trade_date FROM market_trading_sessions WHERE trade_date=:date",
            {"date": local_date},
        ) is not None:
            return False
        self.refresh_calendar(
            provider_factory(), start_date=local_date, end_date=local_date,
        )
        persisted = self._fetch_one(
            "SELECT trade_date FROM market_trading_sessions WHERE trade_date=:date",
            {"date": local_date},
        )
        if persisted is None:
            raise ProviderProtocolError(
                "provider response omitted the requested current trading-calendar date",
            )
        return True

    def import_verified_logical_calendar(
        self,
        *,
        sessions: list[dict[str, object]],
        start_date: str,
        end_date: str,
        source_bundle_sha256: str,
    ) -> dict[str, object]:
        """Import a verified bounded calendar without invoking a market provider.

        The source bundle digest is an import attestation. Individual source row
        hashes and provenance are verified here; no provider request is made.
        Existing calendar rows are immutable under this operation: exact replay
        is kept and any content or provenance difference is a conflict.
        """
        def normalized_date(value: object, field: str) -> str:
            if not isinstance(value, str):
                raise ValueError(f"{field} must be YYYYMMDD")
            compact = value.replace("-", "")
            try:
                parsed = datetime.strptime(compact, "%Y%m%d")
            except ValueError as error:
                raise ValueError(f"{field} must be a valid YYYYMMDD date") from error
            if parsed.strftime("%Y%m%d") != compact:
                raise ValueError(f"{field} must be a valid YYYYMMDD date")
            return compact

        first, last = normalized_date(start_date, "start_date"), normalized_date(end_date, "end_date")
        if first > last:
            raise ValueError("calendar start_date must not be after end_date")
        calendar_days = (datetime.strptime(last, "%Y%m%d") - datetime.strptime(first, "%Y%m%d")).days + 1
        if calendar_days > 401:
            raise ValueError("logical calendar import exceeds 401 days")
        if not isinstance(source_bundle_sha256, str) or not _SHA256.fullmatch(source_bundle_sha256):
            raise ValueError("source bundle SHA-256 is invalid")
        if not isinstance(sessions, list) or len(sessions) != calendar_days:
            raise ValueError("logical calendar must contain the complete date range")

        expected_dates = [
            (datetime.strptime(first, "%Y%m%d") + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(calendar_days)
        ]
        rows: list[dict[str, object]] = []
        latest_open: str | None = None
        request_fingerprint: str | None = None
        retrieved_at: str | None = None
        allowed_fields = {
            "trade_date", "exchange", "is_open", "previous_open_date", "data_source",
            "request_fingerprint", "retrieved_at", "content_sha256", "updated_at",
        }
        for expected_date, raw in zip(expected_dates, sessions, strict=True):
            if not isinstance(raw, dict) or set(raw) != allowed_fields:
                raise ValueError("logical calendar row schema is invalid")
            trade_date = normalized_date(raw.get("trade_date"), "trade_date")
            if trade_date != expected_date:
                raise ValueError("logical calendar must contain unique consecutive dates")
            exchange = raw.get("exchange")
            is_open = raw.get("is_open")
            previous_raw = raw.get("previous_open_date")
            previous_open = (
                None if previous_raw is None else normalized_date(previous_raw, "previous_open_date")
            )
            if exchange != "SSE" or not isinstance(is_open, bool):
                raise ValueError("logical calendar must contain typed SSE sessions")
            if previous_open is not None and previous_open >= trade_date:
                raise ValueError("logical calendar previous-open date is invalid")
            if latest_open is not None and previous_open != latest_open:
                raise ValueError("logical calendar previous-open linkage is invalid")
            if latest_open is None and previous_open is not None and previous_open >= first:
                raise ValueError("logical calendar previous-open linkage is invalid")
            if raw.get("data_source") != "tushare":
                raise ValueError("logical calendar source must be Tushare")
            fingerprint = raw.get("request_fingerprint")
            if not isinstance(fingerprint, str) or not _SHA256.fullmatch(fingerprint):
                raise ValueError("logical calendar request fingerprint is invalid")
            retrieved_value = raw.get("retrieved_at")
            if not isinstance(retrieved_value, str) or not retrieved_value.strip():
                raise ValueError("logical calendar retrieval timestamp is invalid")
            try:
                retrieved = datetime.fromisoformat(retrieved_value.replace("Z", "+00:00"))
            except ValueError as error:
                raise ValueError("logical calendar retrieval timestamp is invalid") from error
            if retrieved.tzinfo is None:
                raise ValueError("logical calendar retrieval timestamp must include a timezone")
            retrieved_text = retrieved.isoformat()
            if request_fingerprint is None:
                request_fingerprint = fingerprint
                retrieved_at = retrieved_text
            elif fingerprint != request_fingerprint or retrieved_text != retrieved_at:
                raise ValueError("logical calendar provenance must be one provider response")
            canonical = {
                "trade_date": trade_date,
                "exchange": exchange,
                "is_open": is_open,
                "previous_open_date": previous_open,
            }
            content_sha256 = raw.get("content_sha256")
            if not isinstance(content_sha256, str) or not _SHA256.fullmatch(content_sha256):
                raise ValueError("logical calendar row hash is invalid")
            if _hash(canonical) != content_sha256:
                raise ValueError("logical calendar row hash does not match canonical fields")
            updated_value = raw.get("updated_at")
            if not isinstance(updated_value, str) or not updated_value.strip():
                raise ValueError("logical calendar update timestamp is invalid")
            try:
                updated = datetime.fromisoformat(updated_value.replace("Z", "+00:00"))
            except ValueError as error:
                raise ValueError("logical calendar update timestamp is invalid") from error
            if updated.tzinfo is None:
                raise ValueError("logical calendar update timestamp must include a timezone")
            rows.append({
                **canonical,
                "data_source": "tushare",
                "request_fingerprint": fingerprint,
                "retrieved_at": retrieved_text,
                "content_sha256": content_sha256,
            })
            if is_open:
                latest_open = trade_date

        if not rows or request_fingerprint is None or retrieved_at is None:
            raise ValueError("logical calendar must contain at least one row")
        dataset_sha256 = _hash({
            "exchange": "SSE", "start_date": first, "end_date": last,
            "sessions": [row["content_sha256"] for row in rows],
        })
        inserted_count = 0
        with self._transaction() as connection:
            for row in rows:
                existing = fetch_one(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                        data_source,request_fingerprint,retrieved_at,content_sha256
                    FROM market_trading_sessions WHERE trade_date=:trade_date FOR UPDATE""",
                    {"trade_date": row["trade_date"]})
                if existing is None:
                    inserted = execute(connection, """INSERT INTO market_trading_sessions
                        (trade_date,exchange,is_open,previous_open_date,data_source,request_fingerprint,
                         retrieved_at,content_sha256,updated_at)
                        VALUES (:trade_date,:exchange,:is_open,:previous_open_date,:data_source,
                                :request_fingerprint,:retrieved_at,:content_sha256,now())
                        ON CONFLICT (trade_date) DO NOTHING RETURNING trade_date""", row)
                    inserted_count += int(bool(inserted))
                    existing = fetch_one(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                        data_source,request_fingerprint,retrieved_at,content_sha256
                        FROM market_trading_sessions WHERE trade_date=:trade_date FOR UPDATE""",
                        {"trade_date": row["trade_date"]})
                if existing is None or any(
                    str(existing[field]) != str(row[field])
                    for field in ("trade_date", "exchange", "is_open", "data_source",
                                  "request_fingerprint", "content_sha256")
                ) or existing["previous_open_date"] != row["previous_open_date"] or (
                    _iso_timestamp(existing["retrieved_at"]) != row["retrieved_at"]
                ):
                    raise MarketAutomationConflict("logical calendar conflicts with an existing session")

            proof = fetch_one(connection, """SELECT exchange,start_date,end_date,row_count,
                    content_sha256,request_fingerprint,retrieved_at
                FROM market_trading_calendar_import_proofs
                WHERE source_bundle_sha256=:source_bundle_sha256 FOR UPDATE""",
                {"source_bundle_sha256": source_bundle_sha256})
            proof_values = {
                "exchange": "SSE", "start_date": first, "end_date": last,
                "row_count": len(rows), "content_sha256": dataset_sha256,
                "request_fingerprint": request_fingerprint, "retrieved_at": retrieved_at,
            }
            if proof is None:
                execute(connection, """INSERT INTO market_trading_calendar_import_proofs
                    (source_bundle_sha256,exchange,start_date,end_date,row_count,content_sha256,
                     request_fingerprint,retrieved_at,imported_at)
                    VALUES (:source_bundle_sha256,:exchange,:start_date,:end_date,:row_count,
                            :content_sha256,:request_fingerprint,:retrieved_at,now())
                    ON CONFLICT (source_bundle_sha256) DO NOTHING RETURNING source_bundle_sha256""",
                    {"source_bundle_sha256": source_bundle_sha256, **proof_values})
                proof = fetch_one(connection, """SELECT exchange,start_date,end_date,row_count,
                        content_sha256,request_fingerprint,retrieved_at
                    FROM market_trading_calendar_import_proofs
                    WHERE source_bundle_sha256=:source_bundle_sha256 FOR UPDATE""",
                    {"source_bundle_sha256": source_bundle_sha256})
            if proof is None or any(
                str(proof[field]) != str(value)
                for field, value in proof_values.items() if field != "retrieved_at"
            ) or _iso_timestamp(proof["retrieved_at"]) != retrieved_at:
                raise MarketAutomationConflict("logical calendar source bundle conflicts with an existing import")

        return {
            "start_date": first, "end_date": last, "row_count": len(rows),
            "inserted_count": inserted_count, "kept_count": len(rows) - inserted_count,
            "content_sha256": dataset_sha256, "source_bundle_sha256": source_bundle_sha256,
        }

    def request_run_now(self, payload: object, *, actor: object) -> tuple[dict[str, object], bool]:
        if not isinstance(payload, dict) or set(payload) != {"idempotency_key"}:
            raise ValueError("run-now request must contain exactly idempotency_key")
        key = payload.get("idempotency_key")
        if not isinstance(key, str) or not _IDEMPOTENCY.fullmatch(key):
            raise ValueError("idempotency_key is invalid")
        actor_text = str(actor).strip()
        if not actor_text or len(actor_text) > 128:
            raise ValueError("actor principal is invalid")
        with self._transaction() as connection:
            existing = fetch_one(
                connection,
                "SELECT * FROM market_sync_run_requests WHERE idempotency_key = :key",
                {"key": key},
            )
            if existing is not None:
                return self._public_run_request(existing), False
            request_id = f"market_run_{uuid.uuid4().hex}"
            execute(
                connection,
                """INSERT INTO market_sync_run_requests
                   (request_id, idempotency_key, status, requested_by, created_at)
                   VALUES (:request_id, :key, 'queued', :actor, :now)""",
                {"request_id": request_id, "key": key, "actor": actor_text, "now": _now()},
            )
        return self.get_run_request(request_id), True

    def claim_run_request(self) -> dict[str, object] | None:
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT * FROM market_sync_run_requests WHERE status = 'queued'
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""",
            )
            if row is None:
                return None
            execute(
                connection,
                """UPDATE market_sync_run_requests SET status = 'running', claimed_at = :now
                   WHERE request_id = :request_id""",
                {"request_id": row["request_id"], "now": _now()},
            )
        return self.get_run_request(row["request_id"])

    def complete_run_request(
        self,
        request_id: object,
        *,
        result: list[dict[str, object]] | None = None,
        error: str | None = None,
    ) -> dict[str, object]:
        self._execute(
            """UPDATE market_sync_run_requests SET status = :status,
               completed_at = :now, result_json = :result, error_message = :error
               WHERE request_id = :request_id""",
            {
                "request_id": str(request_id),
                "status": "failed" if error else "completed",
                "now": _now(),
                "result": result or [],
                "error": error,
            },
        )
        return self.get_run_request(request_id)

    def get_run_request(self, request_id: object) -> dict[str, object]:
        row = self._fetch_one(
            "SELECT * FROM market_sync_run_requests WHERE request_id = :request_id",
            {"request_id": str(request_id)},
        )
        if row is None:
            raise MarketAutomationNotFound("market sync run request not found")
        return self._public_run_request(row)

    def enqueue_due_sessions(
        self,
        *,
        now: datetime | None = None,
        force: bool = False,
        scheduled_by: str = "scheduler",
    ) -> list[dict[str, object]]:
        local = _local_now(now)
        config = self.get_config()
        if not force:
            if not config["enabled"] or local.strftime("%H:%M") < config["schedule_time"]:
                return []
        first = (local.date() - timedelta(days=int(config["catchup_days"]) - 1)).strftime("%Y%m%d")
        last = local.strftime("%Y%m%d")
        sessions = self._execute(
            """SELECT trade_date FROM market_trading_sessions
               WHERE is_open = TRUE AND trade_date BETWEEN :first AND :last
               ORDER BY trade_date""",
            {"first": first, "last": last},
        )
        created: list[dict[str, object]] = []
        for session in sessions:
            trade_date = str(session["trade_date"])
            with self._transaction() as connection:
                existing = fetch_one(
                    connection,
                    "SELECT * FROM market_session_sync_jobs WHERE trade_date = :trade_date FOR UPDATE",
                    {"trade_date": trade_date},
                )
                now_text = _now()
                if existing is None:
                    job_id = f"market_session_{uuid.uuid4().hex}"
                    execute(
                        connection,
                        """INSERT INTO market_session_sync_jobs
                           (job_id, trade_date, status, scheduled_by, created_at, updated_at)
                           VALUES (:job_id, :trade_date, 'queued', :scheduled_by, :now, :now)""",
                        {
                            "job_id": job_id,
                            "trade_date": trade_date,
                            "scheduled_by": scheduled_by,
                            "now": now_text,
                        },
                    )
                elif force and existing["status"] == "failed":
                    job_id = str(existing["job_id"])
                    execute(
                        connection,
                        """UPDATE market_session_sync_jobs SET status = 'queued', attempts = 0,
                           next_attempt_at = NULL, lease_until = NULL, error_code = NULL,
                           error_message = NULL, completed_at = NULL, updated_at = :now
                           WHERE job_id = :job_id""",
                        {"job_id": job_id, "now": now_text},
                    )
                else:
                    continue
            created.append(self.get_job(job_id))
        return created

    def enqueue_dates(
        self,
        trade_dates: list[str],
        *,
        scheduled_by: str,
        force_completed: bool = False,
    ) -> list[dict[str, object]]:
        """Queue a bounded, calendar-verified repair without broad provider access."""
        dates = sorted(set(str(value) for value in trade_dates))
        if len(dates) > 250:
            raise ValueError("data repair exceeds 250 trading sessions")
        created: list[dict[str, object]] = []
        for trade_date in dates:
            session = self._fetch_one(
                "SELECT is_open FROM market_trading_sessions WHERE trade_date=:date", {"date": trade_date},
            )
            if session is None or not session["is_open"]:
                raise ValueError("data repair date is not a known open trading session")
            with self._transaction() as connection:
                existing = fetch_one(connection,
                    "SELECT * FROM market_session_sync_jobs WHERE trade_date=:date FOR UPDATE",
                    {"date": trade_date})
                if existing is None:
                    job_id, now = f"market_session_{uuid.uuid4().hex}", _now()
                    execute(connection, """INSERT INTO market_session_sync_jobs
                        (job_id,trade_date,status,scheduled_by,created_at,updated_at)
                        VALUES (:job_id,:date,'queued',:by,:now,:now)""",
                        {"job_id": job_id, "date": trade_date, "by": scheduled_by, "now": now})
                elif existing["status"] == "failed" or (
                    existing["status"] == "completed" and (
                        force_completed
                        or self._fetch_one("""SELECT state FROM market_session_completeness
                            WHERE trade_date=:date AND state='provider_snapshot_with_declared_inputs_complete'""",
                            {"date": trade_date}) is None
                    )
                ):
                    evidence = existing.get("self_service_requeue_evidence")
                    if scheduled_by == CONVERSATION_REPAIR_ACTOR:
                        if evidence:
                            continue
                        completed_at = existing.get("completed_at")
                        if (existing["status"] == "failed" and completed_at
                                and datetime.now(timezone.utc) - datetime.fromisoformat(completed_at)
                                < _CONVERSATION_REPAIR_RETRY_COOLDOWN):
                            continue
                        evidence = {
                            "status": existing["status"], "completed_at": completed_at,
                            "error_code": existing.get("error_code"), "attempts": existing["attempts"],
                            "requeued_at": _now(),
                        }
                    job_id, now = str(existing["job_id"]), _now()
                    execute(connection, """UPDATE market_session_sync_jobs SET status='queued',attempts=0,
                        next_attempt_at=NULL,lease_until=NULL,error_code=NULL,error_message=NULL,
                        completed_at=NULL,updated_at=:now,self_service_requeue_evidence=:evidence
                        WHERE job_id=:job_id""",
                        {"job_id": job_id, "now": now, "evidence": evidence})
                else:
                    continue
            created.append(self.get_job(job_id))
        return created

    @staticmethod
    def _research_sync_policy(connection, capability: str, *, lock: bool = False) -> dict:
        if lock:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtext(:key))",
                    {"key": "research-sync-policy|" + capability})
        row = fetch_one(connection, """SELECT paused,max_active,revision FROM market_research_sync_controls
                                      WHERE capability_id=:capability""", {"capability": capability})
        return dict(row) if row else {"paused": False, "max_active": None, "revision": 0}

    def research_sync_controls(self) -> dict:
        with self._transaction() as connection:
            rows = execute(connection, """SELECT capability_id,paused,max_active,revision
                                        FROM market_research_sync_controls""")
            stored = {row["capability_id"]: {key: row[key] for key in ("paused", "max_active", "revision")}
                      for row in rows}
            last = {row["capability_id"]: row for row in execute(connection, """SELECT DISTINCT ON (capability_id)
                capability_id,actor,reason,changed_at FROM market_research_sync_control_audit
                ORDER BY capability_id,audit_id DESC""")}
            counts = {row["research_capability"]: row["active"] for row in execute(connection, """
                SELECT research_capability,count(*) AS active FROM market_data_repair_requests
                WHERE research_capability IS NOT NULL AND status IN ('queued','running','waiting_for_sessions')
                GROUP BY research_capability""")}
        return {"controls": [
            {"capability_id": capability, "label": label, "active": counts.get(capability, 0),
             "last_change": last.get(capability),
             **stored.get(capability, {"paused": False, "max_active": None, "revision": 0})}
            for capability, label in RESEARCH_SYNC_CAPABILITIES.items()
        ]}

    def set_research_sync_control(self, capability: str, payload: dict, *, actor: str) -> dict:
        if capability not in RESEARCH_SYNC_CAPABILITIES or set(payload) != {"paused", "max_active", "revision", "reason"}:
            raise ValueError("exact research sync capability control required")
        maximum, revision, reason = (payload[key] for key in ("max_active", "revision", "reason"))
        if (type(payload["paused"]) is not bool or type(revision) is not int or revision < 0
                or (maximum is not None and (type(maximum) is not int or not 1 <= maximum <= 1000))
                or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 240
                or any(ord(character) < 32 for character in reason)):
            raise ValueError("invalid research sync policy or audit reason")
        with self._transaction() as connection:
            previous = self._research_sync_policy(connection, capability, lock=True)
            if previous["revision"] != revision:
                raise MarketAutomationConflict("同步接单设置已变化，请刷新后再提交。")
            if previous["paused"] == payload["paused"] and previous["max_active"] == maximum:
                return previous
            current = {"revision": revision + 1, "paused": payload["paused"], "max_active": maximum}
            execute(connection, """INSERT INTO market_research_sync_controls(capability_id,paused,max_active,revision)
                VALUES (:id,:paused,:max_active,:revision) ON CONFLICT(capability_id) DO UPDATE
                SET paused=excluded.paused,max_active=excluded.max_active,revision=excluded.revision""",
                {"id": capability, **current})
            execute(connection, """INSERT INTO market_research_sync_control_audit
                (capability_id,actor,reason,previous_json,current_json) VALUES (:id,:actor,:reason,:before,:after)""",
                {"id": capability, "actor": actor, "reason": reason.strip(), "before": previous, "after": current})
            return current

    @staticmethod
    def _require_research_sync_admission(connection, capability: str, policy: dict, *, new_repair: bool):
        if policy["paused"]:
            raise ResearchSyncAdmissionBlocked("research_sync_paused", "该数据能力暂时暂停接单。")
        maximum = policy["max_active"]
        if new_repair and maximum is not None:
            active = fetch_one(connection, """SELECT count(*) AS total FROM market_data_repair_requests
                WHERE research_capability=:id AND status IN ('queued','running','waiting_for_sessions')""",
                {"id": capability})["total"]
            if active >= maximum:
                raise ResearchSyncAdmissionBlocked("research_sync_capacity_reached", "该数据能力的共享同步队列已满。")

    def request_data_repair(
        self, *, requirement: dict[str, object], requested_by: str, retry_terminal: bool = True, _connection=None,
    ) -> dict[str, object]:
        with (self._transaction() if _connection is None else nullcontext(_connection)) as connection:
            requirement_sha256 = str(requirement["requirement_sha256"])
            start_date, end_date = str(requirement["start_date"]), str(requirement["end_date"])
            capability = _research_repair_capability(requirement) if requested_by == CONVERSATION_REPAIR_ACTOR else None
            policy = self._research_sync_policy(connection, capability, lock=True) if capability else None
            existing = fetch_one(connection, "SELECT * FROM market_data_repair_requests WHERE requirement_sha256=:sha FOR UPDATE",
                                       {"sha": requirement_sha256})
            if existing and existing["stop_requested"] and existing["status"] == "running":
                raise ResearchSyncAdmissionBlocked("research_sync_stopping", "共享同步正在停止，请稍后再申请。")
            requeue = existing is not None and existing["status"] in {"completed", "failed"} and (
                retry_terminal or (capability is not None and existing["stop_requested"])
            )
            if policy is not None:
                self._require_research_sync_admission(connection, capability, policy, new_repair=existing is None or requeue)
            if existing is not None:
                if capability and existing["research_hold"]:
                    execute(connection, "UPDATE market_data_repair_requests SET research_hold=false WHERE request_id=:id",
                            {"id": existing["request_id"]})
                if capability and not existing.get("research_capability"):
                    execute(connection, """UPDATE market_data_repair_requests SET research_capability=:capability
                        WHERE request_id=:id AND research_capability IS NULL""",
                        {"id": existing["request_id"], "capability": capability})
                if requeue:
                    execute(connection, """UPDATE market_data_repair_requests
                        SET status='queued',attempt=attempt+1,stop_requested=FALSE,claimed_at=NULL,completed_at=NULL,error_message=NULL,
                            research_hold=false,research_progress=NULL,research_retries=0,retry_at=NULL,
                            requested_by=:by WHERE request_id=:id""",
                        {"id": existing["request_id"], "by": requested_by})
                    existing = fetch_one(connection,
                        "SELECT * FROM market_data_repair_requests WHERE request_id=:id",
                        {"id": existing["request_id"]},
                    )
                return dict(existing)
            request_id, now = f"datarepair_{uuid.uuid4().hex}", _now()
            execute(connection, """INSERT INTO market_data_repair_requests
                (request_id,requirement_sha256,start_date,end_date,requirement_json,status,requested_by,created_at,research_capability)
                VALUES (:id,:sha,:start,:end,:requirement,'queued',:by,:now,:capability)
                ON CONFLICT (requirement_sha256) DO NOTHING""",
                {"id": request_id, "sha": requirement_sha256, "start": start_date,
                 "end": end_date, "requirement": requirement, "by": requested_by, "now": now, "capability": capability})
            return dict(fetch_one(connection, "SELECT * FROM market_data_repair_requests WHERE requirement_sha256=:sha",
                                        {"sha": requirement_sha256}) or {})

    def get_data_repair_by_requirement(self, requirement_sha256: str) -> dict[str, object] | None:
        row = self._fetch_one(
            "SELECT * FROM market_data_repair_requests WHERE requirement_sha256=:sha",
            {"sha": requirement_sha256},
        )
        return dict(row) if row is not None else None

    def get_data_repair(self, request_id: object) -> dict[str, object]:
        row = self._fetch_one(
            "SELECT * FROM market_data_repair_requests WHERE request_id=:id",
            {"id": str(request_id)},
        )
        if row is None:
            raise MarketAutomationNotFound("data repair request not found")
        return dict(row)

    def claim_data_repair(self) -> dict[str, object] | None:
        with self._transaction() as connection:
            row = fetch_one(connection, """SELECT * FROM market_data_repair_requests
                WHERE status='queued' AND NOT research_hold AND (retry_at IS NULL OR retry_at<=clock_timestamp())
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""")
            if row is None:
                return None
            return fetch_one(connection, """UPDATE market_data_repair_requests SET status='running',
                claimed_at=clock_timestamp(), repair_generation=repair_generation+1,
                repair_lease_until=clock_timestamp()+:seconds * interval '1 second'
                WHERE request_id=:id RETURNING *""", {"id": row["request_id"], "seconds": REPAIR_LEASE_SECONDS})

    def retry_transient_research(self, claim):
        return bool(self._execute("""UPDATE market_data_repair_requests SET status='queued',
            repair_lease_until=NULL, claimed_at=NULL, research_retries=research_retries+1,
            retry_at=clock_timestamp() + (research_retries+1)*interval '30 seconds'
            WHERE request_id=:id AND status='running' AND repair_generation=:generation
            AND repair_lease_until>clock_timestamp() AND NOT stop_requested AND research_retries<2
            RETURNING request_id""", {"id": claim["request_id"], "generation": claim["repair_generation"]}))

    def renew_repair_lease(self, claim: dict) -> bool:
        return bool(self._execute("""UPDATE market_data_repair_requests
            SET repair_lease_until=clock_timestamp()+:seconds * interval '1 second'
            WHERE request_id=:id AND status='running' AND repair_generation=:generation
              AND repair_lease_until>clock_timestamp() AND NOT stop_requested RETURNING request_id""",
            {"id": claim["request_id"], "generation": claim["repair_generation"], "seconds": REPAIR_LEASE_SECONDS}))

    @staticmethod
    def guard_repair(connection, claim: dict) -> None:
        # Hold the repair row through the segment/snapshot commit. A separate
        # pre-flight read would allow expiry and takeover between check and write.
        if not fetch_one(connection, """SELECT request_id FROM market_data_repair_requests
            WHERE request_id=:id AND status='running' AND repair_generation=:generation
              AND repair_lease_until>clock_timestamp() AND NOT stop_requested FOR UPDATE""",
            {"id": claim["request_id"], "generation": claim["repair_generation"]}):
            raise RepairLeaseLost("repair lease lost")

    def stop_research_sync(self, request_id: str, payload: dict, *, actor: str) -> dict:
        reason = payload.get("reason")
        attempt = payload.get("attempt")
        if (set(payload) != {"attempt", "reason"} or type(attempt) is not int or not 1 <= attempt <= 2147483647
                or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 240
                or any(ord(char) < 32 for char in reason)):
            raise ValueError("需要任务批次和有效的停止原因。")
        params = {"id": request_id, "attempt": attempt, "actor": actor, "reason": reason.strip()}
        with self._transaction() as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            row = fetch_one(connection, """SELECT * FROM market_data_repair_requests
                WHERE request_id=:id AND requested_by=:source AND research_capability IS NOT NULL FOR UPDATE""",
                {**params, "source": CONVERSATION_REPAIR_ACTOR})
            if not row:
                raise MarketAutomationNotFound("未找到研究同步任务。")
            if row["attempt"] != attempt:
                raise MarketAutomationConflict("任务批次已变化，请刷新。")
            if row["stop_requested"]:
                return {"status": "stopping" if row["status"] == "running" else "stopped"}
            if row["status"] not in {"queued", "running", "waiting_for_sessions"}:
                raise MarketAutomationConflict("任务已结束。")
            affected = execute(connection, """UPDATE data_demands SET status='cancelled',
                error_code='research_sync_stopped',stopped_attempt=:attempt,updated_at=now(),completed_at=now(),
                progress_json=progress_json || '{"stage":"cancelled"}'::jsonb
                WHERE scope_json->>'kind'='conversation_research' AND repair_request_ids_json->>0=:id
                AND status IN ('queued','syncing') RETURNING demand_id""", params)
            if not affected:
                raise MarketAutomationConflict("没有可停止的研究请求。")
            execute(connection, """UPDATE research_data_continuations c SET status='cancelled',
                reason='research_sync_stopped',updated_at=now() FROM data_demands d
                WHERE c.demand_id=d.demand_id AND d.repair_request_ids_json->>0=:id
                  AND d.error_code='research_sync_stopped' AND c.status IN ('waiting','dispatching')
                  AND c.dispatch_root_id IS NULL""", params)
            execute(connection, """INSERT INTO market_research_sync_stops
                (request_id,attempt,actor,reason,previous_status,affected)
                VALUES (:id,:attempt,:actor,:reason,:previous,:affected)""",
                {**params, "previous": row["status"], "affected": len(affected)})
            execute(connection, "UPDATE market_data_repair_requests SET stop_requested=TRUE WHERE request_id=:id", params)
            if row["status"] == "running":
                return {"status": "stopping"}
            self._finish_stop(connection, params)
            return {"status": "stopped"}

    @staticmethod
    def _finish_stop(connection, params):
        execute(connection, """UPDATE market_data_repair_requests SET status='failed',
            repair_lease_until=NULL,completed_at=now(),error_message='research_sync_stopped' WHERE request_id=:id AND attempt=:attempt""", params)
        execute(connection, """UPDATE market_research_sync_stops SET stopped_at=now()
            WHERE request_id=:id AND attempt=:attempt AND stopped_at IS NULL""", params)

    def stop_at_checkpoint(self, request_id: str, attempt: int, generation: int) -> bool:
        with self._transaction() as connection:
            params = {"id": request_id, "attempt": attempt, "generation": generation}
            row = fetch_one(connection, """SELECT stop_requested FROM market_data_repair_requests
                WHERE request_id=:id AND attempt=:attempt AND status='running'
                  AND repair_generation=:generation AND repair_lease_until>clock_timestamp() FOR UPDATE""", params)
            if row is None:
                return True
            if row["stop_requested"]:
                self._finish_stop(connection, params)
                return True
            return False

    def _advance_repair(self, request_id: str, status: str, error: str | None, *,
                        expected_attempt=None, expected_generation=None):
        with self._transaction() as connection:
            # Reconciliation owns only deferred attempts. A worker must own
            # this exact live generation, including on error and deferral.
            row = fetch_one(connection, """SELECT * FROM market_data_repair_requests
                WHERE request_id=:id AND (
                    (status='running' AND repair_generation=:generation AND repair_lease_until>clock_timestamp())
                    OR (status='waiting_for_sessions' AND attempt=:attempt AND :reconcile)
                ) FOR UPDATE""",
                {"id": request_id, "generation": expected_generation, "attempt": expected_attempt,
                 "reconcile": expected_generation is None})
            if not row or (expected_attempt is not None and row["attempt"] != expected_attempt):
                return None
            params = {"id": request_id, "attempt": row["attempt"]}
            if row["stop_requested"]:
                if row["status"] == "running":
                    self._finish_stop(connection, params)
                return fetch_one(connection, "SELECT * FROM market_data_repair_requests WHERE request_id=:id", params)
            if status == "waiting_for_sessions" and row["status"] != "running":
                raise MarketAutomationConflict("data repair is not running")
            return fetch_one(connection, """UPDATE market_data_repair_requests
                SET status=:status,repair_lease_until=NULL,completed_at=:completed,error_message=:error WHERE request_id=:id RETURNING *""",
                {**params, "status": status, "completed": None if status == "waiting_for_sessions" else _now(),
                 "error": error})

    def complete_data_repair(self, request_id: str, *, error: str | None = None,
                             expected_attempt=None, expected_generation=None) -> None:
        self._advance_repair(request_id, "failed" if error else "completed", error,
                             expected_attempt=expected_attempt, expected_generation=expected_generation)

    def defer_data_repair(self, request_id: object, *, expected_generation: int) -> dict[str, object]:
        row = self._advance_repair(str(request_id), "waiting_for_sessions", None,
                                   expected_generation=expected_generation)
        if not row:
            raise MarketAutomationConflict("data repair is not running")
        return dict(row)

    def retry_data_repair(self, request_id: object) -> dict[str, object]:
        rows = self._execute("""UPDATE market_data_repair_requests
            SET status='queued',attempt=attempt+1,stop_requested=FALSE,claimed_at=NULL,completed_at=NULL,error_message=NULL
            WHERE request_id=:id AND status IN ('completed','failed') RETURNING *""",
            {"id": str(request_id)})
        if not rows:
            raise MarketAutomationConflict("data repair is not retryable")
        return dict(rows[0])

    def retry_data_repair_if_terminal(
        self, request_id: object, *, terminal_revision: str, conversation_retry: bool = False, _connection=None,
    ) -> dict[str, object]:
        """Requeue one exact terminal receipt revision, rejecting stale/double retries."""

        with (self._transaction() if _connection is None else nullcontext(_connection)) as connection:
            if conversation_retry:
                original = fetch_one(connection, """SELECT requirement_json FROM market_data_repair_requests
                    WHERE request_id=:id""", {"id": str(request_id)})
                if original is None:
                    raise MarketAutomationNotFound("data repair request not found")
                capability = _research_repair_capability(original["requirement_json"])
                policy = self._research_sync_policy(connection, capability, lock=True)
                self._require_research_sync_admission(connection, capability, policy, new_repair=True)
            record = fetch_one(connection, """SELECT * FROM market_data_repair_requests
                WHERE request_id=:id FOR UPDATE""", {"id": str(request_id)})
            if record is None:
                raise MarketAutomationNotFound("data repair request not found")
            current_revision = data_repair_terminal_revision(record)
            if current_revision is None or not secrets.compare_digest(current_revision, terminal_revision):
                raise MarketAutomationConflict("data repair terminal receipt is stale or not retryable")
            if conversation_retry and conversation_repair_retry_revision(record) is None:
                raise MarketAutomationConflict("该范围的自助重试尚未开放或已用完。")
            evidence = record.get("self_service_retry_evidence")
            if conversation_retry:
                evidence = {
                    "revision": current_revision, "completed_at": record["completed_at"],
                    "error": record.get("error_message"), "retried_at": _now(),
                }
            updated = fetch_one(connection, """UPDATE market_data_repair_requests
                SET status='queued',attempt=attempt+1,stop_requested=FALSE,claimed_at=NULL,completed_at=NULL,error_message=NULL,
                    requested_by=:actor,self_service_retry_evidence=:retry_evidence
                WHERE request_id=:id AND requirement_sha256=:sha AND status=:status
                  AND completed_at=:completed_at AND error_message IS NOT DISTINCT FROM :error
                RETURNING *""", {
                    "id": record["request_id"], "sha": record["requirement_sha256"],
                    "status": record["status"], "completed_at": record["completed_at"],
                    "error": record.get("error_message"), "retry_evidence": evidence,
                    "actor": CONVERSATION_REPAIR_ACTOR if conversation_retry else record["requested_by"],
                })
            if updated is None:
                raise MarketAutomationConflict("data repair terminal receipt is stale or not retryable")
            return dict(updated)

    def reconcile_data_repairs(self, readiness_store: MarketReadinessStore) -> dict[str, int]:
        outcomes = {"completed": 0, "failed": 0}
        rows = self._execute("""SELECT * FROM market_data_repair_requests
            WHERE status='waiting_for_sessions' ORDER BY created_at LIMIT 32""")
        for row in rows:
            try:
                assessment = readiness_store.assess(dict(row["requirement_json"]))
                if assessment.get("state") == "ready":
                    self.complete_data_repair(str(row["request_id"]), expected_attempt=row["attempt"])
                    outcomes["completed"] += 1
                    continue
                counts = self.session_job_counts(list(assessment.get("missing_trade_dates", [])))
                if counts["queued"] + counts["running"]:
                    continue
                error = "session_repair_failed" if counts["failed"] else "readiness_not_satisfied"
                self.complete_data_repair(str(row["request_id"]), expected_attempt=row["attempt"], error=error)
                outcomes["failed"] += 1
            except Exception:
                self.complete_data_repair(
                    str(row["request_id"]), expected_attempt=row["attempt"], error="readiness_assessment_failed",
                )
                outcomes["failed"] += 1
        return outcomes

    def get_data_repairs(self, request_ids: list[str]) -> list[dict[str, object]]:
        """Return bounded repair coordinator state for a BYQ-owned facade."""
        ids = sorted({str(value) for value in request_ids if str(value)})
        if not ids or len(ids) > 16:
            raise ValueError("data repair request ids must contain between 1 and 16 entries")
        return [dict(row) for row in self._execute(
            """SELECT request_id,status,error_message,created_at,claimed_at,completed_at
               FROM market_data_repair_requests
               WHERE request_id IN (SELECT jsonb_array_elements_text(:ids))
               ORDER BY created_at,request_id""",
            {"ids": ids},
        )]

    def session_job_counts(self, trade_dates: list[str]) -> dict[str, int]:
        """Summarize trusted per-session work without exposing worker payloads."""
        dates = sorted({str(value) for value in trade_dates if str(value)})
        if not dates:
            return {"queued": 0, "running": 0, "completed": 0, "failed": 0}
        if len(dates) > 1_300:
            raise ValueError("data demand exceeds session progress bounds")
        rows = self._execute(
            """SELECT status,COUNT(*)::integer AS count FROM market_session_sync_jobs
               WHERE trade_date IN (SELECT jsonb_array_elements_text(:dates))
               GROUP BY status""",
            {"dates": dates},
        )
        counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0}
        for row in rows:
            status = str(row["status"])
            if status in counts:
                counts[status] = int(row["count"])
        return counts

    def claim_next_job(
        self, *, worker_id: str, now: datetime | None = None,
    ) -> dict[str, object] | None:
        claimed_at = now or datetime.now(timezone.utc)
        if claimed_at.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        local = claimed_at.astimezone(ZoneInfo("Asia/Shanghai"))
        config = self.get_config()
        eligible_date = local.date()
        if local.strftime("%H:%M") < str(config["schedule_time"]):
            eligible_date -= timedelta(days=1)
        eligible_through = eligible_date.strftime("%Y%m%d")
        lease = claimed_at + timedelta(seconds=LEASE_SECONDS)
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                """SELECT * FROM market_session_sync_jobs
                   WHERE status = 'queued'
                     AND (next_attempt_at IS NULL OR next_attempt_at <= :now)
                     AND trade_date <= :eligible_through
                   ORDER BY trade_date, created_at
                   FOR UPDATE SKIP LOCKED LIMIT 1""",
                {"now": claimed_at.isoformat(), "eligible_through": eligible_through},
            )
            if row is None:
                return None
            execute(
                connection,
                """UPDATE market_session_sync_jobs SET status = 'running',
                   attempts = attempts + 1, started_at = COALESCE(started_at, :now),
                   lease_until = :lease, error_code = NULL, error_message = NULL,
                   updated_at = :now WHERE job_id = :job_id""",
                {"job_id": row["job_id"], "now": claimed_at.isoformat(), "lease": lease.isoformat()},
            )
        self.heartbeat(worker_id, last_job_id=str(row["job_id"]))
        return self.get_job(row["job_id"])

    def execute_job(
        self,
        job: dict[str, object],
        *,
        provider: TushareProvider,
        market_store: MarketDataStore,
        readiness_store: MarketReadinessStore | None = None,
    ) -> dict[str, object]:
        trade_date = str(job["trade_date"])
        try:
            result = provider.fetch_daily(DailyRequest(trade_date=trade_date))
            rows = DataSyncStore._normalize_bars(
                None, result, start_date=trade_date, end_date=trade_date,
            )
            if not rows:
                raise ProviderProtocolError("provider returned no rows for an open trading session")
            daily_symbols = {str(row["symbol"]) for row in rows}
            limits = provider.fetch_price_limits(
                trade_date, symbols=daily_symbols,
            ) if readiness_store is not None else None
            suspensions = provider.fetch_suspensions(trade_date) if readiness_store is not None else None
            factors = provider.fetch_adjustment_factors(trade_date) if readiness_store is not None else None
            actions = provider.fetch_corporate_actions(trade_date) if readiness_store is not None else None
            daily_basic = provider.fetch_daily_basic(trade_date) if readiness_store is not None else None
            weights = provider.fetch_index_weights(
                CORE_BENCHMARK, f"{trade_date[:6]}01", trade_date,
            ) if readiness_store is not None else None
            if readiness_store is not None:
                _sync_missing_index_daily(
                    CORE_BENCHMARK, trade_date, trade_date, provider=provider, readiness_store=readiness_store,
                )
            dataset_sha = _hash([
                {key: row[key] for key in sorted(row) if key != "provenance"}
                for row in rows
            ])
            report = market_store.import_bars(
                rows, conflict_policy=KEEP_NEW, replace_non_authoritative=True,
            )
            completeness_state = "provider_snapshot_complete"
            if readiness_store is not None:
                assert all(item is not None for item in (
                    limits, suspensions, factors, actions, daily_basic, weights,
                ))
                readiness_store.import_session_status(
                    trade_date,
                    daily_symbols=daily_symbols,
                    limits=list(limits.limits),
                    suspensions=list(suspensions.suspensions),
                    provenance={
                        "daily": result.provenance.as_dict(),
                        "price_limits": limits.provenance.as_dict(),
                        "suspensions": suspensions.provenance.as_dict(),
                    },
                )
                readiness_store.import_session_supplements(
                    trade_date,
                    factors=list(factors.factors), actions=list(actions.actions),
                    provenance={
                        "adjustment_factors": factors.provenance.as_dict(),
                        "corporate_actions": actions.provenance.as_dict(),
                    },
                )
                readiness_store.import_daily_basic(
                    trade_date, list(daily_basic.rows), daily_basic.provenance.as_dict(),
                )
                readiness_store.import_index_weights(
                    CORE_BENCHMARK, trade_date[:6], list(weights.weights), weights.provenance.as_dict(),
                )
                completeness_state = "provider_snapshot_with_declared_inputs_complete"
            now = _now()
            with self._transaction() as connection:
                execute(
                    connection,
                    """INSERT INTO market_session_completeness
                       (trade_date, state, row_count, dataset_sha256,
                        request_fingerprint, verified_at, job_id)
                       VALUES (:trade_date, :state, :row_count,
                               :dataset_sha, :fingerprint, :now, :job_id)
                       ON CONFLICT (trade_date) DO UPDATE SET
                         state = excluded.state, row_count = excluded.row_count,
                         dataset_sha256 = excluded.dataset_sha256,
                         request_fingerprint = excluded.request_fingerprint,
                         verified_at = excluded.verified_at, job_id = excluded.job_id""",
                    {
                        "trade_date": trade_date,
                        "state": completeness_state,
                        "row_count": len(rows),
                        "dataset_sha": dataset_sha,
                        "fingerprint": result.provenance.request_fingerprint,
                        "now": now,
                        "job_id": job["job_id"],
                    },
                )
                execute(
                    connection,
                    """UPDATE market_session_sync_jobs SET status = 'completed',
                       rows_received = :received, rows_inserted = :inserted,
                       rows_kept = :kept, dataset_sha256 = :dataset_sha,
                       lease_until = NULL, next_attempt_at = NULL,
                       completed_at = :now, updated_at = :now
                       WHERE job_id = :job_id""",
                    {
                        "job_id": job["job_id"],
                        "received": len(rows),
                        "inserted": int(report["inserted"]),
                        "kept": int(report["kept"]),
                        "dataset_sha": dataset_sha,
                        "now": now,
                    },
                )
            return self.get_job(job["job_id"])
        except (ProviderError, ValueError, SQLAlchemyError) as error:
            return self.fail_job(job["job_id"], error)

    def fail_job(self, job_id: object, error: Exception) -> dict[str, object]:
        code, message = _safe_provider_error(error)
        with self._transaction() as connection:
            row = fetch_one(
                connection,
                "SELECT * FROM market_session_sync_jobs WHERE job_id = :job_id FOR UPDATE",
                {"job_id": str(job_id)},
            )
            if row is None:
                raise MarketAutomationNotFound("market session sync job not found")
            attempts = int(row["attempts"])
            terminal = attempts >= int(row["max_attempts"])
            now = datetime.now(timezone.utc)
            next_attempt = None if terminal else now + timedelta(minutes=5 * (3 ** max(0, attempts - 1)))
            execute(
                connection,
                """UPDATE market_session_sync_jobs SET status = :status,
                   next_attempt_at = :next_attempt, lease_until = NULL,
                   error_code = :code, error_message = :message,
                   completed_at = :completed_at, updated_at = :now
                   WHERE job_id = :job_id""",
                {
                    "job_id": str(job_id),
                    "status": "failed" if terminal else "queued",
                    "next_attempt": None if next_attempt is None else next_attempt.isoformat(),
                    "code": code,
                    "message": message,
                    "completed_at": now.isoformat() if terminal else None,
                    "now": now.isoformat(),
                },
            )
        return self.get_job(job_id)

    def recover_stale_jobs(self) -> int:
        rows = self._execute(
            """UPDATE market_session_sync_jobs SET status = 'queued', lease_until = NULL,
               next_attempt_at = now(), error_code = 'stale_lease_recovered',
               error_message = 'worker lease expired; job recovered', updated_at = now()
               WHERE status = 'running' AND lease_until < now()
            RETURNING job_id""",
        )
        return len(rows) + self.recover_expired_repairs()

    def recover_expired_repairs(self) -> int:
        # NULL means an interrupted pre-lease execution on first upgrade.
        with self._transaction() as connection:
            repairs = execute(connection, """SELECT request_id,attempt,stop_requested FROM market_data_repair_requests
                WHERE status='running' AND (repair_lease_until IS NULL OR repair_lease_until<=clock_timestamp())
                ORDER BY claimed_at LIMIT 64 FOR UPDATE SKIP LOCKED""")
            for repair in repairs:
                if repair["stop_requested"]:
                    self._finish_stop(connection, {"id": repair["request_id"], "attempt": repair["attempt"]})
                else:
                    execute(connection, """UPDATE market_data_repair_requests
                        SET status='queued',claimed_at=NULL,repair_lease_until=NULL,error_message=NULL
                        WHERE request_id=:id""", {"id": repair["request_id"]})
        return len(repairs)

    def heartbeat(
        self,
        worker_id: str,
        *,
        scheduler_checked: bool = False,
        calendar_refreshed: bool = False,
        last_job_id: str | None = None,
        scheduled_date: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = _now()
        self._execute(
            """INSERT INTO market_sync_worker_state
               (worker_id, heartbeat_at, last_scheduler_check_at,
                last_calendar_refresh_at, last_job_id, last_scheduled_date,
                last_error, updated_at)
               VALUES (:worker_id, :now, :scheduler_at, :calendar_at,
                       :last_job_id, :scheduled_date, :last_error, :now)
               ON CONFLICT (worker_id) DO UPDATE SET
                 heartbeat_at = excluded.heartbeat_at,
                 last_scheduler_check_at = COALESCE(excluded.last_scheduler_check_at,
                                                    market_sync_worker_state.last_scheduler_check_at),
                 last_calendar_refresh_at = COALESCE(excluded.last_calendar_refresh_at,
                                                     market_sync_worker_state.last_calendar_refresh_at),
                 last_job_id = COALESCE(excluded.last_job_id,
                                        market_sync_worker_state.last_job_id),
                 last_scheduled_date = COALESCE(:scheduled_date,
                                                market_sync_worker_state.last_scheduled_date),
                 last_error = excluded.last_error,
                 updated_at = excluded.updated_at""",
            {
                "worker_id": worker_id,
                "now": now,
                "scheduler_at": now if scheduler_checked else None,
                "calendar_at": now if calendar_refreshed else None,
                "last_job_id": last_job_id,
                "scheduled_date": scheduled_date,
                "last_error": last_error,
            },
        )

    def get_job(self, job_id: object) -> dict[str, object]:
        row = self._fetch_one(
            "SELECT * FROM market_session_sync_jobs WHERE job_id = :job_id",
            {"job_id": str(job_id)},
        )
        if row is None:
            raise MarketAutomationNotFound("market session sync job not found")
        return self._public_job(row)

    def list_jobs(self, *, limit: int = 30) -> list[dict[str, object]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        return [self._public_job(row) for row in self._execute(
            """SELECT * FROM market_session_sync_jobs
               ORDER BY trade_date DESC, created_at DESC LIMIT :limit""",
            {"limit": limit},
        )]

    def status(self) -> dict[str, object]:
        config = self.get_config()
        latest_open = self._fetch_one(
            "SELECT MAX(trade_date) AS trade_date FROM market_trading_sessions WHERE is_open = TRUE",
        ) or {}
        latest_complete = self._fetch_one(
            """SELECT trade_date, row_count, dataset_sha256, verified_at
               FROM market_session_completeness
               WHERE state IN ('provider_snapshot_complete', 'provider_snapshot_with_status_complete',
                               'provider_snapshot_with_research_complete',
                               'provider_snapshot_with_declared_inputs_complete')
               ORDER BY trade_date DESC LIMIT 1""",
        )
        worker = self._fetch_one(
            "SELECT * FROM market_sync_worker_state ORDER BY heartbeat_at DESC LIMIT 1",
        )
        healthy = False
        if worker is not None:
            heartbeat = datetime.fromisoformat(str(worker["heartbeat_at"]))
            if heartbeat.tzinfo is None:
                heartbeat = heartbeat.replace(tzinfo=timezone.utc)
            healthy = datetime.now(timezone.utc) - heartbeat.astimezone(timezone.utc) <= timedelta(minutes=2)
        local = _local_now()
        next_run = datetime.combine(
            local.date(),
            datetime.strptime(str(config["schedule_time"]), "%H:%M").time(),
            tzinfo=ZoneInfo(TIMEZONE),
        )
        if next_run <= local:
            next_run += timedelta(days=1)
        return {
            "schema_version": "market-sync-automation.v1",
            "config": config,
            "worker": {
                "healthy": healthy,
                "heartbeat_at": None if worker is None else worker["heartbeat_at"],
                "last_scheduler_check_at": None if worker is None else worker["last_scheduler_check_at"],
                "last_calendar_refresh_at": None if worker is None else worker["last_calendar_refresh_at"],
                "last_job_id": None if worker is None else worker["last_job_id"],
                "last_scheduled_date": None if worker is None else worker["last_scheduled_date"],
                "last_error": None if worker is None else worker["last_error"],
            },
            "latest_calendar_open_date": latest_open.get("trade_date"),
            "latest_complete_session": latest_complete,
            "next_run_at": next_run.isoformat(),
            "jobs": self.list_jobs(limit=30),
            "run_requests": [self._public_run_request(row) for row in self._execute(
                """SELECT * FROM market_sync_run_requests
                   ORDER BY created_at DESC LIMIT 10""",
            )],
            "index_catalog_sync_runs": self._execute(
                """SELECT run_id,requested_as_of,status,result_json,requested_by,created_at,completed_at
                   FROM market_index_catalog_sync_runs ORDER BY created_at DESC LIMIT 10""",
            ),
        }

    def market_session_context(self, *, now: datetime | None = None) -> dict[str, object]:
        """Project today's verified SSE session and latest durable data cutoff.

        This is deliberately narrower than the administrator automation status:
        Agent research receives no worker, job, configuration, error, or content-
        hash details and this read never calls a Provider.
        """

        local = _local_now(now)
        current_date = local.strftime("%Y%m%d")
        current_session = self._fetch_one(
            """SELECT trade_date, is_open, previous_open_date, retrieved_at
               FROM market_trading_sessions WHERE trade_date = :trade_date""",
            {"trade_date": current_date},
        )
        latest_calendar = self._fetch_one(
            """SELECT trade_date FROM market_trading_sessions
               WHERE trade_date <= :trade_date ORDER BY trade_date DESC LIMIT 1""",
            {"trade_date": current_date},
        )
        latest_complete = self._fetch_one(
            """SELECT trade_date, row_count, verified_at
               FROM market_session_completeness
               WHERE trade_date <= :trade_date
                 AND state IN ('provider_snapshot_complete',
                               'provider_snapshot_with_status_complete',
                               'provider_snapshot_with_research_complete',
                               'provider_snapshot_with_declared_inputs_complete')
               ORDER BY trade_date DESC LIMIT 1""",
            {"trade_date": current_date},
        )
        session_state = (
            "unknown" if current_session is None
            else "open" if bool(current_session["is_open"])
            else "closed"
        )
        # SSE's scheduled opening call auction begins at 09:15 local time.
        pre_open = None if current_session is None else (
            session_state == "open" and (local.hour, local.minute) < (9, 15)
        )
        return {
            "schema_version": "market-session-context.v1",
            "exchange": "SSE",
            "timezone": TIMEZONE,
            "evaluated_at": local.isoformat(),
            "current_date": current_date,
            "current_session": {
                "state": session_state,
                "pre_open": pre_open,
                "calendar_verified": current_session is not None,
                "previous_open_date": (
                    None if current_session is None else current_session["previous_open_date"]
                ),
                "calendar_retrieved_at": (
                    None
                    if current_session is None
                    else _iso_timestamp(current_session["retrieved_at"])
                ),
            },
            "calendar_through_date": (
                None if latest_calendar is None else latest_calendar["trade_date"]
            ),
            "latest_complete_session": (
                None
                if latest_complete is None
                else {
                    "trade_date": latest_complete["trade_date"],
                    "row_count": int(latest_complete["row_count"]),
                    "verified_at": _iso_timestamp(latest_complete["verified_at"]),
                }
            ),
            "source": "persisted_byq",
            "live_provider_called": False,
        }

    @staticmethod
    def _public_config(row: dict[str, object]) -> dict[str, object]:
        return {
            "enabled": bool(row["enabled"]),
            "schedule_time": row["schedule_time"],
            "timezone": TIMEZONE,
            "catchup_days": int(row["catchup_days"]),
            "security_master_enabled": bool(row["security_master_enabled"]),
            "datasets": ["trade_calendar", "stock_daily", "trading_status", "price_limits",
                         "adjustment_factors", "corporate_actions", "daily_basic",
                         "index_daily", "index_weights", "declared_financial_indicators"],
            "version": int(row["version"]),
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _public_job(row: dict[str, object]) -> dict[str, object]:
        return {
            key: row.get(key)
            for key in (
                "job_id", "trade_date", "status", "attempts", "max_attempts",
                "rows_received", "rows_inserted", "rows_kept", "dataset_sha256",
                "error_code", "error_message", "scheduled_by", "created_at",
                "started_at", "next_attempt_at", "completed_at", "updated_at",
            )
        }

    @staticmethod
    def _public_run_request(row: dict[str, object]) -> dict[str, object]:
        return {
            key: row.get(key)
            for key in (
                "request_id", "status", "requested_by", "created_at", "claimed_at",
                "completed_at", "result_json", "error_message",
            )
        }


def sync_session_supplements(
    trade_dates: list[str], *, provider: TushareProvider,
    readiness_store: MarketReadinessStore,
) -> dict[str, int]:
    """Repair factor/action evidence without redownloading validated daily bars."""
    dates = sorted({str(value) for value in trade_dates if str(value)})
    if len(dates) > 250:
        raise ValueError("session supplement repair exceeds 250 trading sessions")
    counts = {"sessions": 0, "factors": 0, "corporate_actions": 0}
    for trade_date in dates:
        factors = provider.fetch_adjustment_factors(trade_date)
        actions = provider.fetch_corporate_actions(trade_date)
        result = readiness_store.import_session_supplements(
            trade_date,
            factors=list(factors.factors),
            actions=list(actions.actions),
            provenance={
                "adjustment_factors": factors.provenance.as_dict(),
                "corporate_actions": actions.provenance.as_dict(),
            },
        )
        counts["sessions"] += 1
        counts["factors"] += int(result["factor_count"])
        counts["corporate_actions"] += int(result["corporate_action_count"])
    return counts


def _sync_missing_index_daily(
    index_symbol: str, first: str, last: str, *, provider: TushareProvider,
    readiness_store: MarketReadinessStore,
) -> int:
    imported = 0
    # Serialize the cache check, provider request and import per index.
    with readiness_store._transaction() as connection:
        execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                {"key": f"market-index-daily-sync.v1:{index_symbol}"})
        missing_ranges = readiness_store.index_daily_missing_ranges(
            index_symbol, first, last, max_days=401, _connection=connection,
        )
        for missing_range in missing_ranges:
            result = provider.fetch_index_daily(
                index_symbol, missing_range["start_date"], missing_range["end_date"],
            )
            imported += readiness_store.import_index_daily(
                index_symbol, list(result.bars), result.provenance.as_dict(),
                _connection=connection, preserve_existing=True,
            )
        from .research_progress import guard_current
        guard_current(connection)
    return imported


def _sync_index_valuation_requirement(
    requirement: dict[str, object], *, provider: TushareProvider,
    readiness_store: MarketReadinessStore,
) -> int:
    """Serialize cache check, bounded Tushare fetch and verified import per index."""
    from .index_valuation import validate_index_valuation_requirement

    frozen = validate_index_valuation_requirement(requirement)
    indicator_store = readiness_store.index_indicators
    imported = 0
    symbol = str(frozen["symbols"][0])
    with indicator_store._transaction() as connection:
        execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                {"key": f"market-index-valuation-sync.v1:{symbol}"})
        assessment = indicator_store.history_assess(frozen, connection=connection)
        if assessment["state"] in {"ready", "no_sessions", "not_published"} or not assessment["calendar_complete"]:
            return 0
        missing_dates = list(assessment["missing_trade_dates"])
        if not missing_dates:
            return 0
        repair_plan = assessment.get("repair_plan")
        open_dates = repair_plan.get("session_dates") if isinstance(repair_plan, dict) else None
        if not isinstance(open_dates, list) or any(not isinstance(value, str) for value in open_dates):
            raise ValueError("verified index valuation session dates are unavailable")
        missing_set = set(missing_dates)
        if not missing_set.issubset(set(open_dates)):
            raise ProviderProtocolError("index valuation gaps do not match the verified trading calendar")

        missing_runs: list[list[str]] = []
        current_run: list[str] = []
        for trade_date in open_dates:
            if trade_date in missing_set:
                current_run.append(trade_date)
            elif current_run:
                missing_runs.append(current_run)
                current_run = []
        if current_run:
            missing_runs.append(current_run)

        ranges = [
            date_range
            for run in missing_runs
            for date_range in readiness_store._bounded_missing_ranges(run, max_days=401)
        ]
        for date_range in ranges:
            chunk_start_text = date_range["start_date"]
            chunk_end_text = date_range["end_date"]
            requested_dates = {
                value for value in missing_dates if chunk_start_text <= value <= chunk_end_text
            }
            null_fields = " OR ".join(f"{field} IS NULL" for field in frozen["fields"])
            existing_gaps = execute(connection, f"""SELECT trade_date
                FROM market_index_daily_basic
                WHERE index_symbol=:symbol AND trade_date BETWEEN :start AND :end
                  AND ({null_fields})""", {
                    "symbol": symbol, "start": chunk_start_text, "end": chunk_end_text,
                })
            existing_gap_dates = {str(row["trade_date"]) for row in existing_gaps}
            result = provider.fetch_index_daily_basic(IndexDailyBasicRequest(
                ts_code=symbol, start_date=chunk_start_text, end_date=chunk_end_text,
            ))
            provider_rows = list(result.rows)
            if any(
                str(getattr(row, "ts_code", "")).strip().upper() != symbol
                or not chunk_start_text <= str(getattr(row, "trade_date", "")) <= chunk_end_text
                or str(getattr(row, "trade_date", "")) not in requested_dates
                for row in provider_rows
            ):
                raise ProviderProtocolError("provider returned index valuation data outside the request")
            provenance = result.provenance.as_dict()
            imported_report = indicator_store.import_rows(
                symbol, provider_rows, provenance=provenance, _connection=connection,
            )
            existing_gap_rows = [
                row for row in provider_rows
                if str(getattr(row, "trade_date", "")) in existing_gap_dates
            ]
            fill_report = {"filled": 0}
            if existing_gap_rows:
                fill_report = indicator_store.fill_missing_fields(
                    symbol, existing_gap_rows, provenance=provenance,
                    fields=list(frozen["fields"]), _connection=connection,
                )
            imported += int(imported_report["inserted"]) + int(fill_report["filled"])
    return imported


def sync_declared_inputs(
    requirement: dict[str, object], *, provider: TushareProvider,
    readiness_store: MarketReadinessStore,
) -> dict[str, int]:
    """Fill only the bounded optional inputs frozen by a strategy version."""
    if requirement.get("kind") == "index_valuation":
        from .index_valuation import validate_index_valuation_requirement

        frozen = validate_index_valuation_requirement(requirement)
        return {"index_valuation": _sync_index_valuation_requirement(
            frozen, provider=provider, readiness_store=readiness_store,
        )}
    if requirement.get("kind") == "index_history":
        from .index_history import validate_index_history_requirement
        frozen = validate_index_history_requirement(requirement)
        count = sum(
            _sync_missing_index_daily(
                str(symbol), str(frozen["start_date"]), str(frozen["end_date"]),
                provider=provider, readiness_store=readiness_store,
            )
            for symbol in frozen["symbols"]
        )
        return {"index_history": count}
    declared = requirement.get("declared", {})
    if not isinstance(declared, dict):
        raise ValueError("declared data requirement is invalid")
    counts = {"benchmark": 0, "index_weights": 0, "daily_basic": 0, "financial": 0, "index_valuation": 0}
    benchmark_symbol = declared.get("benchmark")
    if benchmark_symbol:
        counts["benchmark"] += _sync_missing_index_daily(
            str(benchmark_symbol), str(requirement["start_date"]), str(requirement["end_date"]),
            provider=provider, readiness_store=readiness_store,
        )
    index_universe = declared.get("index_universe")
    if index_universe:
        for period in list(requirement.get("index_weight_periods", [])):
            if readiness_store.has_verified_index_month(str(index_universe), str(period)):
                continue
            year, month = int(str(period)[:4]), int(str(period)[4:6])
            start = f"{period}01"
            end = f"{period}{monthrange(year, month)[1]:02d}"
            result = provider.fetch_index_weights(str(index_universe), start, end)
            counts["index_weights"] += readiness_store.import_index_weights(
                str(index_universe), str(period), list(result.weights), result.provenance.as_dict(),
            )
    raw_index_valuation = declared.get("index_valuation")
    if raw_index_valuation is not None:
        from .index_valuation import build_index_valuation_requirement

        if not isinstance(raw_index_valuation, dict):
            raise ValueError("declared index_valuation is invalid")
        valuation_symbol = raw_index_valuation.get("index_symbol")
        valuation_fields = raw_index_valuation.get("fields")
        if not isinstance(valuation_symbol, str) or not isinstance(valuation_fields, list):
            raise ValueError("declared index_valuation requires index_symbol and fields")
        valuation_requirement = build_index_valuation_requirement(
            [valuation_symbol], requirement.get("start_date"), requirement.get("end_date"),
            valuation_fields,
        )
        counts["index_valuation"] += _sync_index_valuation_requirement(
            valuation_requirement, provider=provider, readiness_store=readiness_store,
        )
    if declared.get("daily_basic"):
        sessions = readiness_store._execute(
            """SELECT trade_date FROM market_trading_sessions
               WHERE is_open=TRUE AND trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"start": requirement["start_date"], "end": requirement["end_date"]},
        )
        for row in sessions:
            trade_date = str(row["trade_date"])
            if readiness_store._fetch_one(
                "SELECT trade_date FROM market_daily_basic_completeness WHERE trade_date=:date",
                {"date": trade_date},
            ) is not None:
                continue
            result = provider.fetch_daily_basic(trade_date)
            counts["daily_basic"] += readiness_store.import_daily_basic(
                trade_date, list(result.rows), result.provenance.as_dict(),
            )
    if declared.get("fundamentals"):
        report_start = str(requirement["financial_report_start_date"])
        report_end = str(requirement["financial_report_end_date"])
        for symbol in list(requirement["symbols"]):
            if readiness_store._fetch_one(
                """SELECT symbol FROM market_financial_indicator_completeness
                   WHERE symbol=:symbol AND report_start_date=:start AND report_end_date=:end""",
                {"symbol": symbol, "start": report_start, "end": report_end},
            ) is not None:
                continue
            result = provider.fetch_financial_indicators(str(symbol), report_start, report_end)
            counts["financial"] += readiness_store.import_financial_indicators(
                str(symbol), report_start, report_end, list(result.rows), result.provenance.as_dict(),
            )
    return counts


def sync_supported_index_catalog(
    as_of_date: str, *, provider: TushareProvider, readiness_store: MarketReadinessStore,
) -> dict[str, object]:
    """Refresh the closed canonical index set without widening Provider access."""
    end = datetime.strptime(str(as_of_date), "%Y%m%d")
    start = end - timedelta(days=INDEX_WEIGHT_LOOKBACK_DAYS)
    items: list[dict[str, object]] = []
    for definition in SUPPORTED_INDEXES:
        symbol = definition["index_symbol"]
        try:
            result = provider.fetch_index_weights(symbol, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
            by_period: dict[str, list[object]] = {}
            for weight in result.weights:
                by_period.setdefault(str(weight.trade_date)[:6], []).append(weight)
            imported = 0
            for period, weights in sorted(by_period.items()):
                imported += readiness_store.import_index_weights(
                    symbol, period, weights, result.provenance.as_dict(),
                )
            latest = readiness_store._fetch_one(
                """SELECT snapshot_date,member_count,content_sha256,verified_at
                   FROM market_index_weight_snapshots
                   WHERE index_symbol=:symbol AND status='verified' AND snapshot_date<=:date
                   ORDER BY snapshot_date DESC LIMIT 1""",
                {"symbol": symbol, "date": as_of_date},
            )
            items.append({
                "index_symbol": symbol,
                "name": definition["name"],
                "status": "ready" if latest is not None else "waiting_for_data",
                "rows_imported": imported,
                "latest_snapshot_date": None if latest is None else latest["snapshot_date"],
                "member_count": 0 if latest is None else int(latest["member_count"]),
            })
        except Exception as error:
            existing = readiness_store._fetch_one(
                """SELECT snapshot_date,member_count FROM market_index_weight_snapshots
                   WHERE index_symbol=:symbol AND status='verified' AND snapshot_date<=:date
                   ORDER BY snapshot_date DESC LIMIT 1""",
                {"symbol": symbol, "date": as_of_date},
            )
            items.append({
                "index_symbol": symbol,
                "name": definition["name"],
                "status": "stale" if existing is not None else "failed",
                "rows_imported": 0,
                "latest_snapshot_date": None if existing is None else existing["snapshot_date"],
                "member_count": 0 if existing is None else int(existing["member_count"]),
                "error_code": type(error).__name__,
            })
    ready = sum(item["status"] == "ready" for item in items)
    return {
        "schema_version": "index-catalogue-sync.v1",
        "requested_as_of": as_of_date,
        "status": "completed" if ready == len(items) else "partial" if ready else "failed",
        "ready_count": ready,
        "total": len(items),
        "items": items,
    }


def run_scheduler_cycle(
    store: MarketAutomationStore,
    *,
    provider_factory: Callable[[], TushareProvider],
    worker_id: str,
    now: datetime | None = None,
    force: bool = False,
    readiness_store: MarketReadinessStore | None = None,
) -> list[dict[str, object]]:
    local = _local_now(now)
    config = store.get_config()
    if not force and (not config["enabled"] or local.strftime("%H:%M") < config["schedule_time"]):
        store.heartbeat(worker_id, scheduler_checked=True)
        return []
    worker = store._fetch_one(
        "SELECT last_scheduled_date FROM market_sync_worker_state WHERE worker_id = :worker_id",
        {"worker_id": worker_id},
    )
    local_date = local.strftime("%Y%m%d")
    if not force and worker is not None and worker.get("last_scheduled_date") == local_date:
        store.heartbeat(worker_id, scheduler_checked=True)
        return []
    first = (local.date() - timedelta(days=int(config["catchup_days"]) - 1)).strftime("%Y%m%d")
    last = local.strftime("%Y%m%d")
    provider = provider_factory()
    store.refresh_calendar(provider, start_date=first, end_date=last)
    if readiness_store is not None:
        started = _now()
        index_result = sync_supported_index_catalog(
            local_date, provider=provider, readiness_store=readiness_store,
        )
        store._execute(
            """INSERT INTO market_index_catalog_sync_runs
               (run_id,requested_as_of,status,result_json,requested_by,created_at,completed_at)
               VALUES (:run,:date,:status,:result,:by,:created,:completed)""",
            {
                "run": f"index_catalog_sync_{uuid.uuid4().hex}",
                "date": local_date,
                "status": index_result["status"],
                "result": index_result,
                "by": "run-now" if force else "scheduler",
                "created": started,
                "completed": _now(),
            },
        )
    created = store.enqueue_due_sessions(now=local, force=force)
    store.heartbeat(
        worker_id,
        scheduler_checked=True,
        calendar_refreshed=True,
        scheduled_date=local_date,
    )
    return created
