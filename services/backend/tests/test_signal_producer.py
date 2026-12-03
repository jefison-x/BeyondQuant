from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import main
from app.backtest import (
    BacktestJobStore, BacktestWorker, LocalObjectStore, membership_fingerprint, normalize_signal_snapshot,
    signal_snapshot_content_sha256, snapshot_bars,
)
from app.backtest_task import task_id_from_signal_job
from app.market_data import MarketDataStore
from app.market_automation import MarketAutomationStore
from app.market_readiness import MarketReadinessStore
from app.paper_trading import PaperTradingStore
from app.research import ResearchStore
from app.security_master import SecurityMasterStore
from app.signal_producer import (
    CallableSandboxExecutor, SignalJobStore, SignalProducerCoordinator, prepare_signal_job_input,
    promote_waiting_signal_jobs,
)
from packages.contracts.bars_frame import frame_raw_rows, frame_research_rows
from tests.workspace_helpers import trusted_agent_context
from tests.test_index_indicators import FakeCalendarIndexProvider, provenance, row as valuation_row


pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"), reason="BYQ_DATABASE_URL is not set"
)

SYMBOL = "000001.SZ"


def _headers(owner: str) -> dict[str, str]:
    return trusted_agent_context(
        owner, trace_id=f"trace-{owner}", session_id=f"session-{owner}",
        dsh_run_id=f"run-{owner}",
    )


def _strategy() -> dict[str, object]:
    return {
        "strategy_id": "SignalStrategy",
        "name": "Signal Strategy",
        "category": "momentum",
        "description": "Signal producer fixture",
        "parameters": {"lookback": 2},
        "parameter_schema": {"lookback": {"type": "integer", "minimum": 1}},
        "source_type": "python_script",
        "script": (
            "class CustomStrategy:\n"
            "    def generate_signals(self, data, parameters=None):\n"
            "        return {}\n"
        ),
    }


def _bar(trade_date: str, close: float) -> dict[str, object]:
    return {
        "symbol": SYMBOL, "trade_date": trade_date, "open": close, "high": close,
        "low": close, "close": close, "volume": 1000, "amount": close * 1000,
        "asset_type": "stock", "data_source": "tushare", "provenance": {"source": "fixture"},
    }


def _seed_ready_signal_fixture(monkeypatch, tmp_path, *, valuation: bool = False) -> SimpleNamespace:
    research = ResearchStore()
    paper = PaperTradingStore()
    market = MarketDataStore()
    jobs = SignalJobStore()
    readiness = MarketReadinessStore()
    automation = MarketAutomationStore()
    securities = SecurityMasterStore()
    backtests = BacktestJobStore()
    monkeypatch.setattr(main, "research_store", research)
    monkeypatch.setattr(main, "paper_store", paper)
    monkeypatch.setattr(main, "market_data_store", market)
    monkeypatch.setattr(main, "signal_job_store", jobs)
    monkeypatch.setattr(main, "market_readiness_store", readiness)
    monkeypatch.setattr(main, "market_automation_store", automation)
    monkeypatch.setattr(main, "security_master_store", securities)
    monkeypatch.setattr(main, "backtest_store", backtests)
    monkeypatch.setattr(main, "backtest_objects", LocalObjectStore(tmp_path / "backtest-objects"))
    client = TestClient(main.app)
    client.headers.update(_headers("signal-owner"))

    task = client.post(
        "/v1/research/tasks",
        json={
            "owner_principal": "signal-owner", "title": "Signal task", "objective": "Freeze and run",
            "trace_id": "signal-trace", "idempotency_key": "signal-task-1",
        },
    ).json()
    strategy = _strategy()
    if valuation:
        strategy["data_requirements"] = {"index_valuation": {"index_symbol": "000905.SH", "fields": ["pb"]}}
    draft = client.post(
        "/v1/research/strategies/validate",
        json={
            "task_id": task["task_id"], "strategy": strategy, "trace_id": "signal-trace",
            "idempotency_key": "signal-draft-1",
        },
    ).json()
    version = client.post(
        "/v1/research/strategies/versions",
        json={
            "task_id": task["task_id"], "draft_artifact_id": draft["artifact"]["artifact_id"],
            "trace_id": "signal-trace", "idempotency_key": "signal-version-1",
        },
    ).json()
    pool = client.post(
        "/v1/paper/pools",
        json={"idempotency_key": "test-pool-104", "name": "Signal pool", "pool_type": "custom", "symbols": [SYMBOL]},
    ).json()["pool"]
    market.import_bars([_bar("20260105", 10.0), _bar("20260106", 11.0)])
    securities._execute("""INSERT INTO security_master_snapshots
        (snapshot_id,provider,endpoint,dataset_id,request_fingerprint,statuses_json,row_count,
         retrieved_at,requested_by) VALUES ('sms_fixture','tushare','stock_basic','dataset_fixture',
         'request_fixture','[\"L\"]',1,now(),'test')""")
    securities._execute("""INSERT INTO security_master_snapshot_members
        (snapshot_id,symbol,local_symbol,name,exchange,list_status,list_date,asset_type,content_sha256)
        VALUES ('sms_fixture',:symbol,'000001','Fixture','SZSE','L','19910101','stock','member_sha')""",
        {"symbol": SYMBOL})
    automation._execute("""INSERT INTO market_trading_sessions
        (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
        VALUES ('20260105','SSE',TRUE,'tushare','cal',now(),'cal1',now()),
               ('20260106','SSE',TRUE,'tushare','cal',now(),'cal2',now())""")
    if valuation:
        automation.refresh_calendar(FakeCalendarIndexProvider([]), start_date="20260105", end_date="20260106")
        readiness.index_indicators.import_rows(
            "000905.SH",
            [valuation_row("000905.SH", "20260105", pe=None, pb=1.2), valuation_row("000905.SH", "20260106", pb=1.4)],
            provenance=provenance().as_dict(),
        )
    for date, close, previous in (("20260105", 10.0, 9.5), ("20260106", 11.0, 10.0)):
        readiness._execute("""INSERT INTO market_daily_status
            (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,
             provenance_json,content_sha256,updated_at)
            VALUES (:symbol,:date,FALSE,:close,:up,:down,'tushare','{}',:sha,now())""",
            {"symbol": SYMBOL, "date": date, "close": previous, "up": close * 1.1,
             "down": close * .9, "sha": f"status-{date}"})
        readiness._execute("""INSERT INTO market_adjustment_factors
            (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
            VALUES (:symbol,:date,1,'tushare','{}',:sha,now())""",
            {"symbol": SYMBOL, "date": date, "sha": f"factor-{date}"})
        readiness._execute("""INSERT INTO market_session_supplement_completeness
            (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
             corporate_action_row_count,content_sha256,provenance_json,verified_at)
            VALUES (:date,TRUE,TRUE,1,0,:sha,'{}',now())""",
            {"date": date, "sha": f"supplement-{date}"})
    return SimpleNamespace(
        research=research, paper=paper, market=market, jobs=jobs, readiness=readiness,
        automation=automation, securities=securities, backtests=backtests, client=client,
        task=task, version=version, pool=pool,
    )


