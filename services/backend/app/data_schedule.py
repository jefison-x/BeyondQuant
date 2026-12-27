"""Durable, explicitly enabled admin schedule with one fenced refresh per deployment."""
from contextlib import asynccontextmanager
from uuid import uuid4
import logging

import anyio

from .db import execute, fetch_one, PgStoreMixin
from .workspace_reset_retention import retention_lifespan


class ScheduleStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS data_center_schedule(
           singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),
           author TEXT NOT NULL, enabled BOOLEAN NOT NULL, interval_hours INT NOT NULL CHECK(interval_hours IN (6,12,24)),
           next_run_at TIMESTAMPTZ, last_status TEXT, generation TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS data_center_schedule_history(
           generation TEXT PRIMARY KEY, actor TEXT NOT NULL, enabled BOOLEAN NOT NULL, interval_hours INT NOT NULL,
           changed_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    ]

    def current(self):
        return self._fetch_one("""SELECT enabled,interval_hours,last_status,next_run_at
            FROM data_center_schedule WHERE singleton""") or dict(
                enabled=False,interval_hours=24,last_status=None,next_run_at=None)

    def configure(self, actor, payload):
        if (set(payload) != {"enabled","interval_hours"} or type(payload["enabled"]) is not bool
                or type(payload["interval_hours"]) is not int or payload["interval_hours"] not in (6,12,24)):
            raise ValueError("invalid sync schedule")
        params = dict(payload, actor=actor,generation=uuid4().hex)
        with self._transaction() as conn:
            execute(conn, """INSERT INTO data_center_schedule_history(generation,actor,enabled,interval_hours)
                VALUES (:generation,:actor,:enabled,:interval_hours)""", params)
            return fetch_one(conn, """INSERT INTO data_center_schedule
                (author,enabled,interval_hours,next_run_at,generation)
                VALUES (:actor,:enabled,:interval_hours,
                    CASE WHEN :enabled THEN now()+make_interval(hours=>:interval_hours) END,:generation)
                ON CONFLICT(singleton) DO UPDATE SET author=excluded.author,enabled=excluded.enabled,
                interval_hours=excluded.interval_hours,next_run_at=excluded.next_run_at,generation=excluded.generation,
                last_status=NULL RETURNING enabled,interval_hours,last_status,next_run_at""", params)

    def claim(self):
        with self._transaction() as conn:
            execute(conn, "SELECT pg_advisory_xact_lock(14820261226)")
            row = fetch_one(conn, """SELECT * FROM data_center_schedule WHERE enabled AND next_run_at<=now()
                                     FOR UPDATE SKIP LOCKED""")
            if not row:
                return
            if not fetch_one(conn, """SELECT 1 FROM users WHERE username=:actor AND role='admin'
                                  AND status='active' FOR SHARE""", {"actor":row["author"]}):
                execute(conn, """UPDATE data_center_schedule SET enabled=false,next_run_at=NULL,last_status='denied'""")
                return
            if fetch_one(conn, """SELECT 1 FROM macro_update_tasks WHERE status='running'
                                  AND started_at > now()-interval '30 minutes'"""):
                return
            execute(conn,"""UPDATE macro_update_tasks SET status='interrupted',finished_at=now() WHERE status='running'""")
            task = dict(task_id=uuid4().hex,actor=row["author"],generation=row["generation"])
            execute(conn,"""INSERT INTO macro_update_tasks(task_id,actor,status) VALUES (:task_id,:actor,'running')""",task)
            execute(conn,"""UPDATE data_center_schedule SET last_status='running',next_run_at=now()+interval '30 minutes'""")
            return task

    def tick(self, run):
        task = self.claim()
        if not task:
            return
        status = run(task["task_id"], task["actor"], False)
        self._execute("""UPDATE data_center_schedule SET last_status=:status,
            next_run_at=now()+make_interval(hours=>interval_hours) WHERE generation=:generation AND enabled
                AND NOT EXISTS (SELECT 1 FROM macro_update_tasks WHERE task_id=:task_id AND status='interrupted')""",
                      dict(task,status=status))


@asynccontextmanager
async def product_lifespan(app):
    async def poll():
        from . import main
        while True:
            await anyio.sleep(30)
            try:
                await anyio.to_thread.run_sync(main.schedule_store.tick, main._run_macro_sync)
            except Exception as exc:
                logging.warning("scheduled macro refresh deferred (%s)", type(exc).__name__)

    async with retention_lifespan(app), anyio.create_task_group() as jobs:
        jobs.start_soon(poll)
        try:
            yield
        finally:
            jobs.cancel_scope.cancel()
