"""Typed, lifecycle-aware market-input readiness contracts (ADR-0028)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from packages.contracts.bars_frame import AGGREGATE_ROW_LIMIT

from .data_provider import DAILY_BASIC_FIELDS, FINANCIAL_INDICATOR_FIELDS
from .db import PgStoreMixin, execute, fetch_one
from .index_catalog import INDEX_NAMES


SCHEMA_VERSION = "market-data-requirement.v3"
RESEARCH_SCHEMA_VERSION = "market-data-requirement.v2"
LEGACY_SCHEMA_VERSION = "market-data-requirement.v1"
REQUIRED_DATASETS = (
    "stock_daily", "trading_status", "price_limits", "adjustment_factors",
    "corporate_actions",
)
# ADR-0047: this bounds one independently assessable/retryable readiness
# partition, not an aggregate preparation. Aggregates are admitted only through
# ``build_partitioned_ready_input`` with ``AGGREGATE_ROW_LIMIT``.
MAX_REQUIRED_CELLS = 50_000
MAX_AGENT_RESEARCH_SYMBOLS = 20
_CANONICAL_A_SHARE = re.compile(r"^(?:[03]\d{5}\.SZ|6\d{5}\.SH)$")
_CANONICAL_INDEX_MEMBER = re.compile(r"^(?:[03]\d{5}\.SZ|6\d{5}\.SH|[48]\d{5}\.BJ)$")
_CANONICAL_INDEX_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SCOPED_ACTION_COLUMNS = (
    "symbol", "end_date", "ex_date", "announcement_date", "implementation_announcement_date",
    "record_date", "pay_date", "share_listing_date", "cash_dividend_per_share",
    "cash_dividend_gross", "share_ratio",
)


class MarketReadinessPersistenceError(RuntimeError):
    pass


class MarketReadinessVersionChanged(ValueError):
    """Frozen source inputs changed between readiness and signal materialization."""


def _research_date(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be YYYYMMDD")
    normalized = value.replace("-", "")
    try:
        parsed = datetime.strptime(normalized, "%Y%m%d")
    except ValueError as error:
        raise ValueError(f"{field} must be a valid YYYYMMDD date") from error
    if parsed.strftime("%Y%m%d") != normalized:
        raise ValueError(f"{field} must be a valid YYYYMMDD date")
    return normalized


def _research_symbols(values: object) -> list[str]:
    if not isinstance(values, list) or not values:
        raise ValueError("symbols must be a non-empty list")
    symbols = sorted({str(value).strip().upper() for value in values})
    if len(symbols) > MAX_AGENT_RESEARCH_SYMBOLS:
        raise ValueError(f"symbols exceeds {MAX_AGENT_RESEARCH_SYMBOLS} entries")
    if any(not _CANONICAL_A_SHARE.fullmatch(symbol) for symbol in symbols):
        raise ValueError("symbols must contain canonical A-share codes")
    return symbols


def _research_fields(values: object, allowed: tuple[str, ...], field: str) -> list[str]:
    if not isinstance(values, list) or not values:
        raise ValueError(f"{field} must be a non-empty list")
    if len(values) > 12 or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{field} must contain at most 12 supported fields")
    fields = list(dict.fromkeys(values))
    if any(value not in allowed for value in fields):
        raise ValueError(f"{field} contains an unsupported field")
    return fields


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _source_timestamp(value: object, field: str) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"{field} must include a timezone")
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    # These timestamps are embedded in JSON provenance covered by the source
    # row hash; validate them, but retain their source representation verbatim.
    return value


def _source_provenance(value: object, *, endpoint: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("scoped supplement provenance must be an object")
    if value.get("provider") != "tushare" or value.get("endpoint") != endpoint:
        raise ValueError("scoped supplement provider endpoint is invalid")
    fingerprint = value.get("request_fingerprint")
    if not isinstance(fingerprint, str) or not _SHA256.fullmatch(fingerprint):
        raise ValueError("scoped supplement request fingerprint is invalid")
    row_count = value.get("row_count")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or not 0 <= row_count <= 100_000:
        raise ValueError("scoped supplement provider row count is invalid")
    cache_hit = value.get("cache_hit")
    if not isinstance(cache_hit, bool):
        raise ValueError("scoped supplement cache provenance is invalid")
    return {
        "provider": "tushare", "endpoint": endpoint,
        "request_fingerprint": fingerprint,
        "retrieved_at": _source_timestamp(value.get("retrieved_at"), "provider retrieved_at"),
        "cache_hit": cache_hit, "row_count": row_count,
    }


def _verified_calendar_document(row: dict[str, object]) -> dict[str, object] | None:
    """Return a calendar row's canonical payload only when its source proof is intact."""
    document = {
        "trade_date": str(row.get("trade_date", "")),
        "is_open": row.get("is_open"),
        "previous_open_date": row.get("previous_open_date"),
        "exchange": str(row.get("exchange", "")),
    }
    if (
        len(document["trade_date"]) != 8
        or document["exchange"] != "SSE"
        or not isinstance(document["is_open"], bool)
        or row.get("data_source") != "tushare"
        or not isinstance(row.get("request_fingerprint"), str)
        or not _SHA256.fullmatch(str(row.get("request_fingerprint", "")))
    ):
        return None
    try:
        _source_timestamp(row.get("retrieved_at"), "calendar retrieved_at")
        datetime.strptime(document["trade_date"], "%Y%m%d")
        if document["previous_open_date"] is not None:
            previous = str(document["previous_open_date"])
            if len(previous) != 8 or datetime.strptime(previous, "%Y%m%d").strftime("%Y%m%d") != previous:
                return None
        if _hash(document) != str(row.get("content_sha256", "")):
            return None
    except (TypeError, ValueError):
        return None
    return document


def _verified_index_daily_document(row: dict[str, object]) -> dict[str, object] | None:
    """Return a Tushare index bar only when provenance and its persisted digest agree."""
    try:
        provenance = _source_provenance(row.get("provenance_json"), endpoint="index_daily")
        document = {
            "index_symbol": str(row["index_symbol"]),
            "trade_date": str(row["trade_date"]),
            "open": float(row["open"]), "high": float(row["high"]),
            "low": float(row["low"]), "close": float(row["close"]),
            "pre_close": None if row.get("pre_close") is None else float(row["pre_close"]),
            "volume": None if row.get("volume") is None else float(row["volume"]),
            "amount": None if row.get("amount") is None else float(row["amount"]),
            "data_source": str(row["data_source"]),
            "provenance": provenance,
        }
        if not _CANONICAL_INDEX_SYMBOL.fullmatch(document["index_symbol"]):
            return None
        if len(document["trade_date"]) != 8 or datetime.strptime(document["trade_date"], "%Y%m%d").strftime("%Y%m%d") != document["trade_date"]:
            return None
        if document["data_source"] != "tushare":
            return None
        if any(not math.isfinite(value) for key, value in document.items() if key in {"open", "high", "low", "close"}):
            return None
        if min(document["open"], document["high"], document["low"], document["close"]) <= 0:
            return None
        if document["low"] > min(document["open"], document["close"]) or document["high"] < max(document["open"], document["close"]):
            return None
        if _hash(document) != str(row.get("content_sha256", "")):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return document


def _normalized_source_completeness(value: object, *, trade_date: str) -> dict[str, object]:
    if not isinstance(value, dict) or str(value.get("trade_date", "")) != trade_date:
        raise ValueError("scoped source completeness date is invalid")
    if value.get("adjustment_complete") is not True or value.get("corporate_actions_complete") is not True:
        raise ValueError("scoped source completeness proof is not complete")
    factor_count = value.get("factor_row_count")
    action_count = value.get("corporate_action_row_count")
    if (isinstance(factor_count, bool) or not isinstance(factor_count, int) or factor_count < 0
        or isinstance(action_count, bool) or not isinstance(action_count, int) or action_count < 0):
        raise ValueError("scoped source completeness counts are invalid")
    content_sha256 = value.get("content_sha256")
    if not isinstance(content_sha256, str) or not _SHA256.fullmatch(content_sha256):
        raise ValueError("scoped source completeness hash is invalid")
    raw_provenance = value.get("provenance_json")
    if not isinstance(raw_provenance, dict):
        raise ValueError("scoped source completeness provenance is invalid")
    provenance = {
        "adjustment_factors": _source_provenance(
            raw_provenance.get("adjustment_factors"), endpoint="adj_factor",
        ),
        "corporate_actions": _source_provenance(
            raw_provenance.get("corporate_actions"), endpoint="dividend",
        ),
    }
    return {
        "trade_date": trade_date,
        "adjustment_complete": True,
        "corporate_actions_complete": True,
        "factor_row_count": factor_count,
        "corporate_action_row_count": action_count,
        # This is the original full-market source attestation. It cannot be
        # recomputed from a filtered one-symbol target import.
        "content_sha256": content_sha256,
        "provenance_json": provenance,
        "verified_at": _source_timestamp(value.get("verified_at"), "source verified_at"),
    }


def _factor_document(row: dict[str, object]) -> dict[str, object]:
    return {
        "symbol": str(row["symbol"]), "trade_date": str(row["trade_date"]),
        "adj_factor": float(row["adj_factor"]), "data_source": str(row["data_source"]),
        "provenance": row["provenance_json"],
    }


def _action_document(row: dict[str, object]) -> dict[str, object]:
    return {
        **{key: row[key] for key in _SCOPED_ACTION_COLUMNS},
        "cash_dividend_per_share": float(row["cash_dividend_per_share"]),
        "cash_dividend_gross": float(row["cash_dividend_gross"]),
        "share_ratio": float(row["share_ratio"]),
        "data_source": str(row["data_source"]),
        "provenance": row["provenance_json"],
    }


def _scoped_completeness_hash(
    *, symbol: str, trade_date: str, source_bundle_sha256: str,
    source_completeness: dict[str, object], factor_hashes: list[str], action_hashes: list[str],
) -> str:
    return _hash({
        "schema_version": "market-symbol-supplement-completeness.v1",
        "symbol": symbol, "trade_date": trade_date,
        "source_bundle_sha256": source_bundle_sha256,
        "source_completeness": source_completeness,
        "target_factor_hashes": sorted(factor_hashes),
        "target_action_hashes": sorted(action_hashes),
        "target_factor_row_count": len(factor_hashes),
        "target_action_row_count": len(action_hashes),
    })


