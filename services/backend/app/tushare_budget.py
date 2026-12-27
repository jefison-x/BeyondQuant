"""System-wide Tushare pacing and daily counters for the one shared system provider.

Only API names and counters enter the scheduler. Credential-specific evidence
comes separately from the validated response observer, never from a reservation.
"""
from dataclasses import dataclass
from functools import lru_cache
import math
import os

from sqlalchemy.exc import SQLAlchemyError

from .db import PgStoreMixin, execute, fetch_one


@dataclass(frozen=True)
class Budget:
    points: int
    minute: int
    daily: int | None
    interval: float

    @classmethod
    def from_env(cls):
        # https://tushare.pro/document/1?doc_id=290 (regular-data tiers).
        # Keep headroom for timing jitter. An operator override can slow but
        # cannot overrun the configured tier.
        points = int(os.getenv("TUSHARE_POINTS") or "2000")
        override = float(os.getenv("TUSHARE_REQUEST_INTERVAL_SECONDS") or "0")
        if not math.isfinite(override) or not 0 <= override <= 60 or points < 120:
            raise ValueError("Invalid Tushare budget configuration")
        if points >= 5000:
            return cls(points, 500, None, max(0.13, override))
        if points >= 2000:
            return cls(points, 200, 100_000, max(0.34, override))
        return cls(points, 50, 8_000, max(1.3, override))


class DailyLimit(Exception):
    pass


class BudgetStore(PgStoreMixin):
    # One bounded row per API, reset on its first attempt of the Shanghai day.
    SCHEMA_DDL = ["""CREATE TABLE IF NOT EXISTS tushare_budget (
        endpoint TEXT PRIMARY KEY, day DATE NOT NULL, attempts BIGINT NOT NULL,
        next_at TIMESTAMPTZ NOT NULL, retry_at TIMESTAMPTZ
    )"""]

    def claim(self, endpoint: str, rules: Budget) -> float:
        """Commit exactly one attempt or return seconds to wait outside the lock."""
        with self._transaction() as connection:
            execute(connection, "SET LOCAL lock_timeout = '2s'")
            execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended('tushare-budget.v1',0))")
            state = fetch_one(connection, """
                SELECT COALESCE(SUM(attempts) FILTER (
                    WHERE day=(statement_timestamp() AT TIME ZONE 'Asia/Shanghai')::date
                    AND (:combined OR endpoint=:api)),0) AS used,
                    GREATEST(0, EXTRACT(EPOCH FROM (GREATEST(MAX(next_at),
                        MAX(retry_at) FILTER (WHERE endpoint=:api)) - statement_timestamp()))) AS delay
                FROM tushare_budget""", {"api": endpoint, "combined": rules.points < 2000})
            if rules.daily is not None and state["used"] >= rules.daily:
                raise DailyLimit()
            if state["delay"] > 0:
                return float(state["delay"])
            execute(connection, """
                INSERT INTO tushare_budget (endpoint,day,attempts,next_at)
                VALUES (:api,(statement_timestamp() AT TIME ZONE 'Asia/Shanghai')::date,1,
                    statement_timestamp() + :seconds * interval '1 second')
                ON CONFLICT (endpoint) DO UPDATE SET next_at=EXCLUDED.next_at,day=EXCLUDED.day,
                    attempts=CASE WHEN tushare_budget.day=EXCLUDED.day
                        THEN tushare_budget.attempts+1 ELSE 1 END""",
                    {"api": endpoint, "seconds": rules.interval})
            return 0.0

    def cooldown(self, endpoint: str) -> None:
        self._execute("""UPDATE tushare_budget SET retry_at=clock_timestamp()+interval '2 seconds'
                         WHERE endpoint=:api""", {"api": endpoint})

    def usage(self):
        return {r["endpoint"]: r["attempts"] for r in self._execute("""
            SELECT endpoint,attempts FROM tushare_budget
            WHERE day=(now() AT TIME ZONE 'Asia/Shanghai')::date ORDER BY endpoint""")}

    def observations(self, credential):
        return self._execute("""SELECT DISTINCT ON (endpoint) endpoint,status,source,checked_at,row_count
            FROM provider_access_observations WHERE credential_id=:id AND credential_version=:version
            AND checked_at<=now() ORDER BY endpoint,checked_at DESC,observation_id DESC""",
            {"id": credential["credential_id"], "version": credential["version"]})


@lru_cache(maxsize=1)
def shared_store():
    return BudgetStore()


def provider_budget(active, *, admin: bool):
    rules = Budget.from_env()
    result = {
        "schema_version": "provider-budget.v1",
        "profile": f"tushare-personal-{rules.points}",
        "configured_points": rules.points,
        "official_calls_per_minute": rules.minute,
        "official_calls_per_api_per_day": rules.daily if rules.points >= 2000 else None,
        "official_calls_per_day": rules.daily if rules.points < 2000 else None,
        "daily_rows_per_call": 6000,
        "configured_request_interval_seconds": rules.interval,
        "actual_credential_tier_detected": False,
    }
    if admin:
        try:
            store = shared_store()
            result["calls_today"] = store.usage()
            result["interfaces"] = store.observations(active[0]) if len(active) == 1 else []
        except SQLAlchemyError:
            # Never turn missing telemetry into a zero or project database details.
            result["telemetry_unavailable"] = True
    return result