@pytest.mark.parametrize("valuation", [False, True], ids=["ordinary", "index-valuation"])
def test_product_request_freezes_inputs_and_coordinator_materializes_snapshot(monkeypatch, tmp_path, valuation) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path, valuation=valuation)
    research, paper, market = fixture.research, fixture.paper, fixture.market
    jobs, readiness = fixture.jobs, fixture.readiness
    client, task, version, pool = fixture.client, fixture.task, fixture.version, fixture.pool
    backtests = fixture.backtests
    request = {
        "task_id": task["task_id"],
        "strategy_version_artifact_id": version["artifact"]["artifact_id"],
        "stock_pool_snapshot_id": pool["snapshot"]["snapshot_id"],
        "start_date": "2026-01-05", "end_date": "2026-01-06",
        "parameters": {"lookback": 2}, "execution": {"lot_size": 100, "max_runtime_seconds": 5},
        "order_quantity": 100, "trace_id": "signal-trace", "idempotency_key": "signal-job-1",
    }
    prepared = client.post(
        "/v1/research/backtest-tasks/prepare",
        json={key: value for key, value in request.items() if key not in {"trace_id", "idempotency_key"}},
    )
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["task"]["phase"] == "prepared"
    assert prepared.json()["task"]["blockers"][0]["code"] == "approval_required"
    assert jobs.list_jobs(trusted_owner="signal-owner")["total"] == 0
    approval_request = {
        "task_id": task["task_id"], "strategy_version_artifact_id": version["artifact"]["artifact_id"],
        "reviewer_principal": "signal-owner", "decision": "approved",
        "trace_id": "signal-trace", "idempotency_key": "signal-approval-1",
    }
    if valuation:
        rejected = client.post("/v1/research/signal-producer/jobs", json=request)
        assert rejected.status_code == 422, rejected.text
        assert jobs.list_jobs(trusted_owner="signal-owner")["total"] == 0
        approval = client.post("/v1/research/strategies/approvals", json=approval_request)
        assert approval.status_code == 201, approval.text
    created = client.post("/v1/research/signal-producer/jobs", json=request)
    assert created.status_code == 202, created.text
    job = created.json()["job"]
    assert job["status"] == "waiting_for_data"
    assert job["readiness"]["state"] == "unknown"
    assert jobs.claim_next() is None
    if valuation:
        build_ready_input = readiness.build_ready_input

        def build_after_valuation_change(requirement, **checks):
            repaired = readiness.index_indicators.fill_missing_fields(
                "000905.SH", [valuation_row("000905.SH", "20260105", pb=1.2)], fields=["pe"],
                provenance=provenance(seed="new", retrieved_at="2026-11-30T12:00:00+00:00").as_dict(),
            )
            assert repaired["filled"] == 1
            return build_ready_input(requirement, **checks)

        with monkeypatch.context() as concurrent:
            concurrent.setattr(readiness, "build_ready_input", build_after_valuation_change)
            assert promote_waiting_signal_jobs(jobs, readiness) == 0
        assert jobs.get(job["job_id"], trusted_owner="signal-owner")["status"] == "waiting_for_data"
    assert promote_waiting_signal_jobs(jobs, readiness) == 1
    job = jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "queued"
    assert job["input"] == {
        "schema_version": "signal-producer-job-v1", "profile": "byq-signal-python-v1",
        "runtime_lock": "python-3.13/pandas-2.3.3/numpy-2.3.3", "symbol_count": 1, "bar_count": 2,
    }
    assert "script" not in created.text
    retry = client.post("/v1/research/signal-producer/jobs", json=request)
    assert retry.json()["job"]["job_id"] == job["job_id"]
    assert client.get(
        f"/v1/research/signal-producer/jobs/{job['job_id']}", headers=_headers("other-owner")
    ).status_code == 404

    signal_date = "2026-01-05" if valuation else "2026-01-06"

    def fake_sandbox(payload: dict[str, object], timeout: float) -> dict[str, object]:
        assert timeout == 5.0
        assert "database" not in str(payload).lower()
        assert payload["bars"]["schema_version"] == "bars_frame.v1"
        assert payload["bars"]["basis"] == "research"
        rows = frame_research_rows(payload["bars"])
        allowed_fields = {
            "symbol", "trade_date", "open", "high", "low", "close", "prev_close",
            "volume", "is_suspended", "up_limit", "down_limit", "adjustment_factor",
        }
        if valuation:
            allowed_fields.add("index_daily_basic__pb")
            assert {row["trade_date"]: row["index_daily_basic__pb"] for row in rows} == {
                "2026-01-05": 1.2, "2026-01-06": 1.4,
            }
        assert set(rows[0]) <= allowed_fields
        return {
            "schema_version": "byq-signal-sandbox-response-v1",
            "signals": [{"symbol": SYMBOL, "trade_date": signal_date, "signal": 1}],
        }

    completed = SignalProducerCoordinator(
        jobs, research, CallableSandboxExecutor(fake_sandbox)
    ).run_next()
    assert completed is not None
    assert completed["status"] == "completed"
    artifact = research.get_artifact(completed["result_artifact_id"])
    assert artifact["kind"] == "signal_snapshot"
    assert artifact["status"] == "validated"
    assert artifact["content"]["signals"] == [
        {"symbol": SYMBOL, "trade_date": signal_date, "direction": 1, "quantity": 100}
    ]
    assert artifact["content"]["source"]["producer"] == "byq-signal-python-v1"

    if not valuation:
        approval = client.post("/v1/research/strategies/approvals", json=approval_request)
        assert approval.status_code == 201, approval.text
    facade_id = task_id_from_signal_job(job["job_id"])
    facade = client.get(f"/v1/research/backtest-tasks/{facade_id}")
    assert facade.status_code == 200, facade.text
    assert facade.json()["task"]["phase"] == "ready_to_execute"
    assert "bars" not in facade.text and "signals" not in facade.text
    assert client.get(
        f"/v1/research/backtest-tasks/{facade_id}", headers=_headers("other-owner")
    ).status_code == 404
    executed = client.post(f"/v1/research/backtest-tasks/{facade_id}/execute")
    assert executed.status_code == 200, executed.text
    queued_task = executed.json()["task"]
    assert queued_task["phase"] == "queued"
    backtest_job_id = queued_task["references"]["backtest_job_id"]
    assert isinstance(backtest_job_id, str)
    queued_backtest = backtests.get(backtest_job_id)
    assert queued_backtest["status"] == "queued"
    assert queued_backtest["result_artifact_id"] is None
    if valuation:
        proof = artifact["content"]["source"]["index_valuation_proof"]
        assert proof["fields"] == ["pb"]
        assert proof["data_version_sha256"] == job["readiness"]["index_valuation_data_version_sha256"]
        assert queued_backtest["input_manifest"]["source"]["index_valuation_proof"] == proof
        assert queued_backtest["input_manifest"]["universe"]["stock_pool_snapshot_id"] == pool["snapshot"]["snapshot_id"]

    # Backtest-task execution queues domain work. A separate Worker claims it;
    # the facade reads completion from the durable Job and Artifact afterward.
    worker_store = BacktestJobStore()
    try:
        worker_result = BacktestWorker(
            worker_store, research, main.backtest_objects,
        ).run_once(backtest_job_id)
    finally:
        worker_store.close()
    assert worker_result["status"] == "completed", worker_result
    if valuation:
        result = client.get(f"/v1/research/backtests/{backtest_job_id}/result").json()["result"]
        assert result["trade_count"] == 1
        assert result["trades"][0]["timestamp"] == "2026-01-06"
    deadline = time.monotonic() + 10
    durable_backtest = backtests.get(backtest_job_id)
    while durable_backtest["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.05)
        durable_backtest = backtests.get(backtest_job_id)
    assert durable_backtest["status"] == "completed", durable_backtest
    assert durable_backtest["result_artifact_id"]
    result_artifact = research.get_artifact(durable_backtest["result_artifact_id"])
    assert result_artifact["kind"] == "backtest_result"
    assert result_artifact["status"] == "validated"
    assert result_artifact["content"]["job_id"] == backtest_job_id
    completed_facade = client.get(f"/v1/research/backtest-tasks/{facade_id}")
    assert completed_facade.status_code == 200, completed_facade.text
    assert completed_facade.json()["task"]["phase"] == "completed"
    assert completed_facade.json()["task"]["references"]["result_artifact_id"] == durable_backtest["result_artifact_id"]

    jobs.close()
    market.close()
    paper.close()
    research.close()
    backtests.close()


def test_promote_waiting_signal_jobs_fails_over_cap_job_and_continues(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    client, jobs, readiness = fixture.client, fixture.jobs, fixture.readiness
    automation, task, version, pool = fixture.automation, fixture.task, fixture.version, fixture.pool

    symbols = [f"{index:06d}.SZ" for index in range(2000)]
    over_cap = readiness.requirement(
        symbols=symbols, start_date="2026-03-01", end_date="2026-03-31",
        membership_fingerprint="over-cap-fixture", security_master_snapshot_id="sms_fixture",
    )
    for day in range(1, 27):
        trade_date = f"202603{day:02d}"
        automation._execute("""INSERT INTO market_trading_sessions
            (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
            VALUES (:date,'SSE',TRUE,'tushare','cal-over',now(),:sha,now())""",
            {"date": trade_date, "sha": f"cal-over-{trade_date}"})
    with pytest.raises(ValueError, match="symbol-session cells"):
        readiness.assess(over_cap)

    offending = jobs.create_waiting(
        owner_principal="signal-owner", task_id=task["task_id"], experiment_id=None,
        strategy_version_artifact_id=version["artifact"]["artifact_id"],
        stock_pool_snapshot_id=pool["snapshot"]["snapshot_id"],
        preparation={"strategy_version_artifact_id": str(version["artifact"]["artifact_id"])},
        requirement=over_cap, readiness={"state": "unknown", "missing": []},
        trace_id="signal-trace", idempotency_key="signal-job-over-cap",
    )
    jobs._execute("UPDATE signal_producer_jobs SET created_at=:early WHERE job_id=:id",
                  {"early": "2000-01-01T00:00:00+00:00", "id": offending["job_id"]})

    valid = client.post("/v1/research/signal-producer/jobs", json={
        "task_id": task["task_id"],
        "strategy_version_artifact_id": version["artifact"]["artifact_id"],
        "stock_pool_snapshot_id": pool["snapshot"]["snapshot_id"],
        "start_date": "2026-01-05", "end_date": "2026-01-06",
        "parameters": {"lookback": 2}, "execution": {"lot_size": 100, "max_runtime_seconds": 5},
        "order_quantity": 100, "trace_id": "signal-trace", "idempotency_key": "signal-job-valid",
    })
    assert valid.status_code == 202, valid.text
    valid_job_id = valid.json()["job"]["job_id"]

    assert promote_waiting_signal_jobs(jobs, readiness) == 1

    rejected = jobs.get(offending["job_id"], trusted_owner="signal-owner")
    assert rejected["status"] == "failed"
    assert rejected["error_code"] == "market_requirement_exceeded"
    assert rejected["error_detail"]
    promoted = jobs.get(valid_job_id, trusted_owner="signal-owner")
    assert promoted["status"] == "queued"

    jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def _create_symbol_pool(
    fixture: SimpleNamespace, *, symbols: list[str], key: str, delist_date: str | None = None,
) -> str:
    pool = fixture.client.post("/v1/paper/pools", json={
        "idempotency_key": key, "name": f"Pool {key}", "pool_type": "custom", "symbols": symbols,
    }).json()["pool"]
    fixture.securities._execute(
        """INSERT INTO security_master_snapshot_members
           (snapshot_id,symbol,local_symbol,name,exchange,list_status,list_date,delist_date,
            asset_type,content_sha256)
           SELECT 'sms_fixture', symbol, split_part(symbol,'.',1), 'Fixture', 'SZSE', 'L',
                  '19910101', :delist_date, 'stock', 'member-' || symbol
           FROM jsonb_array_elements_text(:symbols) AS t(symbol)
           ON CONFLICT (snapshot_id, symbol) DO NOTHING""",
        {"symbols": symbols, "delist_date": delist_date},
    )
    return str(pool["snapshot"]["snapshot_id"])


def _seed_sparse_open_sessions(fixture: SimpleNamespace, *, start: date, end: date, step_days: int) -> int:
    count, cursor = 0, start
    while cursor <= end:
        trade_date = cursor.strftime("%Y%m%d")
        fixture.automation._execute(
            """INSERT INTO market_trading_sessions
               (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
               VALUES (:date,'SSE',TRUE,'tushare','plan-cal',now(),:sha,now())
               ON CONFLICT (trade_date) DO NOTHING""",
            {"date": trade_date, "sha": f"plan-cal-{trade_date}"},
        )
        count += 1
        cursor += timedelta(days=step_days)
    return count


def _seed_calendar_window(
    fixture: SimpleNamespace, *, start: date, end: date, open_dates: set[date],
) -> None:
    cursor = start
    while cursor <= end:
        trade_date = cursor.strftime("%Y%m%d")
        fixture.automation._execute(
            """INSERT INTO market_trading_sessions
               (trade_date,exchange,is_open,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
               VALUES (:date,'SSE',:open,'tushare','window-cal',now(),:sha,now())
               ON CONFLICT (trade_date) DO UPDATE SET is_open=EXCLUDED.is_open""",
            {"date": trade_date, "open": cursor in open_dates, "sha": f"window-cal-{trade_date}"},
        )
        cursor += timedelta(days=1)


def _seed_ready_cells(fixture: SimpleNamespace, *, symbols: list[str], open_dates: set[date]) -> None:
    for session in sorted(open_dates):
        trade_date = session.strftime("%Y%m%d")
        fixture.readiness._execute(
            """INSERT INTO market_session_supplement_completeness
               (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
                corporate_action_row_count,content_sha256,provenance_json,verified_at)
               VALUES (:date,TRUE,TRUE,:n,0,:sha,'{}',now())""",
            {"date": trade_date, "n": len(symbols), "sha": f"supplement-{trade_date}"},
        )
        for symbol in symbols:
            close = 10.0
            fixture.readiness._execute(
                """INSERT INTO market_daily_status
                   (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,
                    provenance_json,content_sha256,updated_at)
                   VALUES (:symbol,:date,FALSE,:pre,:up,:down,'tushare','{}',:sha,now())""",
                {"symbol": symbol, "date": trade_date, "pre": close - 0.5, "up": close * 1.1,
                 "down": close * .9, "sha": f"status-{symbol}-{trade_date}"},
            )
            fixture.readiness._execute(
                """INSERT INTO market_adjustment_factors
                   (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
                   VALUES (:symbol,:date,1,'tushare','{}',:sha,now())""",
                {"symbol": symbol, "date": trade_date, "sha": f"factor-{symbol}-{trade_date}"},
            )
            fixture.market.import_bars([{
                "symbol": symbol, "trade_date": trade_date, "open": close, "high": close,
                "low": close, "close": close, "volume": 1000, "amount": close * 1000,
                "asset_type": "stock", "data_source": "tushare", "provenance": {"source": "fixture"},
            }])


def _seed_ex_dividend_cells(
    fixture: SimpleNamespace, *, symbol: str, sessions: dict[str, dict[str, float]],
) -> None:
    """Seed frozen status/factor/bar rows for one symbol across an ex-dividend step."""
    for trade_date, values in sorted(sessions.items()):
        close = float(values["close"])
        fixture.readiness._execute(
            """INSERT INTO market_session_supplement_completeness
               (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
                corporate_action_row_count,content_sha256,provenance_json,verified_at)
               VALUES (:date,TRUE,TRUE,1,0,:sha,'{}',now())""",
            {"date": trade_date, "sha": f"supplement-{trade_date}"},
        )
        fixture.readiness._execute(
            """INSERT INTO market_daily_status
               (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,
                provenance_json,content_sha256,updated_at)
               VALUES (:symbol,:date,FALSE,:pre,:up,:down,'tushare','{}',:sha,now())""",
            {"symbol": symbol, "date": trade_date, "pre": values["prev_close"],
             "up": close * 1.1, "down": close * 0.9, "sha": f"status-{symbol}-{trade_date}"},
        )
        fixture.readiness._execute(
            """INSERT INTO market_adjustment_factors
               (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
               VALUES (:symbol,:date,:factor,'tushare','{}',:sha,now())""",
            {"symbol": symbol, "date": trade_date, "factor": values["adjustment_factor"],
             "sha": f"factor-{symbol}-{trade_date}"},
        )
        fixture.market.import_bars([{
            "symbol": symbol, "trade_date": trade_date,
            "open": close, "high": close, "low": close, "close": close,
            "volume": 1000, "amount": close * 1000, "asset_type": "stock",
            "data_source": "tushare", "provenance": {"source": "fixture"},
        }])


def _signal_request(
    fixture: SimpleNamespace, *, snapshot_id: str, start: str, end: str, key: str,
) -> dict[str, object]:
    return {
        "task_id": fixture.task["task_id"],
        "strategy_version_artifact_id": fixture.version["artifact"]["artifact_id"],
        "stock_pool_snapshot_id": snapshot_id,
        "start_date": start, "end_date": end,
        "parameters": {"lookback": 2}, "execution": {"lot_size": 100, "max_runtime_seconds": 5},
        "order_quantity": 100, "trace_id": "signal-trace", "idempotency_key": key,
    }


def test_aggregate_scope_over_cell_bound_partitions_and_prepare_succeeds(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbols = [f"{index:06d}.SZ" for index in range(1, 301)]
    snapshot_id = _create_symbol_pool(fixture, symbols=symbols, key="over-cap-plan-pool")
    session_count = _seed_sparse_open_sessions(
        fixture, start=date(2023, 9, 18), end=date(2026, 9, 17), step_days=6,
    )
    assert len(symbols) * session_count > 50_000

    request = _signal_request(
        fixture, snapshot_id=snapshot_id,
        start="2023-09-18", end="2026-09-17", key="over-cap-plan-job",
    )
    prepared = main._prepare_signal_producer(
        {key: value for key, value in request.items() if key != "idempotency_key"},
        owner_principal="signal-owner", request_repair=False,
    )
    plan = prepared["requirement_plan"]
    assert 1 < len(prepared["requirements"]) <= 32
    assert plan["partition_count"] == len(prepared["requirements"])
    assert plan["requirement_plan_sha256"]
    assert prepared["readiness"]["partition_count"] == plan["partition_count"]
    assert prepared["readiness"]["state"] != "ready"
    with pytest.raises(ValueError, match="symbol-session cells"):
        fixture.readiness.assess(prepared["requirement"])

    repeated = main._prepare_signal_producer(
        {key: value for key, value in request.items() if key != "idempotency_key"},
        owner_principal="signal-owner", request_repair=False,
    )
    assert repeated["requirement_plan"]["requirement_plan_sha256"] == plan["requirement_plan_sha256"]
    assert repeated["requirements"] == prepared["requirements"]

    response = fixture.client.post("/v1/research/backtest-tasks/prepare", json={
        key: value for key, value in request.items() if key not in {"trace_id", "idempotency_key"}
    })
    assert response.status_code == 200, response.text
    readiness = response.json()["task"]["market_readiness"]
    assert readiness["partition_count"] == plan["partition_count"]
    assert readiness["state"] != "ready"

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_partitioned_job_repairs_each_not_ready_partition_without_promoting(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbols = ["600000.SH", "600001.SH"]
    snapshot_id = _create_symbol_pool(fixture, symbols=symbols, key="partition-repair-pool")
    first_open = {date(2026, 2, 2), date(2026, 2, 3)}
    _seed_calendar_window(fixture, start=date(2026, 1, 1), end=date(2026, 6, 29), open_dates=first_open)
    _seed_ready_cells(fixture, symbols=symbols, open_dates=first_open)

    created = fixture.client.post("/v1/research/signal-producer/jobs", json=_signal_request(
        fixture, snapshot_id=snapshot_id, start="2026-01-01", end="2026-09-30", key="partition-repair-job",
    ))
    assert created.status_code == 202, created.text
    job = created.json()["job"]
    assert job["requirement_plan"]["partition_count"] == 2

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness, fixture.automation) == 0

    job = fixture.jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "waiting_for_data"
    assert job["readiness"]["state"] != "ready"
    assert job["readiness"]["partition_count"] == 2
    repairs = fixture.automation._execute("SELECT requirement_json FROM market_data_repair_requests")
    assert len(repairs) == 1
    assert str(repairs[0]["requirement_json"]["start_date"]) == "20260630"

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_partitioned_job_promotes_only_after_all_partitions_are_ready(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbols = ["600010.SH", "600011.SH"]
    snapshot_id = _create_symbol_pool(fixture, symbols=symbols, key="partition-ready-pool")
    first_open = {date(2026, 2, 2), date(2026, 2, 3)}
    second_open = {date(2026, 7, 1), date(2026, 7, 2)}
    open_dates = first_open | second_open
    _seed_calendar_window(
        fixture, start=date(2026, 1, 1), end=date(2026, 9, 30), open_dates=open_dates,
    )
    _seed_ready_cells(fixture, symbols=symbols, open_dates=open_dates)

    created = fixture.client.post("/v1/research/signal-producer/jobs", json=_signal_request(
        fixture, snapshot_id=snapshot_id, start="2026-01-01", end="2026-09-30", key="partition-ready-job",
    ))
    assert created.status_code == 202, created.text
    job = created.json()["job"]
    plan = job["requirement_plan"]
    assert plan["partition_count"] == 2

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1
    job = fixture.jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "queued"
    assert job["readiness"]["state"] == "ready"
    assert job["readiness"]["ready_partitions"] == 2

    document = fixture.jobs._fetch_one(
        "SELECT input_json FROM signal_producer_jobs WHERE job_id=:id", {"id": job["job_id"]}
    )["input_json"]
    assert "bars_frame" in document
    assert "bars" not in document and "research_bars" not in document
    raw_rows = frame_raw_rows(document["bars_frame"])
    bar_dates = {bar["trade_date"] for bar in raw_rows}
    assert bar_dates == {
        "2026-02-02", "2026-02-03", "2026-07-01", "2026-07-02",
    }
    assert len(document["bars_frame"]["research_fields"]) == len(document["bars_frame"]["bars_fields"])
    assert document["data_readiness"]["requirement_plan_sha256"] == plan["requirement_plan_sha256"]
    assert document["data_readiness"]["ready_input_sha256"] == job["readiness"]["ready_input_sha256"]
    expected = fixture.readiness.build_partitioned_ready_input(plan["requirements"])
    assert document["data_readiness"]["research_view_sha256"] == expected["research_view_sha256"]

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_partitioned_ex_dividend_prev_close_with_adjustment_factor_produces_snapshot(
    monkeypatch, tmp_path,
) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbol = "600025.SH"
    snapshot_id = _create_symbol_pool(fixture, symbols=[symbol], key="ex-div-factor-pool")
    open_dates = {date(2026, 6, 26), date(2026, 6, 29), date(2026, 7, 1)}
    _seed_calendar_window(
        fixture, start=date(2026, 1, 1), end=date(2026, 9, 30), open_dates=open_dates,
    )
    _seed_ex_dividend_cells(fixture, symbol=symbol, sessions={
        "20260626": {"close": 9.01, "prev_close": 9.00, "adjustment_factor": 1.2316},
        "20260629": {"close": 8.81, "prev_close": 8.81, "adjustment_factor": 1.2596},
        "20260701": {"close": 8.90, "prev_close": 8.81, "adjustment_factor": 1.2596},
    })

    created = fixture.client.post("/v1/research/signal-producer/jobs", json=_signal_request(
        fixture, snapshot_id=snapshot_id, start="2026-01-01", end="2026-09-30",
        key="ex-div-factor-job",
    ))
    assert created.status_code == 202, created.text
    job = created.json()["job"]
    assert job["requirement_plan"]["partition_count"] == 2

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1
    job = fixture.jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "queued"
    plan_sha256 = job["requirement_plan"]["requirement_plan_sha256"]

    document = fixture.jobs._fetch_one(
        "SELECT input_json FROM signal_producer_jobs WHERE job_id=:id", {"id": job["job_id"]}
    )["input_json"]
    raw_rows = frame_raw_rows(document["bars_frame"])
    factors = {row["trade_date"]: row["adjustment_factor"] for row in raw_rows}
    assert factors == {"2026-06-26": 1.2316, "2026-06-29": 1.2596, "2026-07-01": 1.2596}
    assert document["data_readiness"]["requirement_plan_sha256"] == plan_sha256

    def executor(payload: dict[str, object], timeout_seconds: float) -> dict[str, object]:
        return {
            "schema_version": "byq-signal-sandbox-response-v1",
            "signals": [{"symbol": symbol, "trade_date": "2026-07-01", "signal": 1}],
        }

    completed = SignalProducerCoordinator(
        fixture.jobs, fixture.research, CallableSandboxExecutor(executor)
    ).run_next()
    assert completed is not None and completed["status"] == "completed", completed
    artifact = fixture.research.get_artifact(completed["result_artifact_id"])
    assert artifact["status"] == "validated"
    assert artifact["content"]["signals"] == [
        {"symbol": symbol, "trade_date": "2026-07-01", "direction": 1, "quantity": 100}
    ]
    assert artifact["content"]["source"]["data_readiness"]["requirement_plan_sha256"] == plan_sha256
    snapshot_factors = {row["trade_date"]: row["adjustment_factor"] for row in snapshot_bars(artifact["content"])}
    assert snapshot_factors == factors

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_snapshot_data_readiness_accepts_requirement_plan_sha256_deterministically() -> None:
    payload = {
        "universe": {
            "universe_id": "plan-hash-universe",
            "version_id": "plan-hash-v1",
            "membership_fingerprint": membership_fingerprint([SYMBOL]),
            "symbols": [SYMBOL],
        },
        "bars": [
            {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10.0, "high": 10.0,
             "low": 10.0, "close": 10.0, "prev_close": 10.0},
            {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": 11.0, "high": 11.0,
             "low": 11.0, "close": 11.0, "prev_close": 10.0},
        ],
        "signals": [],
        "execution": {},
        "source": {
            "producer": "byq-signal-python-v1",
            "data_readiness": {
                "requirement_sha256": "a" * 64, "ready_input_sha256": "b" * 64,
                "research_view_sha256": "c" * 64, "requirement_plan_sha256": "d" * 64,
            },
            "index_valuation_proof": {
                "schema_version": "index-valuation-input-proof.v1",
                "index_symbol": "000905.SH", "fields": ["pb", "pe"],
                "requirement_sha256": "e" * 64, "data_version_sha256": "f" * 64,
                "input_sha256": "1" * 64,
            },
        },
    }
    first = normalize_signal_snapshot(
        payload, strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_plan_hash",
    )
    second = normalize_signal_snapshot(
        payload, strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_plan_hash",
    )
    assert first["source"]["data_readiness"]["requirement_plan_sha256"] == "d" * 64
    assert first["source"]["index_valuation_proof"]["data_version_sha256"] == "f" * 64
    assert first["source"]["content_sha256"] == second["source"]["content_sha256"]

    invalid_proof = json.loads(json.dumps(payload))
    invalid_proof["source"]["index_valuation_proof"]["index_symbol"] = "000300.SH"
    with pytest.raises(ValueError, match="symbol"):
        normalize_signal_snapshot(
            invalid_proof, strategy_version_artifact_id="artifact_" + "a" * 32,
            strategy_version_id="version_plan_hash",
        )

    unknown = json.loads(json.dumps(payload))
    unknown["source"]["data_readiness"]["unexpected_key"] = "x"
    with pytest.raises(ValueError, match="unknown fields"):
        normalize_signal_snapshot(
            unknown, strategy_version_artifact_id="artifact_" + "a" * 32,
            strategy_version_id="version_plan_hash",
        )


def test_coordinator_failure_persists_detail_and_logs_traceback(caplog) -> None:
    class _FailingJobs:
        def __init__(self) -> None:
            self.failed: tuple[str, str, str] | None = None

        def claim_next(self) -> dict[str, object]:
            return {
                "job_id": "signaljob_failure_fixture", "task_id": "task_fixture",
                "input": {"profile": "byq-signal-python-v1"},
            }

        def fail(self, job_id: str, code: str, detail: str) -> dict[str, object]:
            self.failed = (job_id, code, detail)
            return {"job_id": job_id, "status": "failed", "error_code": code, "error_detail": detail}

    jobs = _FailingJobs()
    coordinator = SignalProducerCoordinator(
        jobs, None, CallableSandboxExecutor(lambda payload, timeout_seconds: {}),
    )
    with caplog.at_level(logging.ERROR, logger="app.signal_producer"):
        result = coordinator.run_next()

    assert result is not None and result["status"] == "failed"
    assert jobs.failed is not None
    job_id, code, detail = jobs.failed
    assert job_id == "signaljob_failure_fixture"
    assert code == "signal_execution_failed"
    assert detail == "signal production failed (ValueError)"
    records = [record for record in caplog.records if record.name == "app.signal_producer"]
    assert any(record.exc_info is not None for record in records)
    messages = [record.getMessage() for record in records]
    assert any(
        "signal job signaljob_failure_fixture production failed" in message for message in messages
    )
    assert any("error_type=ValueError" in message for message in messages)
    assert any("bars are unavailable" in message for message in messages)


def test_partitioned_job_with_mid_window_delisting_promotes(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbols = ["600020.SH", "600021.SH"]
    snapshot_id = _create_symbol_pool(
        fixture, symbols=symbols, key="partition-delist-pool", delist_date="20260630",
    )
    first_open = {date(2026, 2, 2), date(2026, 2, 3)}
    delist_open = {date(2026, 6, 30)}
    _seed_calendar_window(
        fixture, start=date(2026, 1, 1), end=date(2026, 9, 30),
        open_dates=first_open | delist_open,
    )
    _seed_ready_cells(fixture, symbols=symbols, open_dates=first_open)
    fixture.readiness._execute(
        """INSERT INTO market_session_supplement_completeness
           (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
            corporate_action_row_count,content_sha256,provenance_json,verified_at)
           VALUES ('20260630',TRUE,TRUE,0,0,'supplement-delist','{}',now())"""
    )

    created = fixture.client.post("/v1/research/signal-producer/jobs", json=_signal_request(
        fixture, snapshot_id=snapshot_id, start="2026-01-01", end="2026-09-30",
        key="partition-delist-job",
    ))
    assert created.status_code == 202, created.text
    job = created.json()["job"]
    assert job["requirement_plan"]["partition_count"] == 2

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1

    job = fixture.jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "queued"
    assert job["readiness"]["state"] == "ready"
    assert job["readiness"]["ready_partitions"] == 2

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_prepare_signal_job_input_is_deterministic_and_content_addressed() -> None:
    def build(*, reverse: bool) -> dict[str, object]:
        rows = [
            (f"{symbol:06d}.SZ", f"2026-01-{session:02d}")
            for symbol in range(3) for session in range(1, 5)
        ]
        if reverse:
            rows = list(reversed(rows))
        bars: list[dict[str, object]] = []
        research: list[dict[str, object]] = []
        multipliers: list[float] = []
        for index, (symbol, trade_date) in enumerate(rows):
            close = round(10.0 + int(symbol[:6]) + int(trade_date[-2:]) * 0.1, 2)
            raw = {
                "symbol": symbol, "trade_date": trade_date, "open": close, "high": close,
                "low": close, "close": close, "prev_close": close, "volume": 1000,
                "is_suspended": False, "up_limit": round(close * 1.1, 2),
                "down_limit": round(close * 0.9, 2),
            }
            factor = 1.05
            adjusted = dict(raw)
            for field in ("open", "high", "low", "close", "prev_close", "up_limit", "down_limit"):
                adjusted[field] = round(float(adjusted[field]) * factor, 8)
            bars.append(raw)
            research.append(adjusted)
            multipliers.append(factor)
        return prepare_signal_job_input(
            strategy_version_artifact_id="artifact_strategy_1", strategy_version_id="version_1",
            source_fingerprint="f" * 64,
            script="class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}\n",
            stock_pool_snapshot_id="pool_snapshot_1", stock_pool_id="pool_1",
            membership_fingerprint="m" * 64, symbols=sorted({row[0] for row in rows}),
            bars=bars, parameters={"lookback": 2},
            execution={"lot_size": 100, "max_runtime_seconds": 5}, order_quantity=100,
            research_bars=research, research_multipliers=multipliers,
        )

    first = build(reverse=False)
    second = build(reverse=True)
    assert first["input_sha256"] == second["input_sha256"]


def test_columnar_document_yields_identical_snapshot_identity_to_legacy_rows() -> None:
    bars = [
        {
            "symbol": SYMBOL, "trade_date": trade_date, "open": close, "high": close,
            "low": close, "close": close, "prev_close": previous, "volume": 1000,
            "is_suspended": False, "up_limit": round(close * 1.1, 2),
            "down_limit": round(close * 0.9, 2),
        }
        for trade_date, close, previous in (("2026-01-05", 10.0, 10.0), ("2026-01-06", 11.0, 10.0))
    ]
    multipliers = [1.0, 1.0]
    research = [dict(row) for row in bars]
    document = prepare_signal_job_input(
        strategy_version_artifact_id="artifact_" + "a" * 32, strategy_version_id="version_1",
        source_fingerprint="f" * 64,
        script="class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}\n",
        stock_pool_snapshot_id="pool_snapshot_1", stock_pool_id="pool_1",
        membership_fingerprint=membership_fingerprint([SYMBOL]), symbols=[SYMBOL], bars=bars,
        parameters={"lookback": 2}, execution={"lot_size": 100, "max_runtime_seconds": 5},
        order_quantity=100, research_bars=research, research_multipliers=multipliers,
    )
    legacy = dict(document)
    legacy.pop("bars_frame")
    legacy["bars"] = bars
    legacy["research_bars"] = research

    def executor(payload: dict[str, object], timeout_seconds: float) -> dict[str, object]:
        return {
            "schema_version": "byq-signal-sandbox-response-v1",
            "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-06", "signal": 1}],
        }

    coordinator = SignalProducerCoordinator(None, None, CallableSandboxExecutor(executor))
    columnar_snapshot = coordinator._produce({"input": document})
    legacy_snapshot = coordinator._produce({"input": legacy})
    assert signal_snapshot_content_sha256(columnar_snapshot) == signal_snapshot_content_sha256(legacy_snapshot)


def _large_ready_input(
    symbols: int = 300, sessions: int = 727, *, limits: bool = True,
) -> dict[str, object]:
    bars: list[dict[str, object]] = []
    research: list[dict[str, object]] = []
    multipliers: list[float] = []
    for symbol_index in range(symbols):
        symbol = f"{symbol_index:06d}.SZ"
        previous = 10.0
        for session in range(sessions):
            trade_date = (date(2023, 1, 2) + timedelta(days=session)).isoformat()
            close = 10.0
            raw: dict[str, object] = {
                "symbol": symbol, "trade_date": trade_date, "open": close, "high": close,
                "low": close, "close": close, "prev_close": previous, "volume": 0,
                "is_suspended": False, "adjustment_factor": 1.0,
            }
            if limits:
                raw["up_limit"] = round(close * 1.1, 2)
                raw["down_limit"] = round(close * 0.9, 2)
            bars.append(raw)
            research.append(dict(raw))
            multipliers.append(1.0)
            previous = close
    return {
        "bars": bars, "research_bars": research, "research_multipliers": multipliers,
        "research_view_sha256": "r" * 64, "corporate_actions": [], "benchmark": [], "declared": {},
    }


def test_promotion_builds_columnar_frame_without_size_failure(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    request = _signal_request(
        fixture, snapshot_id=fixture.pool["snapshot"]["snapshot_id"],
        start="2026-01-05", end="2026-01-06", key="large-frame-job",
    )
    created = fixture.client.post("/v1/research/signal-producer/jobs", json=request)
    assert created.status_code == 202, created.text
    job_id = created.json()["job"]["job_id"]

    large = _large_ready_input()
    monkeypatch.setattr(
        fixture.readiness, "assess",
        lambda requirement: {"state": "ready", "ready_input_sha256": "a" * 64},
    )
    monkeypatch.setattr(
        fixture.readiness, "build_ready_input", lambda requirement, **kwargs: large,
    )

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1
    job = fixture.jobs.get(job_id, trusted_owner="signal-owner")
    assert job["status"] == "queued"
    assert job["input"]["bar_count"] == 300 * 727

    document = fixture.jobs._fetch_one(
        "SELECT input_json FROM signal_producer_jobs WHERE job_id=:id", {"id": job_id}
    )["input_json"]
    assert document["bars_frame"]["schema_version"] == "bars_frame.v1"
    assert "bars" not in document and "research_bars" not in document
    assert len(frame_raw_rows(document["bars_frame"])) == 300 * 727
    encoded = json.dumps(
        document, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    assert len(encoded) < 32 * 1024 * 1024
    print(f"\npromoted job document={len(encoded) / 1024 / 1024:.2f}MiB")

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_promoted_aggregate_job_produces_snapshot_beyond_retired_bound(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    symbols = [f"{index:06d}.SZ" for index in range(300)]
    snapshot_id = _create_symbol_pool(fixture, symbols=symbols, key="aggregate-produce-pool")
    created = fixture.client.post("/v1/research/signal-producer/jobs", json=_signal_request(
        fixture, snapshot_id=snapshot_id, start="2026-01-05", end="2026-01-06",
        key="aggregate-produce-job",
    ))
    assert created.status_code == 202, created.text
    job_id = created.json()["job"]["job_id"]

    large = _large_ready_input(limits=True)
    monkeypatch.setattr(
        fixture.readiness, "assess",
        lambda requirement: {"state": "ready", "ready_input_sha256": "a" * 64},
    )
    monkeypatch.setattr(
        fixture.readiness, "build_ready_input", lambda requirement, **kwargs: large,
    )
    monkeypatch.setattr(
        fixture.readiness, "build_partitioned_ready_input", lambda requirements, **kwargs: large,
    )
    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1

    def executor(payload: dict[str, object], timeout_seconds: float) -> dict[str, object]:
        return {
            "schema_version": "byq-signal-sandbox-response-v1",
            "signals": [{"symbol": symbols[0], "trade_date": "2023-01-02", "signal": 1}],
        }

    completed = SignalProducerCoordinator(
        fixture.jobs, fixture.research, CallableSandboxExecutor(executor)
    ).run_next()
    assert completed is not None and completed["status"] == "completed", completed
    artifact = fixture.research.get_artifact(completed["result_artifact_id"])
    assert artifact["content"]["bars_frame"]["basis"] == "snapshot"
    assert "bars" not in artifact["content"]
    assert len(snapshot_bars(artifact["content"])) == 300 * 727
    assert artifact["content"]["signals"][0]["symbol"] == symbols[0]

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()


def test_job_without_plan_keeps_single_requirement_behaviour(monkeypatch, tmp_path) -> None:
    fixture = _seed_ready_signal_fixture(monkeypatch, tmp_path)
    request = _signal_request(
        fixture, snapshot_id=fixture.pool["snapshot"]["snapshot_id"],
        start="2026-01-05", end="2026-01-06", key="legacy-no-plan-job",
    )
    prepared = main._prepare_signal_producer(
        {key: value for key, value in request.items() if key != "idempotency_key"},
        owner_principal="signal-owner", request_repair=False, assess_readiness=False,
    )
    job = fixture.jobs.create_waiting(
        owner_principal="signal-owner", task_id=prepared["task"]["task_id"], experiment_id=None,
        strategy_version_artifact_id=prepared["version"]["artifact_id"],
        stock_pool_snapshot_id=prepared["pool_snapshot"]["snapshot_id"],
        preparation=prepared["preparation"], requirement=prepared["requirement"],
        readiness={"state": "unknown", "missing": []},
        trace_id="signal-trace", idempotency_key="legacy-no-plan-job",
    )
    assert job["requirement_plan"] is None

    assert promote_waiting_signal_jobs(fixture.jobs, fixture.readiness) == 1
    job = fixture.jobs.get(job["job_id"], trusted_owner="signal-owner")
    assert job["status"] == "queued"
    assert job["readiness"]["state"] == "ready"
    document = fixture.jobs._fetch_one(
        "SELECT input_json FROM signal_producer_jobs WHERE job_id=:id", {"id": job["job_id"]}
    )["input_json"]
    assert document["data_readiness"]["requirement_sha256"] == prepared["requirement"]["requirement_sha256"]
    assert "requirement_plan_sha256" not in document["data_readiness"]

    fixture.jobs.close()
    fixture.market.close()
    fixture.paper.close()
    fixture.research.close()
    fixture.backtests.close()