class MarketReadinessStore(PgStoreMixin):
    SCHEMA_DDL = [
        """
        CREATE TABLE IF NOT EXISTS market_daily_status (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            is_suspended BOOLEAN NOT NULL,
            suspend_timing TEXT,
            pre_close DOUBLE PRECISION,
            up_limit DOUBLE PRECISION,
            down_limit DOUBLE PRECISION,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, trade_date)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_daily_status_date_idx
            ON market_daily_status(trade_date, symbol)
        """,
        """
        CREATE TABLE IF NOT EXISTS market_adjustment_factors (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            adj_factor DOUBLE PRECISION NOT NULL,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, trade_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_corporate_actions (
            symbol TEXT NOT NULL,
            end_date TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            announcement_date TEXT,
            implementation_announcement_date TEXT,
            record_date TEXT,
            pay_date TEXT,
            share_listing_date TEXT,
            cash_dividend_per_share DOUBLE PRECISION NOT NULL,
            cash_dividend_gross DOUBLE PRECISION NOT NULL,
            share_ratio DOUBLE PRECISION NOT NULL,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, end_date, ex_date)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_corporate_actions_date_idx
            ON market_corporate_actions(ex_date, symbol)
        """,
        """
        CREATE TABLE IF NOT EXISTS market_session_supplement_completeness (
            trade_date TEXT PRIMARY KEY,
            adjustment_complete BOOLEAN NOT NULL,
            corporate_actions_complete BOOLEAN NOT NULL,
            factor_row_count INTEGER NOT NULL,
            corporate_action_row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_symbol_supplement_completeness (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            adjustment_complete BOOLEAN NOT NULL,
            corporate_actions_complete BOOLEAN NOT NULL,
            factor_row_count INTEGER NOT NULL,
            corporate_action_row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            source_bundle_sha256 TEXT NOT NULL,
            source_completeness_json JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, trade_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_index_daily (
            index_symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open DOUBLE PRECISION NOT NULL,
            high DOUBLE PRECISION NOT NULL,
            low DOUBLE PRECISION NOT NULL,
            close DOUBLE PRECISION NOT NULL,
            pre_close DOUBLE PRECISION,
            volume DOUBLE PRECISION,
            amount DOUBLE PRECISION,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (index_symbol, trade_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_index_weights (
            index_symbol TEXT NOT NULL,
            constituent_symbol TEXT NOT NULL,
            snapshot_date TEXT NOT NULL,
            weight DOUBLE PRECISION NOT NULL,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (index_symbol, constituent_symbol, snapshot_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_index_weight_completeness (
            index_symbol TEXT NOT NULL,
            period TEXT NOT NULL,
            row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (index_symbol, period)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_index_weight_snapshots (
            index_symbol TEXT NOT NULL,
            snapshot_date TEXT NOT NULL,
            member_count INTEGER NOT NULL,
            weight_sum TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            status TEXT NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (index_symbol, snapshot_date)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS market_index_weight_snapshots_latest_idx
            ON market_index_weight_snapshots(index_symbol, snapshot_date DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS market_daily_basic (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            values_json JSONB NOT NULL,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, trade_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_daily_basic_completeness (
            trade_date TEXT PRIMARY KEY,
            row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_financial_indicators (
            symbol TEXT NOT NULL,
            end_date TEXT NOT NULL,
            announcement_date TEXT NOT NULL,
            effective_date TEXT NOT NULL,
            values_json JSONB NOT NULL,
            update_flag TEXT,
            data_source TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            content_sha256 TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, end_date, announcement_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS market_financial_indicator_completeness (
            symbol TEXT NOT NULL,
            report_start_date TEXT NOT NULL,
            report_end_date TEXT NOT NULL,
            row_count INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            provenance_json JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (symbol, report_start_date, report_end_date)
        )
        """,
    ]

    def __init__(
        self, database_url: str | None = None, *,
        fund_research_assessor: Callable[[dict[str, object]], dict[str, object]] | None = None,
        industry_research_assessor: Callable[[dict, dict], dict] | None = None,
        series_assessor: Callable[[dict, dict], dict] | None = None,
        macro_release_assessor: Callable[[dict, dict], dict] | None = None,
        fund_event_assessor: Callable[[dict, dict], dict] | None = None,
    ) -> None:
        from .index_indicators import IndexIndicatorStore

        try:
            super().__init__(database_url)
            self._backfill_index_snapshot_evidence()
            self.index_indicators = IndexIndicatorStore(self.database_url)
            self._fund_research_assessor = fund_research_assessor
            self._industry_research_assessor = industry_research_assessor
            self._series_assessor = series_assessor
            self._macro_release_assessor = macro_release_assessor
            self._fund_event_assessor = fund_event_assessor
        except SQLAlchemyError as error:
            raise MarketReadinessPersistenceError("market readiness storage is unavailable") from error

    def close(self) -> None:
        self.index_indicators.close()
        super().close()

    @staticmethod
    def _verified_index_snapshot(
        index_symbol: str, snapshot_date: str, rows: list[dict[str, object]], provenance: dict[str, object],
    ) -> dict[str, object]:
        if not rows:
            raise ValueError("index snapshot must contain members")
        normalized: list[dict[str, object]] = []
        total = Decimal("0")
        seen: set[str] = set()
        for row in sorted(rows, key=lambda item: str(item["constituent_symbol"])):
            symbol = str(row["constituent_symbol"])
            if not _CANONICAL_INDEX_MEMBER.fullmatch(symbol) or symbol in seen:
                raise ValueError("index snapshot contains invalid or duplicate members")
            seen.add(symbol)
            try:
                weight = Decimal(str(row["weight"]))
            except (InvalidOperation, ValueError) as error:
                raise ValueError("index snapshot weight is invalid") from error
            if not weight.is_finite() or weight <= 0 or weight > 100:
                raise ValueError("index snapshot weight is outside percent range")
            total += weight
            normalized.append({"symbol": symbol, "weight": format(weight.normalize(), "f")})
        if total < Decimal("99") or total > Decimal("101"):
            raise ValueError("index snapshot percent weights are incomplete")
        return {
            "index_symbol": index_symbol,
            "snapshot_date": snapshot_date,
            "member_count": len(normalized),
            "weight_sum": format(total.normalize(), "f"),
            "content_sha256": _hash(normalized),
            "provenance": provenance,
            "status": "verified",
        }

    def _backfill_index_snapshot_evidence(self) -> None:
        snapshots = self._execute(
            """SELECT DISTINCT w.index_symbol,w.snapshot_date,w.provenance_json
               FROM market_index_weights w
               JOIN market_index_weight_completeness c
                 ON c.index_symbol=w.index_symbol
                AND c.period=substring(w.snapshot_date,1,6) AND c.row_count>0
               LEFT JOIN market_index_weight_snapshots s
                 ON s.index_symbol=w.index_symbol AND s.snapshot_date=w.snapshot_date
               WHERE s.index_symbol IS NULL ORDER BY w.index_symbol,w.snapshot_date"""
        )
        for snapshot in snapshots:
            rows = self._execute(
                """SELECT constituent_symbol,weight FROM market_index_weights
                   WHERE index_symbol=:symbol AND snapshot_date=:date ORDER BY constituent_symbol""",
                {"symbol": snapshot["index_symbol"], "date": snapshot["snapshot_date"]},
            )
            try:
                evidence = self._verified_index_snapshot(
                    str(snapshot["index_symbol"]), str(snapshot["snapshot_date"]), rows,
                    dict(snapshot.get("provenance_json") or {}),
                )
            except ValueError:
                continue
            self._execute(
                """INSERT INTO market_index_weight_snapshots
                   (index_symbol,snapshot_date,member_count,weight_sum,content_sha256,
                    provenance_json,status,verified_at)
                   VALUES (:index_symbol,:snapshot_date,:member_count,:weight_sum,:content_sha256,
                           :provenance,:status,now()) ON CONFLICT DO NOTHING""",
                evidence,
            )

    @classmethod
    def from_env(cls) -> "MarketReadinessStore":
        return cls()

    @staticmethod
    def requirement(
        *, symbols: list[str], start_date: str, end_date: str,
        membership_fingerprint: str, security_master_snapshot_id: str,
        data_requirements: dict[str, object] | None = None,
    ) -> dict[str, object]:
        normalized = sorted({str(item).strip().upper() for item in symbols if str(item).strip()})
        if not normalized or len(normalized) > 2_000:
            raise ValueError("data requirement symbols must contain between 1 and 2000 entries")
        start, end = start_date.replace("-", ""), end_date.replace("-", "")
        try:
            if datetime.strptime(start, "%Y%m%d") > datetime.strptime(end, "%Y%m%d"):
                raise ValueError
        except ValueError as error:
            raise ValueError("data requirement date range is invalid") from error
        declared = data_requirements or {}
        if not isinstance(declared, dict):
            raise ValueError("data_requirements must be an object")
        document: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "symbols": normalized,
            "start_date": start,
            "end_date": end,
            "datasets": list(REQUIRED_DATASETS),
            "calendar": "SSE",
            "membership_fingerprint": membership_fingerprint,
            "security_master_snapshot_id": security_master_snapshot_id,
            "declared": declared,
        }
        if declared.get("index_universe"):
            cursor = datetime.strptime(start, "%Y%m%d").replace(day=1) - timedelta(days=1)
            final = datetime.strptime(end, "%Y%m%d").replace(day=1)
            periods: list[str] = []
            cursor = cursor.replace(day=1)
            while cursor <= final:
                periods.append(cursor.strftime("%Y%m"))
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            document["index_weight_periods"] = periods
        if declared.get("fundamentals"):
            document["financial_report_start_date"] = (
                datetime.strptime(start, "%Y%m%d") - timedelta(days=550)
            ).strftime("%Y%m%d")
            document["financial_report_end_date"] = end
        document["requirement_sha256"] = _hash(document)
        return document

    def import_session_status(
        self, trade_date: str, *, daily_symbols: set[str], limits: list[object],
        suspensions: list[object], provenance: dict[str, object],
    ) -> int:
        limit_map = {str(getattr(item, "ts_code")): item for item in limits}
        suspended = {
            str(getattr(item, "ts_code")): item
            for item in suspensions if str(getattr(item, "suspend_type")) == "S"
        }
        # A resume record is not a suspension. Daily/limit rows prove active trading;
        # S rows prove an intentional absence of a bar.
        symbols = sorted(set(daily_symbols) | set(limit_map) | set(suspended))
        with self._transaction() as connection:
            for symbol in symbols:
                limit = limit_map.get(symbol)
                suspension = suspended.get(symbol)
                row = {
                    "symbol": symbol, "trade_date": trade_date,
                    "is_suspended": suspension is not None,
                    "suspend_timing": getattr(suspension, "suspend_timing", None),
                    "pre_close": getattr(limit, "pre_close", None),
                    "up_limit": getattr(limit, "up_limit", None),
                    "down_limit": getattr(limit, "down_limit", None),
                    "data_source": "tushare", "provenance": provenance,
                }
                content_sha256 = _hash(row)
                execute(connection, """INSERT INTO market_daily_status
                    (symbol, trade_date, is_suspended, suspend_timing, pre_close,
                     up_limit, down_limit, data_source, provenance_json, content_sha256, updated_at)
                    VALUES (:symbol, :trade_date, :is_suspended, :suspend_timing, :pre_close,
                            :up_limit, :down_limit, :data_source, :provenance, :content_sha256, now())
                    ON CONFLICT (symbol, trade_date) DO UPDATE SET
                      is_suspended=excluded.is_suspended, suspend_timing=excluded.suspend_timing,
                      pre_close=excluded.pre_close, up_limit=excluded.up_limit,
                      down_limit=excluded.down_limit, data_source=excluded.data_source,
                      provenance_json=excluded.provenance_json,
                      content_sha256=excluded.content_sha256, updated_at=excluded.updated_at""",
                    {**row, "content_sha256": content_sha256},
                )
        return len(symbols)

    def import_session_supplements(
        self, trade_date: str, *, factors: list[object], actions: list[object],
        provenance: dict[str, object],
    ) -> dict[str, object]:
        factor_rows: list[dict[str, object]] = []
        action_rows: list[dict[str, object]] = []
        for item in factors:
            row = {
                "symbol": str(getattr(item, "ts_code")), "trade_date": trade_date,
                "adj_factor": float(getattr(item, "adj_factor")), "data_source": "tushare",
                "provenance": provenance.get("adjustment_factors", {}),
            }
            row["content_sha256"] = _hash(row)
            factor_rows.append(row)
        for item in actions:
            raw = dict(getattr(item, "as_dict")())
            row = {
                **raw, "data_source": "tushare",
                "provenance": provenance.get("corporate_actions", {}),
            }
            row["content_sha256"] = _hash(row)
            action_rows.append(row)
        identity = _hash({
            "trade_date": trade_date,
            "factors": [row["content_sha256"] for row in sorted(factor_rows, key=lambda item: str(item["symbol"]))],
            "actions": [row["content_sha256"] for row in sorted(action_rows, key=lambda item: (str(item["symbol"]), str(item["end_date"])))],
            "provenance": provenance,
        })
        with self._transaction() as connection:
            execute(connection, "DELETE FROM market_adjustment_factors WHERE trade_date=:trade_date",
                    {"trade_date": trade_date})
            execute(connection, "DELETE FROM market_corporate_actions WHERE ex_date=:trade_date",
                    {"trade_date": trade_date})
            for row in factor_rows:
                execute(connection, """INSERT INTO market_adjustment_factors
                    (symbol, trade_date, adj_factor, data_source, provenance_json, content_sha256, updated_at)
                    VALUES (:symbol, :trade_date, :adj_factor, :data_source, :provenance, :content_sha256, now())
                    ON CONFLICT (symbol, trade_date) DO UPDATE SET
                      adj_factor=excluded.adj_factor, data_source=excluded.data_source,
                      provenance_json=excluded.provenance_json,
                      content_sha256=excluded.content_sha256, updated_at=excluded.updated_at""", row)
            for row in action_rows:
                execute(connection, """INSERT INTO market_corporate_actions
                    (symbol, end_date, ex_date, announcement_date, implementation_announcement_date,
                     record_date, pay_date, share_listing_date, cash_dividend_per_share,
                     cash_dividend_gross, share_ratio, data_source, provenance_json,
                     content_sha256, updated_at)
                    VALUES (:symbol, :end_date, :ex_date, :announcement_date,
                            :implementation_announcement_date, :record_date, :pay_date,
                            :share_listing_date, :cash_dividend_per_share,
                            :cash_dividend_gross, :share_ratio, :data_source, :provenance,
                            :content_sha256, now())
                    ON CONFLICT (symbol, end_date, ex_date) DO UPDATE SET
                      announcement_date=excluded.announcement_date,
                      implementation_announcement_date=excluded.implementation_announcement_date,
                      record_date=excluded.record_date, pay_date=excluded.pay_date,
                      share_listing_date=excluded.share_listing_date,
                      cash_dividend_per_share=excluded.cash_dividend_per_share,
                      cash_dividend_gross=excluded.cash_dividend_gross,
                      share_ratio=excluded.share_ratio, data_source=excluded.data_source,
                      provenance_json=excluded.provenance_json,
                      content_sha256=excluded.content_sha256, updated_at=excluded.updated_at""", row)
            execute(connection, """INSERT INTO market_session_supplement_completeness
                (trade_date, adjustment_complete, corporate_actions_complete, factor_row_count,
                 corporate_action_row_count, content_sha256, provenance_json, verified_at)
                VALUES (:trade_date, TRUE, TRUE, :factor_count, :action_count, :identity, :provenance, now())
                ON CONFLICT (trade_date) DO UPDATE SET adjustment_complete=TRUE,
                  corporate_actions_complete=TRUE, factor_row_count=excluded.factor_row_count,
                  corporate_action_row_count=excluded.corporate_action_row_count,
                  content_sha256=excluded.content_sha256, provenance_json=excluded.provenance_json,
                  verified_at=excluded.verified_at""", {
                    "trade_date": trade_date, "factor_count": len(factor_rows),
                    "action_count": len(action_rows), "identity": identity, "provenance": provenance,
                })
            # A native full-session replacement supersedes any narrower
            # one-symbol attestation for this date. Keep the invalidation in
            # the same transaction as the rows and global completeness proof.
            execute(connection, """DELETE FROM market_symbol_supplement_completeness
                WHERE trade_date=:trade_date""", {"trade_date": trade_date})
        return {"factor_count": len(factor_rows), "corporate_action_count": len(action_rows),
                "content_sha256": identity}

    def import_scoped_market_supplements(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        factors: list[dict[str, object]],
        actions: list[dict[str, object]],
        source_completeness: list[dict[str, object]],
        source_bundle_sha256: str,
    ) -> dict[str, object]:
        """Import a validated single-symbol supplement slice without widening it.

        ``source_completeness`` carries the original full-market proof rows as
        provenance attestations. Its row counts and digest are never copied to
        the target full-market table; target counts and hashes are recomputed
        from the selected symbol's actual factors and actions.
        """
        normalized_symbol = str(symbol).strip().upper()
        if not _CANONICAL_A_SHARE.fullmatch(normalized_symbol):
            raise ValueError("scoped supplement symbol must be canonical")
        first, last = _research_date(start_date, "start_date"), _research_date(end_date, "end_date")
        if first > last:
            raise ValueError("scoped supplement date range is invalid")
        expected_days = (datetime.strptime(last, "%Y%m%d") - datetime.strptime(first, "%Y%m%d")).days + 1
        if expected_days > 401:
            raise ValueError("scoped supplement import exceeds 401 calendar days")
        if not isinstance(source_bundle_sha256, str) or not _SHA256.fullmatch(source_bundle_sha256):
            raise ValueError("source bundle SHA-256 is invalid")
        if not isinstance(factors, list) or not isinstance(actions, list):
            raise ValueError("scoped supplement rows must be lists")
        if len(factors) > expected_days or len(actions) > 10_000:
            raise ValueError("scoped supplement row count exceeds its bound")

        calendar_rows = self._execute("""SELECT trade_date,exchange,is_open,data_source,
                request_fingerprint,retrieved_at,content_sha256
            FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end
            ORDER BY trade_date""", {"start": first, "end": last})
        expected_calendar = [
            (datetime.strptime(first, "%Y%m%d") + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(expected_days)
        ]
        if [str(row["trade_date"]) for row in calendar_rows] != expected_calendar or any(
            row["exchange"] != "SSE" or row["data_source"] != "tushare"
            for row in calendar_rows
        ):
            raise ValueError("scoped supplement import requires a complete verified SSE calendar")
        open_dates = {
            str(row["trade_date"]) for row in calendar_rows if row["is_open"] is True
        }
        if not isinstance(source_completeness, list) or len(source_completeness) != len(open_dates):
            raise ValueError("scoped source completeness must cover every open session")
        normalized_proofs: dict[str, dict[str, object]] = {}
        for raw_proof in source_completeness:
            raw_date = raw_proof.get("trade_date") if isinstance(raw_proof, dict) else None
            proof_date = _research_date(raw_date, "source completeness trade_date")
            if proof_date not in open_dates or proof_date in normalized_proofs:
                raise ValueError("scoped source completeness date scope is invalid")
            normalized_proofs[proof_date] = _normalized_source_completeness(
                raw_proof, trade_date=proof_date,
            )
        if set(normalized_proofs) != open_dates:
            raise ValueError("scoped source completeness must cover every open session")

        normalized_factors: list[dict[str, object]] = []
        factor_keys: set[tuple[str, str]] = set()
        for raw_factor in factors:
            if not isinstance(raw_factor, dict):
                raise ValueError("scoped adjustment factor row is invalid")
            trade_date = _research_date(raw_factor.get("trade_date"), "factor trade_date")
            row_symbol = str(raw_factor.get("symbol", "")).strip().upper()
            if row_symbol != normalized_symbol or trade_date not in open_dates:
                raise ValueError("scoped adjustment factor row is outside its symbol/date scope")
            if (row_symbol, trade_date) in factor_keys:
                raise ValueError("scoped adjustment factor rows contain a duplicate key")
            factor_keys.add((row_symbol, trade_date))
            if raw_factor.get("data_source") != "tushare":
                raise ValueError("scoped adjustment factor source is invalid")
            provenance = _source_provenance(raw_factor.get("provenance_json"), endpoint="adj_factor")
            proof_provenance = normalized_proofs[trade_date]["provenance_json"]
            assert isinstance(proof_provenance, dict)
            if provenance != proof_provenance["adjustment_factors"]:
                raise ValueError("scoped adjustment factor provenance does not match its source proof")
            try:
                value = float(raw_factor.get("adj_factor"))
            except (TypeError, ValueError) as error:
                raise ValueError("scoped adjustment factor value is invalid") from error
            if not math.isfinite(value) or value <= 0:
                raise ValueError("scoped adjustment factor value is invalid")
            row = {
                "symbol": normalized_symbol, "trade_date": trade_date, "adj_factor": value,
                "data_source": "tushare", "provenance_json": provenance,
            }
            original_hash = raw_factor.get("content_sha256")
            if not isinstance(original_hash, str) or not _SHA256.fullmatch(original_hash):
                raise ValueError("scoped adjustment factor source hash is invalid")
            if _hash(_factor_document(row)) != original_hash:
                raise ValueError("scoped adjustment factor hash does not match canonical fields")
            row["content_sha256"] = original_hash
            normalized_factors.append(row)

        normalized_actions: list[dict[str, object]] = []
        action_keys: set[tuple[str, str, str]] = set()
        for raw_action in actions:
            if not isinstance(raw_action, dict):
                raise ValueError("scoped corporate action row is invalid")
            row_symbol = str(raw_action.get("symbol", "")).strip().upper()
            ex_date = _research_date(raw_action.get("ex_date"), "corporate action ex_date")
            if row_symbol != normalized_symbol or ex_date not in open_dates:
                raise ValueError("scoped corporate action row is outside its symbol/date scope")
            end_date = _research_date(raw_action.get("end_date"), "corporate action end_date")
            if end_date > ex_date:
                raise ValueError("scoped corporate action end_date is invalid")
            key = (row_symbol, end_date, ex_date)
            if key in action_keys:
                raise ValueError("scoped corporate action rows contain a duplicate key")
            action_keys.add(key)
            if raw_action.get("data_source") != "tushare":
                raise ValueError("scoped corporate action source is invalid")
            provenance = _source_provenance(raw_action.get("provenance_json"), endpoint="dividend")
            proof_provenance = normalized_proofs[ex_date]["provenance_json"]
            assert isinstance(proof_provenance, dict)
            if provenance != proof_provenance["corporate_actions"]:
                raise ValueError("scoped corporate action provenance does not match its source proof")
            row: dict[str, object] = {
                "symbol": normalized_symbol,
                "end_date": end_date,
                "ex_date": ex_date,
                "data_source": "tushare",
                "provenance_json": provenance,
            }
            for field in (
                "announcement_date", "implementation_announcement_date", "record_date",
                "pay_date", "share_listing_date",
            ):
                value = raw_action.get(field)
                row[field] = None if value in {None, ""} else _research_date(value, field)
            for field in ("cash_dividend_per_share", "cash_dividend_gross", "share_ratio"):
                try:
                    amount = float(raw_action.get(field))
                except (TypeError, ValueError) as error:
                    raise ValueError("scoped corporate action amount is invalid") from error
                if not math.isfinite(amount) or amount < 0:
                    raise ValueError("scoped corporate action amount is invalid")
                row[field] = amount
            original_hash = raw_action.get("content_sha256")
            if not isinstance(original_hash, str) or not _SHA256.fullmatch(original_hash):
                raise ValueError("scoped corporate action source hash is invalid")
            if _hash(_action_document(row)) != original_hash:
                raise ValueError("scoped corporate action hash does not match canonical fields")
            row["content_sha256"] = original_hash
            normalized_actions.append(row)

        for proof_date, proof in normalized_proofs.items():
            if int(proof["factor_row_count"]) < sum(
                str(row["trade_date"]) == proof_date for row in normalized_factors
            ) or int(proof["corporate_action_row_count"]) < sum(
                str(row["ex_date"]) == proof_date for row in normalized_actions
            ):
                raise ValueError("scoped rows exceed source full-market completeness counts")

        factors_by_date: dict[str, list[dict[str, object]]] = {date: [] for date in open_dates}
        actions_by_date: dict[str, list[dict[str, object]]] = {date: [] for date in open_dates}
        for row in normalized_factors:
            factors_by_date[str(row["trade_date"])].append(row)
        for row in normalized_actions:
            actions_by_date[str(row["ex_date"])].append(row)
        proof_documents = {
            date: {
                "symbol": normalized_symbol,
                "trade_date": date,
                "adjustment_complete": True,
                "corporate_actions_complete": True,
                "factor_row_count": len(factors_by_date[date]),
                "corporate_action_row_count": len(actions_by_date[date]),
                "source_bundle_sha256": source_bundle_sha256,
                "source_completeness_json": normalized_proofs[date],
                "content_sha256": _scoped_completeness_hash(
                    symbol=normalized_symbol,
                    trade_date=date,
                    source_bundle_sha256=source_bundle_sha256,
                    source_completeness=normalized_proofs[date],
                    factor_hashes=[str(row["content_sha256"]) for row in factors_by_date[date]],
                    action_hashes=[str(row["content_sha256"]) for row in actions_by_date[date]],
                ),
            }
            for date in sorted(open_dates)
        }

        inserted_factors = inserted_actions = 0
        with self._transaction() as connection:
            locked_calendar = execute(connection, """SELECT trade_date,exchange,is_open,data_source,
                    request_fingerprint,retrieved_at,content_sha256
                FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end
                ORDER BY trade_date FOR SHARE""", {"start": first, "end": last})
            if locked_calendar != calendar_rows:
                raise ValueError("calendar changed during scoped supplement import")
            for row in normalized_factors:
                key_params = {"symbol": row["symbol"], "trade_date": row["trade_date"]}
                current = fetch_one(connection, """SELECT symbol,trade_date,adj_factor,data_source,
                        provenance_json,content_sha256 FROM market_adjustment_factors
                    WHERE symbol=:symbol AND trade_date=:trade_date FOR UPDATE""", key_params)
                if current is None:
                    inserted = fetch_one(connection, """INSERT INTO market_adjustment_factors
                        (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
                        VALUES (:symbol,:trade_date,:adj_factor,:data_source,:provenance_json,:content_sha256,now())
                        ON CONFLICT (symbol,trade_date) DO NOTHING RETURNING symbol""", row)
                    inserted_factors += int(inserted is not None)
                    current = fetch_one(connection, """SELECT symbol,trade_date,adj_factor,data_source,
                            provenance_json,content_sha256 FROM market_adjustment_factors
                        WHERE symbol=:symbol AND trade_date=:trade_date FOR UPDATE""", key_params)
                if current is None or float(current["adj_factor"]) != float(row["adj_factor"]) or any(
                    current[field] != row[field]
                    for field in ("symbol", "trade_date", "data_source", "provenance_json", "content_sha256")
                ):
                    raise ValueError("scoped adjustment factor conflicts with existing target data")

            for row in normalized_actions:
                key_params = {field: row[field] for field in ("symbol", "end_date", "ex_date")}
                current = fetch_one(connection, """SELECT symbol,end_date,ex_date,announcement_date,
                        implementation_announcement_date,record_date,pay_date,share_listing_date,
                        cash_dividend_per_share,cash_dividend_gross,share_ratio,data_source,
                        provenance_json,content_sha256 FROM market_corporate_actions
                    WHERE symbol=:symbol AND end_date=:end_date AND ex_date=:ex_date FOR UPDATE""",
                    key_params)
                if current is None:
                    inserted = fetch_one(connection, """INSERT INTO market_corporate_actions
                        (symbol,end_date,ex_date,announcement_date,implementation_announcement_date,
                         record_date,pay_date,share_listing_date,cash_dividend_per_share,
                         cash_dividend_gross,share_ratio,data_source,provenance_json,content_sha256,updated_at)
                        VALUES (:symbol,:end_date,:ex_date,:announcement_date,:implementation_announcement_date,
                                :record_date,:pay_date,:share_listing_date,:cash_dividend_per_share,
                                :cash_dividend_gross,:share_ratio,:data_source,:provenance_json,:content_sha256,now())
                        ON CONFLICT (symbol,end_date,ex_date) DO NOTHING RETURNING symbol""", row)
                    inserted_actions += int(inserted is not None)
                    current = fetch_one(connection, """SELECT symbol,end_date,ex_date,announcement_date,
                            implementation_announcement_date,record_date,pay_date,share_listing_date,
                            cash_dividend_per_share,cash_dividend_gross,share_ratio,data_source,
                            provenance_json,content_sha256 FROM market_corporate_actions
                        WHERE symbol=:symbol AND end_date=:end_date AND ex_date=:ex_date FOR UPDATE""",
                        key_params)
                if current is None or any(
                    current[field] != row[field]
                    for field in (
                        *_SCOPED_ACTION_COLUMNS, "data_source", "provenance_json", "content_sha256",
                    )
                ):
                    raise ValueError("scoped corporate action conflicts with existing target data")

            for proof in proof_documents.values():
                key_params = {"symbol": proof["symbol"], "trade_date": proof["trade_date"]}
                current = fetch_one(connection, """SELECT symbol,trade_date,adjustment_complete,
                        corporate_actions_complete,factor_row_count,corporate_action_row_count,
                        content_sha256,source_bundle_sha256,source_completeness_json
                    FROM market_symbol_supplement_completeness
                    WHERE symbol=:symbol AND trade_date=:trade_date FOR UPDATE""", key_params)
                values = {key: proof[key] for key in (
                    "symbol", "trade_date", "adjustment_complete", "corporate_actions_complete",
                    "factor_row_count", "corporate_action_row_count", "content_sha256",
                    "source_bundle_sha256", "source_completeness_json",
                )}
                if current is None:
                    fetch_one(connection, """INSERT INTO market_symbol_supplement_completeness
                        (symbol,trade_date,adjustment_complete,corporate_actions_complete,
                         factor_row_count,corporate_action_row_count,content_sha256,source_bundle_sha256,
                         source_completeness_json,verified_at)
                        VALUES (:symbol,:trade_date,:adjustment_complete,:corporate_actions_complete,
                                :factor_row_count,:corporate_action_row_count,:content_sha256,
                                :source_bundle_sha256,:source_completeness_json,now())
                        ON CONFLICT (symbol,trade_date) DO NOTHING RETURNING symbol""", values)
                    current = fetch_one(connection, """SELECT symbol,trade_date,adjustment_complete,
                            corporate_actions_complete,factor_row_count,corporate_action_row_count,
                            content_sha256,source_bundle_sha256,source_completeness_json
                        FROM market_symbol_supplement_completeness
                        WHERE symbol=:symbol AND trade_date=:trade_date FOR UPDATE""", key_params)
                if current is None or any(current[key] != value for key, value in values.items()):
                    raise ValueError("scoped supplement proof conflicts with existing target proof")

        return {
            "symbol": normalized_symbol,
            "start_date": first,
            "end_date": last,
            "inserted_factor_count": inserted_factors,
            "inserted_action_count": inserted_actions,
            "proof_count": len(proof_documents),
            "source_bundle_sha256": source_bundle_sha256,
        }

    def import_index_daily(
        self, index_symbol: str, bars: list[object], provenance: dict[str, object], *,
        _connection=None, preserve_existing: bool = False,
    ) -> int:
        """Persist index bars, optionally preserving verified inputs during a repair."""
        symbol = str(index_symbol).strip().upper()
        if not _CANONICAL_INDEX_SYMBOL.fullmatch(symbol):
            raise ValueError("index_symbol is invalid")
        source = _source_provenance(provenance, endpoint="index_daily")
        rows: list[dict[str, object]] = []
        for item in bars:
            if str(getattr(item, "ts_code", "")).strip().upper() != symbol:
                raise ValueError("provider index-daily symbol does not match the request")
            trade_date = str(getattr(item, "trade_date", ""))
            if len(trade_date) != 8 or datetime.strptime(trade_date, "%Y%m%d").strftime("%Y%m%d") != trade_date:
                raise ValueError("provider index-daily date is invalid")
            row = {
                "index_symbol": symbol, "trade_date": trade_date,
                "open": float(getattr(item, "open")), "high": float(getattr(item, "high")),
                "low": float(getattr(item, "low")), "close": float(getattr(item, "close")),
                "pre_close": getattr(item, "pre_close"), "volume": getattr(item, "vol"),
                "amount": getattr(item, "amount"), "data_source": "tushare",
                "provenance": source,
            }
            if any(not math.isfinite(float(row[field])) for field in ("open", "high", "low", "close")):
                raise ValueError("provider index-daily price is not finite")
            if min(float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])) <= 0:
                raise ValueError("provider index-daily price is not positive")
            if float(row["low"]) > min(float(row["open"]), float(row["close"])) or float(row["high"]) < max(float(row["open"]), float(row["close"])):
                raise ValueError("provider index-daily price range is inconsistent")
            row["content_sha256"] = _hash(row)
            rows.append(row)
        if len({str(row["trade_date"]) for row in rows}) != len(rows):
            raise ValueError("provider returned duplicate index-daily rows")

        imported = 0
        context = self._transaction() if _connection is None else nullcontext(_connection)
        with context as connection:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                    {"key": f"market-index-daily-sync.v1:{symbol}"})
            for row in rows:
                if preserve_existing:
                    existing = fetch_one(connection, """SELECT index_symbol,trade_date,open,high,low,close,
                            pre_close,volume,amount,data_source,provenance_json,content_sha256
                        FROM market_index_daily WHERE index_symbol=:symbol AND trade_date=:trade_date FOR UPDATE""",
                        {"symbol": symbol, "trade_date": row["trade_date"]})
                    if existing is not None and _verified_index_daily_document(existing) is not None:
                        continue
                execute(connection, """INSERT INTO market_index_daily
                    (index_symbol,trade_date,open,high,low,close,pre_close,volume,amount,
                     data_source,provenance_json,content_sha256,updated_at)
                    VALUES (:index_symbol,:trade_date,:open,:high,:low,:close,:pre_close,:volume,:amount,
                            :data_source,:provenance,:content_sha256,now())
                    ON CONFLICT (index_symbol,trade_date) DO UPDATE SET open=excluded.open,
                      high=excluded.high,low=excluded.low,close=excluded.close,
                      pre_close=excluded.pre_close,volume=excluded.volume,amount=excluded.amount,
                      data_source=excluded.data_source,provenance_json=excluded.provenance_json,
                      content_sha256=excluded.content_sha256,updated_at=excluded.updated_at""", row)
                imported += 1
        return imported

    @staticmethod
    def _bounded_missing_ranges(missing_dates: list[str], *, max_days: int) -> list[dict[str, str]]:
        ranges: list[dict[str, str]] = []
        first: date | None = None
        last: date | None = None
        for value in missing_dates:
            current = datetime.strptime(value, "%Y%m%d").date()
            if first is None:
                first = last = current
                continue
            assert last is not None
            if current <= last:
                continue
            if (current - first).days > max_days - 1:
                ranges.append({"start_date": first.strftime("%Y%m%d"), "end_date": last.strftime("%Y%m%d")})
                first = current
            last = current
        if first is not None and last is not None:
            ranges.append({"start_date": first.strftime("%Y%m%d"), "end_date": last.strftime("%Y%m%d")})
        return ranges

    def calendar_missing_ranges(
        self, start_date: str, end_date: str, *, max_days: int = 401,
    ) -> list[dict[str, str]]:
        """Find only missing or unverified calendar intervals, bounded for Tushare."""
        first = _research_date(start_date, "start_date")
        last = _research_date(end_date, "end_date")
        if first > last or not 1 <= max_days <= 401:
            raise ValueError("calendar missing-range bounds are invalid")
        rows = self._execute(
            """SELECT trade_date,exchange,is_open,previous_open_date,data_source,
                      request_fingerprint,retrieved_at,content_sha256
               FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end""",
            {"start": first, "end": last},
        )
        verified: set[str] = set()
        for row in rows:
            if _verified_calendar_document(row) is not None:
                verified.add(str(row["trade_date"]))
        dates = [
            (datetime.strptime(first, "%Y%m%d").date() + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range((datetime.strptime(last, "%Y%m%d").date()
                                 - datetime.strptime(first, "%Y%m%d").date()).days + 1)
        ]
        missing = {value for value in dates if value not in verified}
        ranges: list[dict[str, str]] = []
        start: date | None = None
        previous: date | None = None
        for value in dates:
            current = datetime.strptime(value, "%Y%m%d").date()
            if value not in missing:
                if start is not None and previous is not None:
                    ranges.append({"start_date": start.strftime("%Y%m%d"), "end_date": previous.strftime("%Y%m%d")})
                start = previous = None
                continue
            if start is None:
                start = previous = current
                continue
            assert previous is not None
            if (current - start).days >= max_days:
                ranges.append({"start_date": start.strftime("%Y%m%d"), "end_date": previous.strftime("%Y%m%d")})
                start = current
            previous = current
        if start is not None and previous is not None:
            ranges.append({"start_date": start.strftime("%Y%m%d"), "end_date": previous.strftime("%Y%m%d")})
        return ranges

    def index_daily_missing_ranges(
        self, index_symbol: str, start_date: str, end_date: str, *, max_days: int = 401, _connection=None,
    ) -> list[dict[str, str]]:
        """Find missing index bars without requesting validated cached sessions again."""
        symbol = str(index_symbol).strip().upper()
        first = _research_date(start_date, "start_date")
        last = _research_date(end_date, "end_date")
        if not _CANONICAL_INDEX_SYMBOL.fullmatch(symbol) or first > last or not 1 <= max_days <= 401:
            raise ValueError("index-daily missing-range bounds are invalid")
        query = self._execute if _connection is None else None
        if query is not None:
            calendar_rows = query(
                """SELECT trade_date,exchange,is_open,previous_open_date,data_source,
                          request_fingerprint,retrieved_at,content_sha256
                   FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
                {"start": first, "end": last},
            )
            bar_rows = query(
                """SELECT index_symbol,trade_date,open,high,low,close,pre_close,volume,amount,
                          data_source,provenance_json,content_sha256
                   FROM market_index_daily WHERE index_symbol=:symbol AND trade_date BETWEEN :start AND :end
                   ORDER BY trade_date""",
                {"symbol": symbol, "start": first, "end": last},
            )
        else:
            calendar_rows = execute(_connection,
                """SELECT trade_date,exchange,is_open,previous_open_date,data_source,
                          request_fingerprint,retrieved_at,content_sha256
                   FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
                {"start": first, "end": last},
            )
            bar_rows = execute(_connection,
                """SELECT index_symbol,trade_date,open,high,low,close,pre_close,volume,amount,
                          data_source,provenance_json,content_sha256
                   FROM market_index_daily WHERE index_symbol=:symbol AND trade_date BETWEEN :start AND :end
                   ORDER BY trade_date""",
                {"symbol": symbol, "start": first, "end": last},
            )
        calendar_documents = {
            str(row["trade_date"]): _verified_calendar_document(row) for row in calendar_rows
        }
        first_day = datetime.strptime(first, "%Y%m%d").date()
        last_day = datetime.strptime(last, "%Y%m%d").date()
        expected_count = (last_day - first_day).days + 1
        calendar_complete = len(calendar_rows) == expected_count and all(
            calendar_documents.get((first_day + timedelta(days=offset)).strftime("%Y%m%d")) is not None
            for offset in range(expected_count)
        )
        if calendar_complete:
            candidate_dates = [
                value for value, document in calendar_documents.items()
                if document is not None and document["is_open"] is True
            ]
            candidate_dates.sort()
        else:
            candidate_dates = [
                (first_day + timedelta(days=offset)).strftime("%Y%m%d")
                for offset in range(expected_count)
            ]
        verified_bars = {
            str(row["trade_date"]): row for row in bar_rows
            if _verified_index_daily_document(row) is not None
        }
        ranges: list[dict[str, str]] = []
        current: list[str] = []
        for value in candidate_dates:
            if value in verified_bars:
                ranges.extend(self._bounded_missing_ranges(current, max_days=max_days))
                current = []
                continue
            if current and (
                datetime.strptime(value, "%Y%m%d").date()
                - datetime.strptime(current[0], "%Y%m%d").date()
            ).days >= max_days:
                ranges.extend(self._bounded_missing_ranges(current, max_days=max_days))
                current = []
            current.append(value)
        ranges.extend(self._bounded_missing_ranges(current, max_days=max_days))
        return ranges

    def has_verified_index_month(self, index_symbol: str, period: str, *, through_date=None, _connection=None) -> bool:
        """Reuse a closed month only with intact persisted snapshot evidence."""
        from calendar import monthrange
        from zoneinfo import ZoneInfo
        first = datetime.strptime(period + "01", "%Y%m%d")
        last = first.replace(day=monthrange(first.year, first.month)[1]).date()
        through = last
        if through_date is not None:
            through = datetime.strptime(through_date, "%Y%m%d").date()
            if through.strftime("%Y%m") != period:
                raise ValueError("index verification cutoff must be inside requested month")
        params = {"symbol":index_symbol, "period":period}
        with (self._transaction() if _connection is None else nullcontext(_connection)) as connection:
            if _connection is None:
                execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            markers = execute(connection, """SELECT * FROM market_index_weight_completeness
                WHERE index_symbol=:symbol AND period=:period""", params)
            if not markers or not markers[0]["row_count"]:
                return False
            marker = markers[0]
            provenance = marker["provenance_json"]
            if not isinstance(provenance, dict) or provenance.get("provider") != "tushare" or provenance.get("endpoint") != "index_weight":
                raise ValueError("cached index month has unproven source")
            try:
                retrieved = datetime.fromisoformat(str(provenance["retrieved_at"]).replace("Z", "+00:00"))
            except (ValueError, KeyError) as error:
                raise ValueError("cached index month has unproven retrieval time") from error
            if retrieved.tzinfo is None:
                raise ValueError("cached index month has unproven retrieval timezone")
            if retrieved.astimezone(ZoneInfo("Asia/Shanghai")).date() <= through:
                return False  # The fetch must postdate the requested complete day.
            rows = execute(connection, """SELECT * FROM market_index_weights
                WHERE index_symbol=:symbol AND substring(snapshot_date,1,6)=:period
                ORDER BY snapshot_date,constituent_symbol LIMIT 50001""", params)
            snapshots = execute(connection, """SELECT * FROM market_index_weight_snapshots
                WHERE index_symbol=:symbol AND substring(snapshot_date,1,6)=:period
                ORDER BY snapshot_date LIMIT 32""", params)
            if len(rows) > 50000 or len(rows) != marker["row_count"]:
                raise ValueError("cached index month row integrity mismatch")
            dates = {row["snapshot_date"] for row in rows}
            if dates != {item["snapshot_date"] for item in snapshots}:
                raise ValueError("cached index month snapshot evidence mismatch")
            for snapshot in snapshots:
                members = [row for row in rows if row["snapshot_date"] == snapshot["snapshot_date"]]
                if (snapshot["status"] != "verified" or snapshot["provenance_json"] != provenance
                        or any(row["data_source"] != "tushare" or row["provenance_json"] != provenance for row in members)):
                    raise ValueError("cached index month provenance mismatch")
                verified = self._verified_index_snapshot(index_symbol, snapshot["snapshot_date"], members, provenance)
                if any(snapshot[key] != verified[key] for key in ("content_sha256", "member_count", "weight_sum")):
                    raise ValueError("cached index month content integrity mismatch")
            return True

    def import_index_weights(
        self, index_symbol: str, period: str, weights: list[object], provenance: dict[str, object],
    ) -> int:
        # Validate the complete input before the monthly replacement transaction.
        # Provider validation alone cannot protect logical-import or replay paths.
        if not isinstance(period, str) or not re.fullmatch(r"[0-9]{6}", period):
            raise ValueError("index weight period must be YYYYMM")
        try:
            datetime.strptime(period + "01", "%Y%m%d")
        except ValueError as error:
            raise ValueError("index weight period must be a valid YYYYMM") from error
        rows = []
        for item in weights:
            snapshot_date = getattr(item, "trade_date", None)
            if getattr(item, "index_code", None) != index_symbol:
                raise ValueError("index weight row does not match the requested index")
            if not isinstance(snapshot_date, str) or not re.fullmatch(r"[0-9]{8}", snapshot_date):
                raise ValueError("index weight snapshot date must be YYYYMMDD")
            try:
                datetime.strptime(snapshot_date, "%Y%m%d")
            except ValueError as error:
                raise ValueError("index weight snapshot date is invalid") from error
            if snapshot_date[:6] != period:
                raise ValueError("index weight snapshot date is outside the requested month")
            row = {
                "index_symbol": index_symbol,
                "constituent_symbol": str(getattr(item, "constituent_symbol")),
                "snapshot_date": snapshot_date,
                "weight": float(getattr(item, "weight")), "data_source": "tushare",
                "provenance": provenance,
            }
            row["content_sha256"] = _hash(row)
            rows.append(row)
        snapshots: list[dict[str, object]] = []
        for snapshot_date in sorted({str(row["snapshot_date"]) for row in rows}):
            snapshot_rows = [row for row in rows if row["snapshot_date"] == snapshot_date]
            snapshots.append(self._verified_index_snapshot(index_symbol, snapshot_date, snapshot_rows, provenance))
        identity = _hash([row["content_sha256"] for row in rows])
        with self._transaction() as connection:
            # Serialize same-month refreshes, including an initially empty month.
            # A shorter provider response is not proof that historical dates were
            # revoked. Preserve verified coverage and fail the repair explicitly.
            execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                    {"key": f"byq:index-weight-month:{index_symbol}:{period}"})
            existing = execute(connection, """SELECT snapshot_date,content_sha256 FROM market_index_weight_snapshots
                WHERE index_symbol=:index_symbol AND substring(snapshot_date,1,6)=:period
                  AND status='verified'""", {"index_symbol": index_symbol, "period": period})
            incoming_dates = {snapshot["snapshot_date"] for snapshot in snapshots}
            if any(snapshot["snapshot_date"] not in incoming_dates for snapshot in existing):
                raise ValueError("index weight refresh would erase verified historical dates")
            incoming_hashes = {snapshot["snapshot_date"]: snapshot["content_sha256"] for snapshot in snapshots}
            if any(incoming_hashes[snapshot["snapshot_date"]] != snapshot["content_sha256"] for snapshot in existing):
                raise ValueError("index weight verified content mismatch; existing snapshot preserved")
            execute(connection, """DELETE FROM market_index_weights
                WHERE index_symbol=:index_symbol AND substring(snapshot_date,1,6)=:period""",
                {"index_symbol": index_symbol, "period": period})
            execute(connection, """DELETE FROM market_index_weight_snapshots
                WHERE index_symbol=:index_symbol AND substring(snapshot_date,1,6)=:period""",
                {"index_symbol": index_symbol, "period": period})
            for row in rows:
                execute(connection, """INSERT INTO market_index_weights
                    (index_symbol,constituent_symbol,snapshot_date,weight,data_source,
                     provenance_json,content_sha256,updated_at)
                    VALUES (:index_symbol,:constituent_symbol,:snapshot_date,:weight,:data_source,
                            :provenance,:content_sha256,now())""", row)
            for snapshot in snapshots:
                execute(connection, """INSERT INTO market_index_weight_snapshots
                    (index_symbol,snapshot_date,member_count,weight_sum,content_sha256,
                     provenance_json,status,verified_at)
                    VALUES (:index_symbol,:snapshot_date,:member_count,:weight_sum,:content_sha256,
                            :provenance,:status,now())""", snapshot)
            execute(connection, """INSERT INTO market_index_weight_completeness
                (index_symbol,period,row_count,content_sha256,provenance_json,verified_at)
                VALUES (:index_symbol,:period,:count,:identity,:provenance,now())
                ON CONFLICT (index_symbol,period) DO UPDATE SET row_count=excluded.row_count,
                  content_sha256=excluded.content_sha256,provenance_json=excluded.provenance_json,
                  verified_at=excluded.verified_at""",
                {"index_symbol": index_symbol, "period": period, "count": len(rows),
                 "identity": identity, "provenance": provenance})
        return len(rows)

    def import_daily_basic(self, trade_date: str, rows: list[object], provenance: dict[str, object]) -> int:
        normalized = []
        for item in rows:
            row = {
                "symbol": str(getattr(item, "ts_code")), "trade_date": trade_date,
                "values": dict(getattr(item, "values")), "data_source": "tushare",
                "provenance": provenance,
            }
            row["content_sha256"] = _hash(row)
            normalized.append(row)
        identity = _hash([row["content_sha256"] for row in normalized])
        with self._transaction() as connection:
            execute(connection, "DELETE FROM market_daily_basic WHERE trade_date=:trade_date",
                    {"trade_date": trade_date})
            for row in normalized:
                execute(connection, """INSERT INTO market_daily_basic
                    (symbol,trade_date,values_json,data_source,provenance_json,content_sha256,updated_at)
                    VALUES (:symbol,:trade_date,:values,:data_source,:provenance,:content_sha256,now())""", row)
            execute(connection, """INSERT INTO market_daily_basic_completeness
                (trade_date,row_count,content_sha256,provenance_json,verified_at)
                VALUES (:trade_date,:count,:identity,:provenance,now())
                ON CONFLICT (trade_date) DO UPDATE SET row_count=excluded.row_count,
                  content_sha256=excluded.content_sha256,provenance_json=excluded.provenance_json,
                  verified_at=excluded.verified_at""",
                {"trade_date": trade_date, "count": len(normalized), "identity": identity,
                 "provenance": provenance})
        return len(normalized)

    def import_financial_indicators(
        self, symbol: str, report_start_date: str, report_end_date: str,
        rows: list[object], provenance: dict[str, object],
    ) -> int:
        normalized = []
        for item in rows:
            announcement_date = str(getattr(item, "announcement_date"))
            effective_date = (datetime.strptime(announcement_date, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
            revision_observed_date = getattr(item, "revision_observed_date", None)
            if revision_observed_date is not None:
                effective_date = max(effective_date, _research_date(revision_observed_date, "revision_observed_date"))
            row = {
                "symbol": symbol, "end_date": str(getattr(item, "end_date")),
                "announcement_date": announcement_date, "effective_date": effective_date,
                "values": dict(getattr(item, "values")), "update_flag": getattr(item, "update_flag"),
                "data_source": "tushare", "provenance": provenance,
            }
            if revision_observed_date is not None:
                row["provenance"] = {**provenance, "revision_observed_date": revision_observed_date}
            normalized.append(row)
        with self._transaction() as connection:
            previous = {
                (str(row["end_date"]), str(row["announcement_date"])): row
                for row in execute(connection, """SELECT end_date,announcement_date,effective_date,
                    values_json,update_flag,data_source,provenance_json FROM market_financial_indicators
                    WHERE symbol=:symbol AND end_date BETWEEN :start AND :end FOR UPDATE""",
                    {"symbol": symbol, "start": report_start_date, "end": report_end_date})
            }
            for row in normalized:
                prior = previous.get((row["end_date"], row["announcement_date"]))
                if (
                    prior and prior["values_json"] == row["values"]
                    and prior["update_flag"] == row["update_flag"]
                    and prior["data_source"] == row["data_source"]
                ):
                    prior_observation = prior["provenance_json"].get("revision_observed_date")
                    if prior_observation:
                        row["effective_date"] = str(prior["effective_date"])
                        row["provenance"] = {**row["provenance"], "revision_observed_date": prior_observation}
                    elif "revision_observed_date" not in row["provenance"]:
                        row["effective_date"] = min(str(prior["effective_date"]), str(row["effective_date"]))
                row["content_sha256"] = _hash(row)
            identity = _hash([row["content_sha256"] for row in normalized])
            execute(connection, """DELETE FROM market_financial_indicators
                WHERE symbol=:symbol AND end_date BETWEEN :start AND :end""",
                {"symbol": symbol, "start": report_start_date, "end": report_end_date})
            for row in normalized:
                execute(connection, """INSERT INTO market_financial_indicators
                    (symbol,end_date,announcement_date,effective_date,values_json,update_flag,
                     data_source,provenance_json,content_sha256,updated_at)
                    VALUES (:symbol,:end_date,:announcement_date,:effective_date,:values,:update_flag,
                            :data_source,:provenance,:content_sha256,now())""", row)
            execute(connection, """INSERT INTO market_financial_indicator_completeness
                (symbol,report_start_date,report_end_date,row_count,content_sha256,provenance_json,verified_at)
                VALUES (:symbol,:start,:end,:count,:identity,:provenance,now())
                ON CONFLICT (symbol,report_start_date,report_end_date) DO UPDATE SET
                  row_count=excluded.row_count,content_sha256=excluded.content_sha256,
                  provenance_json=excluded.provenance_json,verified_at=excluded.verified_at""",
                {"symbol": symbol, "start": report_start_date, "end": report_end_date,
                 "count": len(normalized), "identity": identity, "provenance": provenance})
        return len(normalized)

    def research_valuation(
        self, *, symbols: object, trade_date: object, fields: object,
    ) -> dict[str, object]:
        """Return bounded exact-session valuation evidence from durable BYQ data only."""

        normalized_symbols = _research_symbols(symbols)
        normalized_date = _research_date(trade_date, "trade_date")
        normalized_fields = _research_fields(fields, DAILY_BASIC_FIELDS, "fields")
        completeness = self._fetch_one(
            """SELECT row_count,content_sha256,provenance_json,verified_at
               FROM market_daily_basic_completeness WHERE trade_date=:trade_date""",
            {"trade_date": normalized_date},
        )
        rows = self._execute(
            """SELECT symbol,trade_date,values_json,data_source,content_sha256
               FROM market_daily_basic
               WHERE trade_date=:trade_date
                 AND symbol IN (SELECT jsonb_array_elements_text(:symbols))
               ORDER BY symbol""",
            {"trade_date": normalized_date, "symbols": normalized_symbols},
        )
        by_symbol = {str(row["symbol"]): row for row in rows}
        missing = [symbol for symbol in normalized_symbols if symbol not in by_symbol]
        evidence = []
        missing_fields: list[dict[str, object]] = []
        for symbol in normalized_symbols:
            row = by_symbol.get(symbol)
            if row is None:
                continue
            values = row.get("values_json") if isinstance(row.get("values_json"), dict) else {}
            selected_values = {field: values.get(field) for field in normalized_fields}
            null_fields = [field for field, value in selected_values.items() if value is None]
            if null_fields:
                missing_fields.append({"symbol": symbol, "fields": null_fields})
            evidence.append({
                "symbol": symbol,
                "trade_date": str(row["trade_date"]),
                "values": selected_values,
                "data_source": str(row["data_source"]),
                "content_sha256": str(row["content_sha256"]),
            })
        complete = completeness is not None
        usable = complete and not missing and not missing_fields
        return {
            "schema_version": "market-valuation-research.v1",
            "trade_date": normalized_date,
            "fields": normalized_fields,
            "rows": evidence,
            "evidence_scope": {
                "selection": "requested_symbols_and_fields",
                "requested_trade_date": normalized_date,
                "requested_symbols": normalized_symbols,
                "requested_fields": normalized_fields,
                "outside_requested_symbols_checked": False,
                "outside_requested_fields_checked": False,
                "all_market_field_completeness_verified": False,
                "dataset_row_count_basis": "stored_rows_not_non_null_field_count",
            },
            "field_semantics": {
                field: {
                    "label": {"dv_ratio": "股息率", "dv_ttm": "股息率（TTM）"}[field],
                    "unit": "percent",
                    "calculation_basis": "unverified",
                    "implemented_distributions": "unverified",
                    "payout_ratio": False,
                    "basis_note": "仅为数据源已入库的股息率数值；此读取未核实具体分红期次、计算公式或实施状态。",
                }
                for field in normalized_fields if field in {"dv_ratio", "dv_ttm"}
            },
            "coverage": {
                "complete": complete,
                "complete_scope": "date_dataset_snapshot_present",
                "usable_scope": "requested_symbols_and_fields",
                "usable": usable,
                "requested_symbols": len(normalized_symbols),
                "returned_symbols": len(evidence),
                "missing_symbols": missing,
                "missing_fields": missing_fields,
                "dataset_row_count": int(completeness["row_count"]) if completeness else None,
                "dataset_sha256": str(completeness["content_sha256"]) if completeness else None,
                "verified_at": str(completeness["verified_at"]) if completeness else None,
            },
        }

    def research_fundamentals(
        self, *, symbols: object, as_of_date: object, fields: object,
    ) -> dict[str, object]:
        """Return the latest announcement-visible report for each requested symbol."""

        normalized_symbols = _research_symbols(symbols)
        normalized_date = _research_date(as_of_date, "as_of_date")
        normalized_fields = _research_fields(fields, FINANCIAL_INDICATOR_FIELDS, "fields")
        evidence: list[dict[str, object]] = []
        missing: list[dict[str, object]] = []
        coverage: list[dict[str, object]] = []
        for symbol in normalized_symbols:
            completeness = self._fetch_one(
                """SELECT report_start_date,report_end_date,row_count,content_sha256,verified_at
                   FROM market_financial_indicator_completeness
                   WHERE symbol=:symbol AND report_start_date<=:as_of_date
                   ORDER BY report_end_date DESC,report_start_date ASC LIMIT 1""",
                {"symbol": symbol, "as_of_date": normalized_date},
            )
            coverage.append({
                "symbol": symbol,
                "complete": completeness is not None,
                "report_start_date": str(completeness["report_start_date"]) if completeness else None,
                "report_end_date": str(completeness["report_end_date"]) if completeness else None,
                "dataset_row_count": int(completeness["row_count"]) if completeness else None,
                "dataset_sha256": str(completeness["content_sha256"]) if completeness else None,
                "verified_at": str(completeness["verified_at"]) if completeness else None,
            })
            if completeness is None:
                missing.append({"symbol": symbol, "reason": "coverage_unverified"})
                continue
            row = self._fetch_one(
                """SELECT symbol,end_date,announcement_date,effective_date,values_json,
                          data_source,content_sha256
                   FROM market_financial_indicators
                   WHERE symbol=:symbol AND effective_date<=:as_of_date
                     AND end_date BETWEEN :report_start_date AND :report_end_date
                   ORDER BY end_date DESC,announcement_date DESC LIMIT 1""",
                {
                    "symbol": symbol,
                    "as_of_date": normalized_date,
                    "report_start_date": str(completeness["report_start_date"]),
                    "report_end_date": str(completeness["report_end_date"]),
                },
            )
            if row is None:
                missing.append({"symbol": symbol, "reason": "no_visible_report"})
                continue
            values = row.get("values_json") if isinstance(row.get("values_json"), dict) else {}
            selected_values = {field: values.get(field) for field in normalized_fields}
            null_fields = [field for field, value in selected_values.items() if value is None]
            if null_fields:
                missing.append({"symbol": symbol, "reason": "field_values_missing", "fields": null_fields})
            evidence.append({
                "symbol": symbol,
                "report_period": str(row["end_date"]),
                "announcement_date": str(row["announcement_date"]),
                "effective_date": str(row["effective_date"]),
                "values": selected_values,
                "data_source": str(row["data_source"]),
                "content_sha256": str(row["content_sha256"]),
            })
        return {
            "schema_version": "market-fundamentals-research.v1",
            "as_of_date": normalized_date,
            "fields": normalized_fields,
            "rows": evidence,
            "evidence_scope": {
                "selection": "latest_visible_report_per_requested_symbol",
                "requested_symbols": normalized_symbols,
                "as_of_date": normalized_date,
                "historical_report_series_returned": False,
                "historical_absence_established": False,
            },
            "field_semantics": {
                **{field: {"null_cause": "unverified"} for field in normalized_fields},
                **({"roe": {
                    "null_cause": "unverified",
                    "formula": "unverified",
                    "annualization": "unverified",
                    "comparability_to_reported_roae": "unverified",
                    "summary_use": "omit_until_basis_verified",
                }} if "roe" in normalized_fields else {}),
            },
            "coverage": {
                "usable": not missing,
                "requested_symbols": len(normalized_symbols),
                "returned_symbols": len(evidence),
                "missing": missing,
                "datasets": coverage,
            },
        }

    def _assess_index_history(
        self, requirement: dict[str, object], connection,
    ) -> tuple[dict[str, object], list[dict[str, object]]]:
        from .index_history import validate_index_history_requirement

        frozen = validate_index_history_requirement(requirement)
        first = datetime.strptime(str(frozen["start_date"]), "%Y%m%d").date()
        last = datetime.strptime(str(frozen["end_date"]), "%Y%m%d").date()
        expected_days = (last - first).days + 1
        calendar_rows = execute(connection, """SELECT trade_date,exchange,is_open,previous_open_date,
                data_source,request_fingerprint,retrieved_at,content_sha256
            FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"start": frozen["start_date"], "end": frozen["end_date"]})
        calendar_documents: dict[str, dict[str, object]] = {}
        calendar_hashes: dict[str, str] = {}
        invalid_calendar_count = 0
        for row in calendar_rows:
            document = _verified_calendar_document(row)
            if document is None:
                invalid_calendar_count += 1
                continue
            trade_date = str(document["trade_date"])
            calendar_documents[trade_date] = document
            calendar_hashes[trade_date] = str(row["content_sha256"])
        expected_calendar_dates = {
            (first + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(expected_days)
        }
        calendar_complete = (
            len(calendar_rows) == expected_days
            and set(calendar_documents) == expected_calendar_dates
            and invalid_calendar_count == 0
        )
        session_dates = sorted(
            trade_date for trade_date, document in calendar_documents.items()
            if document["is_open"] is True
        )
        required_sessions = set(session_dates)
        index_rows = execute(connection, """SELECT index_symbol,trade_date,open,high,low,close,
                pre_close,volume,amount,data_source,provenance_json,content_sha256
            FROM market_index_daily WHERE index_symbol IN
                (SELECT jsonb_array_elements_text(:symbols))
              AND trade_date BETWEEN :start AND :end ORDER BY index_symbol,trade_date""",
            {"symbols": frozen["symbols"], "start": frozen["start_date"], "end": frozen["end_date"]})
        valid_by_key: dict[tuple[str, str], dict[str, object]] = {}
        invalid_bar_count = 0
        for row in index_rows:
            document = _verified_index_daily_document(row)
            if document is None:
                invalid_bar_count += 1
                continue
            key = (str(document["index_symbol"]), str(document["trade_date"]))
            if key[0] not in frozen["symbols"] or key[1] not in required_sessions:
                continue
            valid_by_key[key] = row
        missing: list[dict[str, str]] = []
        missing_dates: set[str] = set()
        ready_cells: list[dict[str, str]] = []
        for symbol in frozen["symbols"]:
            for trade_date in session_dates:
                row = valid_by_key.get((str(symbol), trade_date))
                if row is None:
                    missing.append({"symbol": str(symbol), "trade_date": trade_date, "dataset": "index_daily"})
                    missing_dates.add(trade_date)
                else:
                    ready_cells.append({
                        "symbol": str(symbol), "trade_date": trade_date,
                        "content_sha256": str(row["content_sha256"]),
                    })
        missing_by_dataset: dict[str, int] = {}
        if not calendar_complete:
            missing_by_dataset["trade_calendar"] = 1
            missing.insert(0, {"symbol": "*", "trade_date": "*", "dataset": "trade_calendar"})
        if missing_dates:
            missing_by_dataset["index_daily"] = sum(
                1 for item in missing if item["dataset"] == "index_daily"
            )
        missing_count = sum(1 for item in missing if item["dataset"] == "index_daily")
        if not calendar_complete:
            missing_count += 1
        current_date = datetime.now(ZoneInfo("Asia/Shanghai")).date().strftime("%Y%m%d")
        future_only = bool(missing_dates) and all(value > current_date for value in missing_dates)
        state = (
            "no_sessions" if calendar_complete and not session_dates
            else "ready" if calendar_complete and not missing_dates
            else "not_published" if calendar_complete and future_only
            else "partial" if ready_cells
            else "missing"
        )
        required_cell_count = len(frozen["symbols"]) * len(session_dates)
        ready_identity = None
        if state == "ready":
            ready_identity = _hash({
                "schema_version": "index-history-ready-input.v1",
                "requirement_sha256": frozen["requirement_sha256"],
                "calendar": [
                    {"trade_date": value, "content_sha256": calendar_hashes[value]}
                    for value in sorted(calendar_hashes)
                ],
                "index_daily": ready_cells,
            })
        assessment: dict[str, object] = {
            "schema_version": "index-history-readiness.v1",
            "kind": "index_history",
            "state": state,
            "required_session_count": len(session_dates),
            "required_cell_count": required_cell_count,
            "missing_count": missing_count,
            "missing": missing[:200],
            "missing_by_dataset": missing_by_dataset,
            "missing_trade_dates": sorted(missing_dates),
            "repair_plan": {"session_supplements": [], "full_sessions": []},
            "calendar_complete": calendar_complete,
            "ready_input_sha256": ready_identity,
            "invalid_calendar_count": invalid_calendar_count,
            "invalid_index_daily_count": invalid_bar_count,
        }
        verified_rows = [
            valid_by_key[(str(symbol), trade_date)]
            for symbol in frozen["symbols"] for trade_date in session_dates
            if (str(symbol), trade_date) in valid_by_key
        ]
        return assessment, verified_rows

    def index_history_query(
        self, requirement: dict[str, object], *, offset: int = 0, limit: int = 200,
        data_version: str | None = None,
    ) -> dict[str, object]:
        """Read a verified history page, pinned to the readiness digest across pages."""
        from .index_history import INDEX_PAGE_MAX, INDEX_PAGE_MAX_OFFSET, validate_index_history_requirement

        frozen = validate_index_history_requirement(requirement)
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
        with self._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            assessment, stored_rows = self._assess_index_history(frozen, connection)
            ready_version = assessment.get("ready_input_sha256")
            missing = assessment["missing"]
            missing_dates = assessment["missing_trade_dates"]
            response: dict[str, object] = {
                **assessment,
                "missing": missing[:20],
                "missing_trade_dates": missing_dates[:20],
                "missing_truncated": assessment["missing_count"] > 20 or len(missing_dates) > 20,
                "requirement_sha256": frozen["requirement_sha256"],
                "data_version": None,
                "source": "Tushare index_daily",
                "units": {"price": "指数点", "volume": "手", "amount": "千元"},
                "offset": offset,
                "limit": limit,
                "total": 0,
                "has_more": False,
                "rows": [],
                "symbol_summaries": [],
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
            rows = sorted(stored_rows, key=lambda row: (str(row["index_symbol"]), str(row["trade_date"])))
            summaries: list[dict[str, object]] = []
            table = [
                "| 指数 | 首个交易日 | 首日收盘（点） | 末个交易日 | 末日收盘（点） | 区间涨跌幅 | 交易日数 |",
                "| --- | --- | ---: | --- | ---: | ---: | ---: |",
            ]
            for symbol in frozen["symbols"]:
                selected = [row for row in rows if str(row["index_symbol"]) == str(symbol)]
                if not selected:
                    continue
                first_row, last_row = selected[0], selected[-1]
                first_day, last_day = str(first_row["trade_date"]), str(last_row["trade_date"])
                first_close, last_close = float(first_row["close"]), float(last_row["close"])
                close_to_close_return_pct: float | None = (last_close / first_close - 1) * 100
                if not math.isfinite(close_to_close_return_pct):
                    close_to_close_return_pct = None
                formatted_return = (
                    f"{close_to_close_return_pct:+.2f}%" if close_to_close_return_pct is not None else "无法计算"
                )
                lowest_intraday_price = min(float(row["low"]) for row in selected)
                highest_intraday_price = max(float(row["high"]) for row in selected)
                summaries.append({
                    "symbol": str(symbol),
                    "count": len(selected),
                    "first_trade_date": first_day,
                    "first_close": first_close,
                    "last_trade_date": last_day,
                    "last_close": last_close,
                    "close_to_close_return_pct": close_to_close_return_pct,
                    "lowest_close": min(float(row["close"]) for row in selected),
                    "highest_close": max(float(row["close"]) for row in selected),
                    "lowest_intraday_price": lowest_intraday_price,
                    "highest_intraday_price": highest_intraday_price,
                    # Preserve the original intraday fields for existing consumers.
                    "lowest_price": lowest_intraday_price,
                    "highest_price": highest_intraday_price,
                })
                table.append(
                    f"| {INDEX_NAMES[str(symbol)]}（{symbol}） | {date.fromisoformat(first_day).isoformat()} | "
                    f"{first_close:,.4f} | {date.fromisoformat(last_day).isoformat()} | {last_close:,.4f} | "
                    f"{formatted_return} | {len(selected):,} |"
                )
            table.extend([
                "",
                f"数据来自 BYQ 数据中心的 {response['source']}，核验范围内无行情缺口。"
                "区间涨跌幅按末日收盘除以首日收盘再减 1 计算。",
            ])
            page = rows[offset:offset + limit]
            response.update({
                "state": "ready",
                "data_version": ready_version,
                "total": len(rows),
                "has_more": offset + len(page) < len(rows),
                "rows": [{
                    "symbol": str(row["index_symbol"]),
                    "trade_date": str(row["trade_date"]),
                    "open": float(row["open"]), "high": float(row["high"]),
                    "low": float(row["low"]), "close": float(row["close"]),
                    "pre_close": None if row.get("pre_close") is None else float(row["pre_close"]),
                    "volume": None if row.get("volume") is None else float(row["volume"]),
                    "amount": None if row.get("amount") is None else float(row["amount"]),
                    "data_source": str(row["data_source"]),
                    "provenance": dict(row["provenance_json"]),
                    "content_sha256": str(row["content_sha256"]),
                } for row in page],
                "symbol_summaries": summaries,
                "verified_summary_markdown": "\n".join(table),
            })
            return response

    def assess(self, requirement: dict[str, object], *, projection_scope: dict | None = None) -> dict[str, object]:
        from .fund_event_research import FUND_EVENT_KINDS
        from .fund_research import FUND_RESEARCH_KINDS
        from .industry_preparation import INDUSTRY_REPAIR_KINDS

        from .macro_releases import MACRO_KIND

        if requirement.get("kind") == "market_series" and projection_scope is not None:
            if self._series_assessor is None:
                raise ValueError("series assessor is unavailable")
            return self._series_assessor(requirement, projection_scope)
        if requirement.get("kind") == MACRO_KIND and projection_scope is not None:
            if self._macro_release_assessor is None:
                raise ValueError("macro release assessor is unavailable")
            return self._macro_release_assessor(requirement, projection_scope)
        if requirement.get("kind") in FUND_EVENT_KINDS and projection_scope is not None:
            if self._fund_event_assessor is None:
                raise ValueError("fund event conversation assessor is unavailable")
            return self._fund_event_assessor(requirement, projection_scope)
        if requirement.get("kind") in INDUSTRY_REPAIR_KINDS and projection_scope is not None:
            if self._industry_research_assessor is None:
                raise ValueError("SW2021 conversation assessor is unavailable")
            return self._industry_research_assessor(requirement, projection_scope)
        if requirement.get("kind") in FUND_RESEARCH_KINDS and self._fund_research_assessor is not None:
            return self._fund_research_assessor(requirement)
        if requirement.get("kind") == "index_valuation":
            return self.index_indicators.history_assess(requirement)
        if requirement.get("kind") == "index_history":
            from .index_history import validate_index_history_requirement
            frozen = validate_index_history_requirement(requirement)
            with self._transaction() as connection:
                execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                assessment, _ = self._assess_index_history(frozen, connection)
            return assessment
        from .index_snapshot_demand import INDEX_SNAPSHOT_REQUIREMENT, assess_index_snapshot
        if requirement.get("schema_version") == INDEX_SNAPSHOT_REQUIREMENT:
            return assess_index_snapshot(self, requirement)
        if requirement.get("schema_version") not in {SCHEMA_VERSION, RESEARCH_SCHEMA_VERSION, LEGACY_SCHEMA_VERSION}:
            raise ValueError("unsupported market data requirement")
        requires_research_inputs = requirement.get("schema_version") in {SCHEMA_VERSION, RESEARCH_SCHEMA_VERSION}
        declared = requirement.get("declared", {}) if requirement.get("schema_version") == SCHEMA_VERSION else {}
        if not isinstance(declared, dict):
            raise ValueError("declared data requirement is invalid")
        symbols = list(requirement["symbols"])
        sessions = self._execute(
            """SELECT trade_date FROM market_trading_sessions
               WHERE is_open=TRUE AND trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"start": requirement["start_date"], "end": requirement["end_date"]},
        )
        dates = [str(row["trade_date"]) for row in sessions]
        calendar_edges = self._fetch_one(
            """SELECT MIN(trade_date) AS first, MAX(trade_date) AS last, COUNT(*) AS count
               FROM market_trading_sessions WHERE trade_date BETWEEN :start AND :end""",
            {"start": requirement["start_date"], "end": requirement["end_date"]},
        ) or {}
        expected_calendar_days = (
            datetime.strptime(str(requirement["end_date"]), "%Y%m%d")
            - datetime.strptime(str(requirement["start_date"]), "%Y%m%d")
        ).days + 1
        calendar_complete = bool(
            calendar_edges.get("first") and calendar_edges.get("last")
            and str(calendar_edges["first"]) == str(requirement["start_date"])
            and str(calendar_edges["last"]) == str(requirement["end_date"])
            and int(calendar_edges["count"]) == expected_calendar_days
        )
        if len(symbols) * len(dates) > MAX_REQUIRED_CELLS:
            raise ValueError("market data requirement exceeds 50000 symbol-session cells")
        lifecycles = self._execute(
            """SELECT symbol, list_date, delist_date FROM security_master_snapshot_members
               WHERE snapshot_id=:snapshot AND symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))""",
            {"snapshot": requirement["security_master_snapshot_id"], "symbols": symbols},
        )
        lifecycle = {str(row["symbol"]): row for row in lifecycles}
        bars = self._execute(
            """SELECT symbol, trade_date, content_sha256 FROM market_daily_bars WHERE symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))
               AND trade_date BETWEEN :start AND :end AND data_source='tushare'""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        bar_keys = {(str(row["symbol"]), str(row["trade_date"])) for row in bars}
        bar_hashes = {
            (str(row["symbol"]), str(row["trade_date"])): str(row["content_sha256"]) for row in bars
        }
        statuses = self._execute(
            """SELECT symbol, trade_date, is_suspended, pre_close, up_limit, down_limit,
                      content_sha256 FROM market_daily_status WHERE symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))
               AND trade_date BETWEEN :start AND :end AND data_source='tushare'""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        status_map = {(str(row["symbol"]), str(row["trade_date"])): row for row in statuses}
        factors = self._execute(
            """SELECT symbol, trade_date, adj_factor, data_source, provenance_json, content_sha256
               FROM market_adjustment_factors WHERE symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))
               AND trade_date BETWEEN :start AND :end""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        factor_map = {(str(row["symbol"]), str(row["trade_date"])): row for row in factors}
        supplement_rows = self._execute(
            """SELECT trade_date, adjustment_complete, corporate_actions_complete, content_sha256
               FROM market_session_supplement_completeness
               WHERE trade_date BETWEEN :start AND :end""",
            {"start": requirement["start_date"], "end": requirement["end_date"]},
        )
        supplements = {str(row["trade_date"]): row for row in supplement_rows}
        action_rows = self._execute(
            """SELECT symbol, end_date, ex_date, announcement_date,
                      implementation_announcement_date, record_date, pay_date, share_listing_date,
                      cash_dividend_per_share, cash_dividend_gross, share_ratio, data_source,
                      provenance_json, content_sha256
               FROM market_corporate_actions WHERE symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))
               AND ex_date BETWEEN :start AND :end ORDER BY ex_date, symbol, end_date""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        scoped_rows = self._execute(
            """SELECT symbol,trade_date,adjustment_complete,corporate_actions_complete,
                      factor_row_count,corporate_action_row_count,content_sha256,
                      source_bundle_sha256,source_completeness_json
               FROM market_symbol_supplement_completeness
               WHERE symbol IN (SELECT jsonb_array_elements_text(:symbols))
                 AND trade_date BETWEEN :start AND :end""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        factor_rows_by_scope: dict[tuple[str, str], list[dict[str, object]]] = {}
        factor_hash_valid: dict[tuple[str, str], bool] = {}
        for row in factors:
            key = (str(row["symbol"]), str(row["trade_date"]))
            factor_rows_by_scope.setdefault(key, []).append(row)
            try:
                computed_hash = _hash(_factor_document(row))
            except (KeyError, TypeError, ValueError):
                computed_hash = ""
            factor_hash_valid[key] = computed_hash == str(row["content_sha256"])
        action_rows_by_scope: dict[tuple[str, str], list[dict[str, object]]] = {}
        action_hash_valid: dict[tuple[str, str], bool] = {}
        for row in action_rows:
            key = (str(row["symbol"]), str(row["ex_date"]))
            action_rows_by_scope.setdefault(key, []).append(row)
            try:
                computed_hash = _hash(_action_document(row))
            except (KeyError, TypeError, ValueError):
                computed_hash = ""
            action_hash_valid[key] = action_hash_valid.get(key, True) and (
                computed_hash == str(row["content_sha256"])
            )

        valid_scoped_supplements: dict[tuple[str, str], dict[str, object]] = {}
        for row in scoped_rows:
            key = (str(row["symbol"]), str(row["trade_date"]))
            source_proof_raw = row.get("source_completeness_json")
            try:
                source_proof = _normalized_source_completeness(
                    source_proof_raw, trade_date=key[1],
                )
            except (TypeError, ValueError):
                continue
            target_factors = factor_rows_by_scope.get(key, [])
            target_actions = action_rows_by_scope.get(key, [])
            if (
                row["adjustment_complete"] is not True
                or row["corporate_actions_complete"] is not True
                or int(row["factor_row_count"]) != len(target_factors)
                or int(row["corporate_action_row_count"]) != len(target_actions)
                or not factor_hash_valid.get(key, True)
                or not action_hash_valid.get(key, True)
            ):
                continue
            source_bundle_sha256 = str(row["source_bundle_sha256"])
            if not _SHA256.fullmatch(source_bundle_sha256):
                continue
            computed_scope_hash = _scoped_completeness_hash(
                symbol=key[0], trade_date=key[1],
                source_bundle_sha256=source_bundle_sha256,
                source_completeness=source_proof,
                factor_hashes=[str(item["content_sha256"]) for item in target_factors],
                action_hashes=[str(item["content_sha256"]) for item in target_actions],
            )
            if computed_scope_hash == str(row["content_sha256"]):
                valid_scoped_supplements[key] = row
        benchmark_symbol = declared.get("benchmark")
        benchmark_rows = self._execute(
            """SELECT trade_date,content_sha256 FROM market_index_daily
               WHERE index_symbol=:symbol AND trade_date BETWEEN :start AND :end""",
            {"symbol": benchmark_symbol, "start": requirement["start_date"], "end": requirement["end_date"]},
        ) if benchmark_symbol else []
        benchmark_map = {str(row["trade_date"]): row for row in benchmark_rows}
        missing_dates: set[str] = set()
        missing: list[dict[str, str]] = []
        index_valuation = declared.get("index_valuation")
        valuation_evidence: dict[str, object] = {}
        if index_valuation is not None:
            from .index_valuation import build_index_valuation_requirement

            if not isinstance(index_valuation, dict):
                raise ValueError("declared index_valuation is invalid")
            valuation_requirement = build_index_valuation_requirement(
                [index_valuation.get("index_symbol")], requirement["start_date"],
                requirement["end_date"], index_valuation.get("fields"),
            )
            valuation_assessment = self.index_indicators.history_assess(valuation_requirement)
            valuation_evidence = {
                "index_valuation_requirement_sha256": valuation_requirement["requirement_sha256"],
                "index_valuation_state": valuation_assessment["state"],
                "index_valuation_data_version_sha256": valuation_assessment["ready_input_sha256"],
            }
            for item in valuation_assessment["missing"]:
                dataset = (
                    "index_daily_basic_fields" if item["reason"] == "index_daily_basic_fields_missing"
                    else item["dataset"]
                )
                missing.append({
                    "symbol": item.get("symbol", "*"), "trade_date": item["trade_date"], "dataset": dataset,
                })
                missing_dates.add(item["trade_date"])
        daily_basic_fields = list(declared.get("daily_basic", []))
        daily_basic_rows = self._execute(
            """SELECT symbol,trade_date,content_sha256 FROM market_daily_basic
               WHERE symbol IN (SELECT jsonb_array_elements_text(:symbols))
                 AND trade_date BETWEEN :start AND :end""",
            {"symbols": symbols, "start": requirement["start_date"], "end": requirement["end_date"]},
        ) if daily_basic_fields else []
        daily_basic_map = {(str(row["symbol"]), str(row["trade_date"])): row for row in daily_basic_rows}
        basic_complete = {
            str(row["trade_date"]): row for row in self._execute(
                """SELECT trade_date,content_sha256 FROM market_daily_basic_completeness
                   WHERE trade_date BETWEEN :start AND :end""",
                {"start": requirement["start_date"], "end": requirement["end_date"]},
            )
        } if daily_basic_fields else {}
        index_universe = declared.get("index_universe")
        weight_periods = list(requirement.get("index_weight_periods", []))
        weight_completeness = {
            str(row["period"]): row for row in self._execute(
                """SELECT period,content_sha256 FROM market_index_weight_completeness
                   WHERE index_symbol=:symbol AND period IN
                     (SELECT jsonb_array_elements_text(:periods))""",
                {"symbol": index_universe, "periods": weight_periods},
            )
        } if index_universe else {}
        weight_rows = self._execute(
            """SELECT constituent_symbol,snapshot_date,content_sha256 FROM market_index_weights
               WHERE index_symbol=:symbol AND snapshot_date<=:end ORDER BY snapshot_date,constituent_symbol""",
            {"symbol": index_universe, "end": requirement["end_date"]},
        ) if index_universe else []
        fundamental_fields = list(declared.get("fundamentals", []))
        financial_complete = {
            str(row["symbol"]): row for row in self._execute(
                """SELECT symbol,content_sha256 FROM market_financial_indicator_completeness
                   WHERE symbol IN (SELECT jsonb_array_elements_text(:symbols))
                     AND report_start_date=:start AND report_end_date=:end""",
                {"symbols": symbols, "start": requirement.get("financial_report_start_date"),
                 "end": requirement.get("financial_report_end_date")},
            )
        } if fundamental_fields else {}
        ready_cells: list[dict[str, object]] = []
        effective_supplements: dict[tuple[str, str], dict[str, object]] = {}
        incomplete_action_cells: set[tuple[str, str]] = set()
        for symbol in symbols:
            for trade_date in dates:
                global_proof = supplements.get(trade_date)
                scoped_proof = valid_scoped_supplements.get((str(symbol), trade_date))
                adjustment_proof = (
                    global_proof if global_proof is not None and global_proof["adjustment_complete"]
                    else scoped_proof if scoped_proof is not None and scoped_proof["adjustment_complete"]
                    else None
                )
                action_proof = (
                    global_proof if global_proof is not None and global_proof["corporate_actions_complete"]
                    else scoped_proof if scoped_proof is not None and scoped_proof["corporate_actions_complete"]
                    else None
                )
                if adjustment_proof is not None and action_proof is not None:
                    if adjustment_proof is action_proof:
                        supplement_sha256 = str(adjustment_proof["content_sha256"])
                    else:
                        supplement_sha256 = _hash({
                            "adjustment": str(adjustment_proof["content_sha256"]),
                            "corporate_actions": str(action_proof["content_sha256"]),
                        })
                else:
                    supplement_sha256 = None
                effective_supplements[(str(symbol), trade_date)] = {
                    "adjustment_complete": adjustment_proof is not None,
                    "corporate_actions_complete": action_proof is not None,
                    "content_sha256": supplement_sha256,
                }
                if requires_research_inputs and action_proof is None:
                    incomplete_action_cells.add((str(symbol), trade_date))
        if requires_research_inputs:
            incomplete_action_dates = sorted({date for _, date in incomplete_action_cells})
            for trade_date in incomplete_action_dates:
                uncovered_symbols = sorted(
                    symbol for symbol in symbols if (str(symbol), trade_date) in incomplete_action_cells
                )
                if len(uncovered_symbols) == len(symbols):
                    missing.append({"symbol": "*", "trade_date": trade_date, "dataset": "corporate_actions"})
                else:
                    missing.extend(
                        {"symbol": symbol, "trade_date": trade_date, "dataset": "corporate_actions"}
                        for symbol in uncovered_symbols
                    )
                missing_dates.add(trade_date)
        if benchmark_symbol:
            for trade_date in dates:
                if trade_date not in benchmark_map:
                    missing.append({"symbol": str(benchmark_symbol), "trade_date": trade_date, "dataset": "index_daily"})
                    missing_dates.add(trade_date)
        if index_universe:
            for period in weight_periods:
                if period not in weight_completeness:
                    missing.append({"symbol": str(index_universe), "trade_date": period, "dataset": "index_weights"})
            snapshots = sorted({str(row["snapshot_date"]) for row in weight_rows})
            for trade_date in dates:
                if not any(snapshot <= trade_date for snapshot in snapshots):
                    missing.append({"symbol": str(index_universe), "trade_date": trade_date, "dataset": "index_membership"})
                    missing_dates.add(trade_date)
        if fundamental_fields:
            for symbol in symbols:
                if symbol not in financial_complete:
                    missing.append({"symbol": symbol, "trade_date": "*", "dataset": "financial_indicators"})
        for symbol in symbols:
            life = lifecycle.get(symbol)
            if life is None:
                missing.append({"symbol": symbol, "trade_date": "*", "dataset": "security_lifecycle"})
                continue
            for trade_date in dates:
                delist_date = life.get("delist_date")
                if trade_date < str(life["list_date"]) or (
                    delist_date and trade_date >= str(delist_date)
                ):
                    continue
                status = status_map.get((symbol, trade_date))
                supplement = effective_supplements.get((str(symbol), trade_date))
                if (str(symbol), trade_date) in incomplete_action_cells:
                    continue
                if status is None:
                    missing.append({"symbol": symbol, "trade_date": trade_date, "dataset": "trading_status"})
                    missing_dates.add(trade_date)
                    continue
                if not status["is_suspended"] and (symbol, trade_date) not in bar_keys:
                    missing.append({"symbol": symbol, "trade_date": trade_date, "dataset": "stock_daily"})
                    missing_dates.add(trade_date)
                    continue
                if not status["is_suspended"] and (status["up_limit"] is None or status["down_limit"] is None):
                    missing.append({"symbol": symbol, "trade_date": trade_date, "dataset": "price_limits"})
                    missing_dates.add(trade_date)
                    continue
                factor = factor_map.get((symbol, trade_date))
                if requires_research_inputs and not status["is_suspended"] and (
                    supplement is None or not supplement["adjustment_complete"] or factor is None
                ):
                    missing.append({"symbol": symbol, "trade_date": trade_date, "dataset": "adjustment_factors"})
                    missing_dates.add(trade_date)
                    continue
                if daily_basic_fields and not status["is_suspended"] and (
                    trade_date not in basic_complete or (symbol, trade_date) not in daily_basic_map
                ):
                    missing.append({"symbol": symbol, "trade_date": trade_date, "dataset": "daily_basic"})
                    missing_dates.add(trade_date)
                    continue
                ready_cells.append({
                    "symbol": symbol, "trade_date": trade_date,
                    "status_sha256": status["content_sha256"],
                    "bar_sha256": bar_hashes.get((symbol, trade_date)),
                    "factor_sha256": factor.get("content_sha256") if factor else None,
                    "supplement_sha256": supplement.get("content_sha256") if supplement else None,
                    "daily_basic_sha256": (
                        daily_basic_map[(symbol, trade_date)]["content_sha256"]
                        if (symbol, trade_date) in daily_basic_map else None
                    ),
                })
        if not calendar_complete:
            missing.insert(0, {"symbol": "*", "trade_date": "*", "dataset": "trading_calendar"})
        missing_by_dataset: dict[str, int] = {}
        for item in missing:
            dataset = str(item["dataset"])
            missing_by_dataset[dataset] = missing_by_dataset.get(dataset, 0) + 1
        full_session_datasets = {"trading_status", "stock_daily", "price_limits", "daily_basic"}
        full_session_dates = {
            str(item["trade_date"]) for item in missing
            if item["dataset"] in full_session_datasets and item["trade_date"] != "*"
        }
        supplement_dates = {
            str(item["trade_date"]) for item in missing
            if item["dataset"] in {"corporate_actions", "adjustment_factors"}
            and item["trade_date"] != "*"
        } - full_session_dates
        state = "ready" if not missing else "missing" if not ready_cells else "partial"
        ready_identity = None if missing else _hash({
            "requirement_sha256": requirement["requirement_sha256"], "cells": ready_cells,
            "corporate_actions": [str(row["content_sha256"]) for row in action_rows],
            "benchmark": [str(row["content_sha256"]) for row in benchmark_rows],
            "index_valuation": [],
            **valuation_evidence,
            "index_weights": [str(row["content_sha256"]) for row in weight_rows],
            "financial_completeness": [str(row["content_sha256"]) for row in financial_complete.values()],
        })
        return {
            "schema_version": "market-data-readiness.v1", "state": state,
            "required_session_count": len(dates), "required_cell_count": len(ready_cells) + len(missing),
            "missing_count": len(missing), "missing": missing[:200],
            "missing_by_dataset": missing_by_dataset,
            "missing_trade_dates": sorted(missing_dates),
            "repair_plan": {
                "session_supplements": sorted(supplement_dates),
                "full_sessions": sorted(full_session_dates),
            },
            "calendar_complete": calendar_complete,
            "ready_input_sha256": ready_identity,
            **valuation_evidence,
        }

    def _load_approved_index_valuation(
        self, requirement: dict[str, object], declared: dict[str, object], *,
        valuation_requirements: list[dict[str, object]] | None = None,
        readiness_assessments: list[dict[str, object]] | None = None,
    ) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
        """Load one verified CSI 500 valuation version and its used series."""
        from .index_valuation import build_index_valuation_requirement

        raw_scope = declared.get("index_valuation")
        if not isinstance(raw_scope, dict):
            raise ValueError("declared index_valuation is invalid")
        symbol = str(raw_scope.get("index_symbol", "")).strip().upper()
        fields = raw_scope.get("fields")
        if symbol != "000905.SH" or not isinstance(fields, list):
            raise ValueError("declared index_valuation is outside the approved scope")
        frozen = build_index_valuation_requirement(
            [symbol], requirement["start_date"], requirement["end_date"], fields,
        )
        with self.index_indicators._transaction() as connection:
            execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            assessment, verified_rows = self.index_indicators._history_assess_in_connection(
                frozen, connection,
            )
            if valuation_requirements is not None or readiness_assessments is not None:
                if (
                    not isinstance(valuation_requirements, list)
                    or not isinstance(readiness_assessments, list)
                    or len(valuation_requirements) != len(readiness_assessments)
                ):
                    raise ValueError("partitioned index valuation readiness proof is incomplete")
                for partition, prior in zip(valuation_requirements, readiness_assessments):
                    if not isinstance(prior, dict):
                        raise ValueError("partitioned index valuation readiness proof is invalid")
                    partition_requirement = build_index_valuation_requirement(
                        [symbol], partition["start_date"], partition["end_date"], fields,
                    )
                    if prior.get("index_valuation_requirement_sha256") != partition_requirement["requirement_sha256"]:
                        raise ValueError("partitioned index valuation requirement changed before freezing")
                    current, _ = self.index_indicators._history_assess_in_connection(
                        partition_requirement, connection,
                    )
                    if (
                        current.get("state") != prior.get("index_valuation_state")
                        or current.get("ready_input_sha256")
                        != prior.get("index_valuation_data_version_sha256")
                    ):
                        raise MarketReadinessVersionChanged(
                            "index valuation source version changed after readiness"
                        )
        data_version = assessment.get("ready_input_sha256")
        if assessment.get("state") != "ready" or not isinstance(data_version, str):
            raise MarketReadinessVersionChanged("verified index valuation input changed before freezing")
        expected_rows = int(assessment.get("required_session_count") or 0)
        if expected_rows < 1 or len(verified_rows) != expected_rows:
            raise ValueError("verified index valuation input contains no sessions")

        valuation_by_date: dict[str, dict[str, object]] = {}
        used_rows: list[dict[str, object]] = []
        canonical_fields = list(frozen["fields"])
        for row in verified_rows:
            trade_date = str(row.get("trade_date", ""))
            values = row.get("values")
            units = row.get("units")
            if (
                row.get("index_symbol") != symbol or row.get("data_source") != "tushare"
                or not re.fullmatch(r"[0-9]{8}", trade_date)
                or not isinstance(values, dict) or not isinstance(units, dict)
                or trade_date in valuation_by_date
            ):
                raise ValueError("verified index valuation row is invalid")
            selected_values: dict[str, object] = {}
            selected_units: dict[str, object] = {}
            for field in canonical_fields:
                value = values.get(field)
                if (
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise ValueError("verified index valuation row has a missing field")
                selected_values[field] = float(value)
                selected_units[field] = units.get(field)
            row_hash = row.get("content_sha256")
            if not isinstance(row_hash, str) or not _SHA256.fullmatch(row_hash):
                raise ValueError("verified index valuation row hash is invalid")
            valuation_by_date[trade_date] = selected_values
            used_rows.append({
                "symbol": symbol, "trade_date": trade_date,
                "values": selected_values, "units": selected_units,
                "data_source": "tushare", "content_sha256": row_hash,
            })
        used_rows.sort(key=lambda item: str(item["trade_date"]))
        if len(valuation_by_date) != expected_rows:
            raise ValueError("verified index valuation rows contain duplicate sessions")
        proof = {
            "schema_version": "index-valuation-input-proof.v1",
            "index_symbol": symbol,
            "fields": canonical_fields,
            "requirement_sha256": frozen["requirement_sha256"],
            "data_version_sha256": data_version,
            "input_sha256": _hash({
                "schema_version": "index-valuation-used-input.v1",
                "requirement_sha256": frozen["requirement_sha256"],
                "data_version_sha256": data_version,
                "rows": used_rows,
            }),
        }
        return valuation_by_date, proof

    def list_ready_bars(
        self, requirement: dict[str, object], *, row_limit: int = MAX_REQUIRED_CELLS + 1,
    ) -> list[dict[str, Any]]:
        if not 1 <= row_limit <= AGGREGATE_ROW_LIMIT:
            raise ValueError("ready input row limit is invalid")
        return self._execute(
            """SELECT b.symbol, b.trade_date, b.open, b.high, b.low, b.close,
                      COALESCE(b.pre_close, s.pre_close) AS pre_close, b.volume, b.amount,
                      s.is_suspended, s.up_limit, s.down_limit, f.adj_factor,
                      db.values_json AS daily_basic_values
               FROM market_daily_bars b JOIN market_daily_status s
                 ON s.symbol=b.symbol AND s.trade_date=b.trade_date
               LEFT JOIN market_adjustment_factors f
                 ON f.symbol=b.symbol AND f.trade_date=b.trade_date
               LEFT JOIN market_daily_basic db
                 ON db.symbol=b.symbol AND db.trade_date=b.trade_date
               WHERE b.symbol IN (SELECT jsonb_array_elements_text(:symbols))
                 AND b.trade_date BETWEEN :start AND :end
               ORDER BY b.trade_date, b.symbol LIMIT :row_limit""",
            {"symbols": requirement["symbols"], "start": requirement["start_date"],
             "end": requirement["end_date"], "row_limit": row_limit},
        )

    def build_ready_input(
        self, requirement: dict[str, object], *, row_limit: int = MAX_REQUIRED_CELLS + 1,
        valuation_requirements: list[dict[str, object]] | None = None,
        readiness_assessments: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        rows = self.list_ready_bars(requirement, row_limit=row_limit)
        if len(rows) >= row_limit:
            raise ValueError("ready input exceeds its bounded row limit")
        legacy = requirement.get("schema_version") == LEGACY_SCHEMA_VERSION
        declared = requirement.get("declared", {}) if requirement.get("schema_version") == SCHEMA_VERSION else {}
        if not isinstance(declared, dict):
            declared = {}
        daily_basic_fields = list(declared.get("daily_basic", []))
        fundamental_fields = list(declared.get("fundamentals", []))
        index_universe = declared.get("index_universe")
        valuation_by_date: dict[str, dict[str, object]] = {}
        index_valuation_proof: dict[str, object] | None = None
        index_valuation = declared.get("index_valuation")
        if index_valuation is not None:
            valuation_by_date, index_valuation_proof = self._load_approved_index_valuation(
                requirement, declared, valuation_requirements=valuation_requirements,
                readiness_assessments=readiness_assessments,
            )
        valuation_fields = (
            list(index_valuation.get("fields", [])) if isinstance(index_valuation, dict) else []
        )
        anchors: dict[str, float] = {}
        for row in rows:
            anchors[str(row["symbol"])] = float(row.get("adj_factor") or 1.0)
        raw_bars: list[dict[str, object]] = []
        research_bars: list[dict[str, object]] = []
        research_multipliers: list[float] = []
        for row in rows:
            symbol = str(row["symbol"])
            date = str(row["trade_date"])
            rendered = f"{date[:4]}-{date[4:6]}-{date[6:8]}"
            raw = {
                "symbol": symbol, "trade_date": rendered,
                "open": row["open"], "high": row["high"], "low": row["low"], "close": row["close"],
                "prev_close": row.get("pre_close"), "volume": row.get("volume") or 0,
                "is_suspended": bool(row.get("is_suspended")),
                "up_limit": row.get("up_limit"), "down_limit": row.get("down_limit"),
                # ADR-0028: carry the frozen absolute adjustment factor (the same
                # persisted ``adj_factor`` used to derive the adjusted research
                # prices) so snapshot normalization can distinguish a legitimate
                # ex-dividend ``prev_close`` step from an inconsistent row.
                "adjustment_factor": row.get("adj_factor"),
            }
            raw_bars.append(raw)
            multiplier = 1.0 if legacy else float(row["adj_factor"]) / anchors[symbol]
            adjusted = dict(raw)
            for field in ("open", "high", "low", "close", "prev_close", "up_limit", "down_limit"):
                if adjusted.get(field) is not None:
                    adjusted[field] = round(float(adjusted[field]) * multiplier, 8)
            basic_values = row.get("daily_basic_values")
            if not isinstance(basic_values, dict):
                basic_values = {}
            for field in daily_basic_fields:
                adjusted[f"daily_basic__{field}"] = basic_values.get(field)
            if index_valuation_proof is not None:
                valuation_values = valuation_by_date.get(date)
                if not isinstance(valuation_values, dict):
                    raise ValueError("verified index valuation input does not cover a research bar date")
                for field in valuation_fields:
                    adjusted[f"index_daily_basic__{field}"] = valuation_values[field]
            research_bars.append(adjusted)
            research_multipliers.append(multiplier)
        actions = self._execute(
            """SELECT symbol, end_date, announcement_date, implementation_announcement_date,
                      record_date, ex_date, pay_date, share_listing_date,
                      cash_dividend_per_share, cash_dividend_gross, share_ratio, content_sha256
               FROM market_corporate_actions WHERE symbol IN
                 (SELECT jsonb_array_elements_text(:symbols))
                 AND ex_date BETWEEN :start AND :end ORDER BY ex_date, symbol, end_date""",
            {"symbols": requirement["symbols"], "start": requirement["start_date"], "end": requirement["end_date"]},
        )
        normalized_actions = []
        for row in actions:
            item = dict(row)
            for field in ("announcement_date", "implementation_announcement_date", "record_date", "ex_date", "pay_date", "share_listing_date"):
                value = item.get(field)
                if value:
                    item[field] = f"{str(value)[:4]}-{str(value)[4:6]}-{str(value)[6:8]}"
            if not legacy:
                normalized_actions.append(item)
        weight_rows = self._execute(
            """SELECT constituent_symbol,snapshot_date,weight,content_sha256
               FROM market_index_weights WHERE index_symbol=:symbol AND snapshot_date<=:end
               ORDER BY snapshot_date,constituent_symbol""",
            {"symbol": index_universe, "end": requirement["end_date"]},
        ) if index_universe else []
        snapshots: dict[str, set[str]] = {}
        for row in weight_rows:
            snapshots.setdefault(str(row["snapshot_date"]), set()).add(str(row["constituent_symbol"]))
        snapshot_dates = sorted(snapshots)
        financial_rows = self._execute(
            """SELECT symbol,end_date,announcement_date,effective_date,values_json,content_sha256
               FROM market_financial_indicators
               WHERE symbol IN (SELECT jsonb_array_elements_text(:symbols))
                 AND effective_date<=:end ORDER BY symbol,effective_date,end_date,announcement_date""",
            {"symbols": requirement["symbols"], "end": requirement["end_date"]},
        ) if fundamental_fields else []
        financial_by_symbol: dict[str, list[dict[str, Any]]] = {}
        for row in financial_rows:
            financial_by_symbol.setdefault(str(row["symbol"]), []).append(row)
        for adjusted in research_bars:
            compact_date = str(adjusted["trade_date"]).replace("-", "")
            if index_universe:
                candidates = [date for date in snapshot_dates if date <= compact_date]
                snapshot_date = candidates[-1] if candidates else ""
                adjusted["is_universe_member"] = bool(
                    snapshot_date and str(adjusted["symbol"]) in snapshots[snapshot_date]
                )
            if fundamental_fields:
                candidates = [
                    row for row in financial_by_symbol.get(str(adjusted["symbol"]), [])
                    if str(row["effective_date"]) <= compact_date
                ]
                chosen = max(
                    candidates,
                    key=lambda row: (str(row["end_date"]), str(row["announcement_date"])),
                    default=None,
                )
                values = chosen.get("values_json", {}) if chosen is not None else {}
                if not isinstance(values, dict):
                    values = {}
                for field in fundamental_fields:
                    adjusted[f"fina_indicator__{field}"] = values.get(field)
        benchmark_symbol = declared.get("benchmark")
        benchmark_rows = self._execute(
            """SELECT index_symbol,trade_date,open,high,low,close,pre_close,volume,amount,content_sha256
               FROM market_index_daily WHERE index_symbol=:symbol
                 AND trade_date BETWEEN :start AND :end ORDER BY trade_date""",
            {"symbol": benchmark_symbol, "start": requirement["start_date"], "end": requirement["end_date"]},
        ) if benchmark_symbol else []
        benchmark = [
            {
                "symbol": str(row["index_symbol"]),
                "trade_date": f"{str(row['trade_date'])[:4]}-{str(row['trade_date'])[4:6]}-{str(row['trade_date'])[6:8]}",
                "open": row["open"], "high": row["high"], "low": row["low"],
                "close": row["close"], "prev_close": row.get("pre_close"),
                "volume": row.get("volume") or 0, "amount": row.get("amount") or 0,
            }
            for row in benchmark_rows
        ]
        identity_document: dict[str, object] = {
            "raw_bars": raw_bars, "research_bars": research_bars,
            "adjustment_factors": [
                {"symbol": str(row["symbol"]), "trade_date": str(row["trade_date"]),
                 "adj_factor": float(row.get("adj_factor") or 1.0)}
                for row in rows
            ],
            "corporate_actions": normalized_actions,
            "declared": declared, "research_bars_with_declared_inputs": research_bars,
            "benchmark": benchmark,
            "index_weight_hashes": [str(row["content_sha256"]) for row in weight_rows],
            "financial_hashes": [str(row["content_sha256"]) for row in financial_rows],
        }
        if index_valuation_proof is not None:
            identity_document["index_valuation_proof"] = index_valuation_proof
        identity = _hash(identity_document)
        adjustment_factors = [
            {
                "symbol": str(row["symbol"]),
                "trade_date": f"{str(row['trade_date'])[:4]}-{str(row['trade_date'])[4:6]}-{str(row['trade_date'])[6:8]}",
                "adjustment_factor": float(row.get("adj_factor") or 1.0),
            }
            for row in rows
        ]
        return {"bars": raw_bars, "research_bars": research_bars,
                "research_multipliers": research_multipliers,
                "adjustment_factors": adjustment_factors,
                "corporate_actions": normalized_actions, "benchmark": benchmark,
                "declared": declared, "research_view_sha256": identity,
                **({"index_valuation_proof": index_valuation_proof}
                   if index_valuation_proof is not None else {})}

    def build_partitioned_ready_input(
        self, requirements: list[dict[str, object]], *, row_limit: int = AGGREGATE_ROW_LIMIT,
        valuation_requirements: list[dict[str, object]] | None = None,
        readiness_assessments: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        """Build one continuous research view after bounded partitions are verified."""
        if not requirements or len(requirements) > 32:
            raise ValueError("market preparation partition plan is invalid")
        first = requirements[0]
        symbols = first.get("symbols")
        declared = first.get("declared", {})
        for requirement in requirements:
            if requirement.get("symbols") != symbols or requirement.get("declared", {}) != declared:
                raise ValueError("market preparation partitions do not share one frozen scope")
        ordered = sorted(requirements, key=lambda item: str(item.get("start_date")))
        for previous, current in zip(ordered, ordered[1:]):
            if str(previous.get("end_date")) >= str(current.get("start_date")):
                raise ValueError("market preparation partitions overlap")
        aggregate = dict(first)
        aggregate["start_date"] = ordered[0]["start_date"]
        aggregate["end_date"] = ordered[-1]["end_date"]
        if valuation_requirements is None and readiness_assessments is None:
            return self.build_ready_input(aggregate, row_limit=row_limit)
        if (
            not isinstance(valuation_requirements, list)
            or not isinstance(readiness_assessments, list)
            or len(valuation_requirements) != len(readiness_assessments)
        ):
            raise ValueError("partitioned market readiness proofs are incomplete")
        by_requirement = {
            str(item["requirement_sha256"]): (item, assessment)
            for item, assessment in zip(valuation_requirements, readiness_assessments)
        }
        try:
            ordered_proofs = [
                by_requirement[str(item["requirement_sha256"])] for item in ordered
            ]
        except KeyError as error:
            raise ValueError("partitioned market readiness proof does not match its requirements") from error
        return self.build_ready_input(
            aggregate, row_limit=row_limit,
            valuation_requirements=[item for item, _ in ordered_proofs],
            readiness_assessments=[assessment for _, assessment in ordered_proofs],
        )
