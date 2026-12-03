from __future__ import annotations

import os

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.backtest import (
    AGGREGATE_ROW_LIMIT,
    MAX_BARS,
    MAX_SIGNALS,
    MAX_SNAPSHOT_BYTES,
    BacktestConflict,
    BacktestJobStore,
    BacktestResourceExceeded,
    BacktestWorker,
    LocalObjectStore,
    ObjectIntegrityError,
    build_backtest_analysis,
    build_manifest,
    membership_fingerprint,
    normalize_backtest_request,
    normalize_backtest_name,
    normalize_signal_snapshot,
    run_native_backtest,
    signal_snapshot_content_sha256,
    snapshot_bars,
)
from app.research import ResearchStore
from app.strategy_artifact import prepare_strategy, strategy_version_content
from packages.contracts.bars_frame import encode_snapshot_bars


def test_backtest_result_is_readable_by_only_its_owner_and_worker_group(tmp_path) -> None:
    objects = LocalObjectStore(tmp_path / "objects")
    reference = objects.put("backtest-results", b"group-readable-result", media_type="application/json")
    path = objects._path(reference["namespace"], reference["object_id"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert objects.get(reference) == b"group-readable-result"
from tests.workspace_helpers import trusted_agent_context


SYMBOL = "000001.SZ"


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def universe() -> dict[str, object]:
    symbols = [SYMBOL]
    return {
        "universe_id": "fixture-universe",
        "version_id": "universe-v1",
        "membership_fingerprint": membership_fingerprint(symbols),
        "symbols": symbols,
    }


def bars(*, day_two_open: float = 10.0, day_three_open: float = 10.0) -> list[dict[str, object]]:
    return [
        {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0},
        {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": day_two_open, "high": day_two_open, "low": day_two_open, "close": day_two_open},
        {"symbol": SYMBOL, "trade_date": "2026-01-07", "open": day_three_open, "high": day_three_open, "low": day_three_open, "close": day_three_open},
    ]


def request(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "task_id": "task_00000000000000000000000000000001",
        "strategy_version_artifact_id": "artifact_00000000000000000000000000000001",
        "approval_artifact_id": "artifact_00000000000000000000000000000002",
        "trace_id": "byq-trace-backtest-test",
        "idempotency_key": "backtest-test-1",
        "universe": universe(),
        "bars": bars(),
        "signals": [{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
        "execution": {"initial_capital": 2_000.0, "commission_rate": 0, "stamp_tax_rate": 0, "lot_size": 100},
    }
    payload.update(overrides)
    return payload


def normalized(**overrides: object) -> dict[str, object]:
    payload = request(**overrides)
    return normalize_backtest_request(
        payload,
        strategy_version_artifact_id=payload["strategy_version_artifact_id"],
        approval_artifact_id=payload["approval_artifact_id"],
    )


def test_backtest_name_is_bounded_catalogue_metadata_not_request_identity() -> None:
    assert normalize_backtest_name(None) == "回测任务"
    assert normalize_backtest_name("  沪深300动量验证  ") == "沪深300动量验证"
    with pytest.raises(ValueError, match="must not be empty"):
        normalize_backtest_name("  ")
    with pytest.raises(ValueError, match="exceeds 120"):
        normalize_backtest_name("回" * 121)

    first = normalized(name="初始名称")
    renamed = normalized(name="仅展示名称变化")
    assert first["name"] == "初始名称"
    assert first["input_manifest_id"] == renamed["input_manifest_id"]
    assert BacktestJobStore._request_hash(first) == BacktestJobStore._request_hash(renamed)


def test_fresh_schema_requires_backtest_name_and_supplies_default(
    byq_test_engine,
) -> None:
    job_id = "backtest_00000000000000000000000000000001"
    with byq_test_engine.begin() as connection:
        column = connection.execute(text("""SELECT is_nullable, column_default
            FROM information_schema.columns WHERE table_name='backtest_jobs' AND column_name='name'""")).mappings().one()
        assert column["is_nullable"] == "NO"
        assert "回测任务" in column["column_default"]
        connection.execute(text("""
            INSERT INTO backtest_jobs (
                job_id, task_id, owner_principal, status, request_json, request_hash,
                input_manifest_id, input_manifest_json, strategy_version_artifact_id,
                approval_artifact_id, idempotency_key, attempts, max_attempts,
                result_artifact_id, created_at, updated_at
            ) VALUES (
                :job_id, 'task_new', 'owner:new', 'completed', '{}'::jsonb,
                'request-hash-new', 'manifest_new', '{}'::jsonb,
                'artifact_strategy', 'artifact_approval', 'fresh-key', 1, 2,
                'artifact_result_new', '2026-01-05T12:34:00+00:00',
                '2026-01-05T12:35:00+00:00'
            )
        """), {"job_id": job_id})
        row = connection.execute(
            text("SELECT name, job_id, request_hash, result_artifact_id FROM backtest_jobs WHERE job_id=:job_id"),
            {"job_id": job_id},
        ).mappings().one()

    assert row["name"] == "回测任务"
    assert row["job_id"] == job_id
    assert row["request_hash"] == "request-hash-new"
    assert row["result_artifact_id"] == "artifact_result_new"


def test_manifest_is_content_addressed_and_rejects_duplicate_or_bad_bars() -> None:
    first = normalized()
    second = normalized(bars=list(reversed(bars())))
    assert first["input_manifest_id"] == second["input_manifest_id"]

    with pytest.raises(ValueError, match="duplicate bar"):
        normalize_backtest_request(
            request(bars=bars() + [bars()[0]]),
            strategy_version_artifact_id=request()["strategy_version_artifact_id"],
            approval_artifact_id=request()["approval_artifact_id"],
        )
    invalid = bars()
    invalid[0]["high"] = 9.0
    with pytest.raises(ValueError, match="OHLC"):
        normalize_backtest_request(
            request(bars=invalid),
            strategy_version_artifact_id=request()["strategy_version_artifact_id"],
            approval_artifact_id=request()["approval_artifact_id"],
        )


def test_manifest_carries_bounded_valuation_source_proof_only_when_present() -> None:
    base = normalized()
    request_manifest = base["manifest"]
    unchanged, unchanged_id = build_manifest(
        strategy_version_artifact_id=request_manifest["strategy"]["strategy_version_artifact_id"],
        approval_artifact_id=request_manifest["approval"]["approval_artifact_id"],
        universe=request_manifest["universe"], bars=request_manifest["bars"],
        signals=request_manifest["signals"], corporate_actions=request_manifest["corporate_actions"],
        benchmark=request_manifest["benchmark"], execution=request_manifest["execution"],
    )
    assert unchanged == request_manifest
    assert unchanged_id == base["input_manifest_id"]
    assert "source" not in unchanged

    proof = {
        "schema_version": "index-valuation-input-proof.v1",
        "index_symbol": "000905.SH",
        "fields": ["pb", "pe"],
        "requirement_sha256": "a" * 64,
        "data_version_sha256": "b" * 64,
        "input_sha256": "c" * 64,
    }
    manifest, input_id = build_manifest(
        strategy_version_artifact_id=request_manifest["strategy"]["strategy_version_artifact_id"],
        approval_artifact_id=request_manifest["approval"]["approval_artifact_id"],
        universe=request_manifest["universe"], bars=request_manifest["bars"],
        signals=request_manifest["signals"], corporate_actions=request_manifest["corporate_actions"],
        benchmark=request_manifest["benchmark"], execution=request_manifest["execution"],
        index_valuation_proof=proof,
    )
    assert manifest["source"]["index_valuation_proof"] == proof
    assert input_id != unchanged_id

    invalid = {**proof, "index_symbol": "000300.SH"}
    with pytest.raises(ValueError, match="symbol"):
        build_manifest(
            strategy_version_artifact_id=request_manifest["strategy"]["strategy_version_artifact_id"],
            approval_artifact_id=request_manifest["approval"]["approval_artifact_id"],
            universe=request_manifest["universe"], bars=request_manifest["bars"],
            signals=request_manifest["signals"], corporate_actions=request_manifest["corporate_actions"],
            benchmark=request_manifest["benchmark"], execution=request_manifest["execution"],
            index_valuation_proof=invalid,
        )

def test_native_engine_executes_next_session_and_applies_sell_tax() -> None:
    payload = normalized(
        bars=bars(day_two_open=10.0, day_three_open=11.0),
        signals=[
            {"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100},
            {"symbol": SYMBOL, "trade_date": "2026-01-06", "side": "sell", "quantity": 100},
        ],
        execution={"initial_capital": 2_000.0, "commission_rate": 0, "stamp_tax_rate": 0.001, "lot_size": 100},
    )
    result = run_native_backtest(payload["manifest"])
    assert [trade["timestamp"] for trade in result["trades"]] == ["2026-01-06", "2026-01-07"]
    assert result["trades"][1]["tax"] == 1.1
    assert result["trades"][0]["quantity"] == 100
    assert result["reproducibility"] == "reproducible"



@pytest.mark.parametrize("a_share_rules", [True, False])
@pytest.mark.parametrize("sold_out", [False, True])
def test_native_engine_distinguishes_no_position_from_t_plus_one(
    a_share_rules: bool, sold_out: bool,
) -> None:
    panel = bars()
    panel.append({**panel[-1], "trade_date": "2026-01-08"})
    signals = [
        {"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "sell", "quantity": 100},
    ]
    if sold_out:
        signals = [
            {"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100},
            {"symbol": SYMBOL, "trade_date": "2026-01-06", "side": "sell", "quantity": 100},
            {"symbol": SYMBOL, "trade_date": "2026-01-07", "side": "sell", "quantity": 100},
        ]
    payload = normalized(
        bars=panel, signals=signals,
        execution={"initial_capital": 2_000.0, "commission_rate": 0,
                   "stamp_tax_rate": 0, "lot_size": 100, "a_share_rules": a_share_rules},
    )
    result = run_native_backtest(payload["manifest"])

    assert result["blocked_trades"] == [{
        "symbol": SYMBOL, "trade_date": "2026-01-08" if sold_out else "2026-01-06",
        "side": "sell", "reason_code": "no_position", "detail": "no position is held for this symbol",
    }]
    assert [row["order_type"] for row in result["trades"]] == (["buy", "sell"] if sold_out else [])
    assert result["final_value"] == 2_000.0
    assert build_backtest_analysis(result)["summary"]["blocked_reason_counts"] == {"no_position": 1}

def test_native_engine_reports_frozen_benchmark_and_excess_return() -> None:
    payload = normalized(benchmark=[
        {"symbol": "000300.SH", "trade_date": "2026-01-05", "open": 100, "high": 100, "low": 100, "close": 100},
        {"symbol": "000300.SH", "trade_date": "2026-01-06", "open": 101, "high": 101, "low": 101, "close": 101},
        {"symbol": "000300.SH", "trade_date": "2026-01-07", "open": 102, "high": 102, "low": 102, "close": 102},
    ])

    result = run_native_backtest(payload["manifest"])

    assert result["benchmark_symbol"] == "000300.SH"
    assert result["benchmark_return"] == 0.02
    assert result["excess_return"] == result["total_return"] - 0.02
    assert [row["value"] for row in result["benchmark_curve"]] == [2000.0, 2020.0, 2040.0]


def test_agent_analysis_projects_cost_risk_and_bounded_evidence() -> None:
    result = {
        "final_value": 1_050.0, "total_return": 0.05, "benchmark_symbol": None,
        "benchmark_return": None, "excess_return": None, "max_drawdown": 0.1,
        "trade_count": 2, "blocked_trade_count": 2, "reproducibility": "reproducible",
        "trades": [
            {"symbol": SYMBOL, "order_type": "buy", "amount": 1_001.0,
             "commission": 1.0, "tax": 0.0, "timestamp": "2026-01-05",
             "realized_pnl": None},
            {"symbol": SYMBOL, "order_type": "sell", "amount": 999.0,
             "commission": 1.5, "tax": 2.0, "timestamp": "2026-01-07",
             "realized_pnl": 10.0},
        ],
        "blocked_trades": [
            {"symbol": SYMBOL, "reason_code": "limit_up"},
            {"symbol": SYMBOL, "reason_code": "t_plus_one"},
        ],
        "daily_returns": [
            {"trade_date": "2026-01-05", "daily_return": 0.01},
            {"trade_date": "2026-01-06", "daily_return": -0.005},
            {"trade_date": "2026-01-07", "daily_return": 0.02},
        ],
        "equity_curve": [
            {"trade_date": "2026-01-05", "equity": 1_010.0},
            {"trade_date": "2026-01-06", "equity": 900.0},
            {"trade_date": "2026-01-07", "equity": 1_020.0},
        ],
        "logs": [{"level": "info", "code": "backtest_completed"}],
    }
    summary = build_backtest_analysis(
        result,
        execution={"initial_capital": 1_000.0, "commission_rate": 0.0003,
                   "stamp_tax_rate": 0.001, "slippage_rate": 0.001, "lot_size": 100},
        feature_diagnostics={"coverage": {"usable_ratio": 0.8}, "excluded": {"warmup_or_missing": 2}},
    )["summary"]
    assert summary["benchmark_status"] == "not_frozen"
    assert summary["commission_total"] == 2.5
    assert summary["stamp_tax_total"] == 2.0
    assert summary["explicit_fee_total"] == 4.5
    assert summary["estimated_slippage_total"] == 2.0
    assert summary["transaction_cost_total"] == 6.5
    assert summary["transaction_cost_ratio"] == 0.0065
    assert summary["annualized_volatility"] is not None
    assert summary["sharpe_ratio"] is not None
    assert summary["calmar_ratio"] is not None
    assert summary["blocked_reason_counts"] == {"limit_up": 1, "t_plus_one": 1}
    assert summary["drawdown_diagnostics"] == {
        "status": "recovered",
        "max_drawdown": 0.1089108911,
        "peak_date": "2026-01-05",
        "peak_equity": 1_010.0,
        "trough_date": "2026-01-06",
        "trough_equity": 900.0,
        "peak_to_trough_trading_days": 1,
        "recovery_date": "2026-01-07",
        "trough_to_recovery_trading_days": 1,
        "worst_days": [{"trade_date": "2026-01-06", "daily_return": -0.005}],
    }
    assert summary["daily_return_diagnostics"]["positive_day_count"] == 2
    assert summary["daily_return_diagnostics"]["negative_day_count"] == 1
    assert summary["daily_return_diagnostics"]["worst_days"][0] == {
        "trade_date": "2026-01-06", "daily_return": -0.005,
    }
    assert summary["realized_trade_diagnostics"] == {
        "closed_trade_count": 1,
        "winning_closed_trade_count": 1,
        "losing_closed_trade_count": 0,
        "flat_closed_trade_count": 0,
        "closed_trade_win_rate": 1.0,
        "gross_realized_profit": 10.0,
        "gross_realized_loss": 0.0,
        "net_realized_pnl": 10.0,
        "profit_factor": None,
        "largest_realized_gains": [{
            "symbol": SYMBOL, "trade_date": "2026-01-07", "realized_pnl": 10.0,
        }],
        "largest_realized_losses": [],
    }
    assert summary["causal_attribution"]["status"] == "aggregate_only"
    assert summary["feature_diagnostics"]["excluded"]["warmup_or_missing"] == 2

    page = build_backtest_analysis(result, section="blocked_trades", limit=1, offset=1)["page"]
    assert page == {
        "items": [{"symbol": SYMBOL, "reason_code": "t_plus_one"}],
        "total": 2, "limit": 1, "offset": 1, "has_more": False,
    }
    assert build_backtest_analysis(result, section="logs")["page"]["items"] == [
        {"level": "info", "code": "backtest_completed"},
    ]
    frozen_without_rows = build_backtest_analysis({
        **result, "benchmark_symbol": "000300.SH", "benchmark_return": None,
    })["summary"]
    assert frozen_without_rows["benchmark_status"] == "frozen_without_aligned_rows"
    with pytest.raises(ValueError, match="section must be one of"):
        build_backtest_analysis(result, section="raw_object")


def test_agent_analysis_diagnostics_are_bounded_and_report_unrecovered_drawdown() -> None:
    dates = [f"2026-01-{day:02d}" for day in range(1, 11)]
    result = {
        "total_return": -0.1,
        "max_drawdown": 0.2,
        "equity_curve": [
            {"trade_date": date, "equity": 100.0 - index * 2.0}
            for index, date in enumerate(dates)
        ],
        "daily_returns": [
            {"trade_date": date, "daily_return": -0.01 * index}
            for index, date in enumerate(dates)
        ],
        "trades": [],
        "blocked_trades": [],
    }

    summary = build_backtest_analysis(result)["summary"]

    assert summary["drawdown_diagnostics"]["status"] == "not_recovered"
    assert summary["drawdown_diagnostics"]["peak_date"] == "2026-01-01"
    assert summary["drawdown_diagnostics"]["trough_date"] == "2026-01-10"
    assert summary["drawdown_diagnostics"]["recovery_date"] is None
    assert len(summary["drawdown_diagnostics"]["worst_days"]) == 5
    assert len(summary["daily_return_diagnostics"]["best_days"]) == 5
    assert len(summary["daily_return_diagnostics"]["worst_days"]) == 5


def test_native_engine_blocks_limit_up_and_suspension_with_stable_codes() -> None:
    limit = normalized(
        bars=bars(day_two_open=11.0),
        signals=[{"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy", "quantity": 100}],
    )
    limit_result = run_native_backtest(limit["manifest"])
    assert limit_result["trade_count"] == 0
    assert limit_result["blocked_trades"][0]["reason_code"] == "limit_up"

    suspended_bars = bars()
    suspended_bars[1]["is_suspended"] = True
    suspended = normalized(bars=suspended_bars)
    suspended_result = run_native_backtest(suspended["manifest"])
    assert suspended_result["blocked_trades"][0]["reason_code"] == "suspended"


def test_corporate_action_entitlement_settles_on_declared_dates() -> None:
    action_bars = [
        {"symbol": SYMBOL, "trade_date": f"2026-01-0{day}", "open": 10.0,
         "high": 10.0, "low": 10.0, "close": 10.0}
        for day in range(5, 10)
    ]
    payload = normalized(
        bars=action_bars,
        corporate_actions=[{
            "symbol": SYMBOL, "end_date": "2025-12-31", "record_date": "2026-01-06",
            "ex_date": "2026-01-07", "pay_date": "2026-01-08",
            "share_listing_date": "2026-01-09", "cash_dividend_per_share": 0.2,
            "cash_dividend_gross": 0.25, "share_ratio": 1.0,
        }],
    )

    result = run_native_backtest(payload["manifest"])

    positions = {row["trade_date"]: row["positions"] for row in result["daily_positions"]}
    assert positions["2026-01-08"][0]["quantity"] == 100
    assert positions["2026-01-09"][0]["quantity"] == 200
    messages = [row["message"] for row in result["logs"]]
    assert messages.index("corporate_action_entitlement") < messages.index("cash_dividend_settled")
    assert messages.index("cash_dividend_settled") < messages.index("stock_dividend_settled")
    assert result["equity_curve"][3]["cash"] == 1020.0


def test_corporate_actions_distinguish_reporting_periods_on_same_ex_date() -> None:
    payload = normalized(corporate_actions=[
        {"symbol": SYMBOL, "end_date": "2025-06-30", "ex_date": "2026-01-07"},
        {"symbol": SYMBOL, "end_date": "2025-12-31", "ex_date": "2026-01-07"},
    ])

    assert [row["end_date"] for row in payload["manifest"]["corporate_actions"]] == [
        "2025-06-30", "2025-12-31",
    ]


def test_prev_close_adjustment_requires_frozen_corporate_action_on_ex_date() -> None:
    adjusted_bars = bars()
    adjusted_bars[1]["prev_close"] = 9.8

    with pytest.raises(ValueError, match="prev_close is inconsistent"):
        normalized(bars=adjusted_bars)

    payload = normalized(
        bars=adjusted_bars,
        corporate_actions=[{
            "symbol": SYMBOL,
            "end_date": "2025-12-31",
            "ex_date": "2026-01-06",
            "cash_dividend_per_share": 0.2,
            "share_ratio": 0,
        }],
    )

    assert payload["manifest"]["bars"][1]["prev_close"] == 9.8


def test_prev_close_adjustment_accepts_a_frozen_factor_change_only() -> None:
    adjusted_bars = bars()
    adjusted_bars[0]["adjustment_factor"] = 1.0
    adjusted_bars[1]["adjustment_factor"] = 1.02
    adjusted_bars[1]["prev_close"] = 9.8
    adjusted_bars[2]["adjustment_factor"] = 1.02
    adjusted_bars[2]["prev_close"] = 9.8

    with pytest.raises(ValueError, match="prev_close is inconsistent"):
        normalized(bars=adjusted_bars)

    adjusted_bars[2]["prev_close"] = 10.0
    payload = normalized(bars=adjusted_bars)

    assert payload["manifest"]["bars"][1]["adjustment_factor"] == 1.02
    assert payload["manifest"]["bars"][1]["prev_close"] == 9.8


def test_snapshot_prev_close_inconsistency_without_factor_evidence_fails_closed() -> None:
    inconsistent = [
        {"symbol": SYMBOL, "trade_date": "2026-01-05", "open": 10.0, "high": 10.0,
         "low": 10.0, "close": 10.0, "prev_close": 10.0},
        {"symbol": SYMBOL, "trade_date": "2026-01-06", "open": 11.0, "high": 11.0,
         "low": 11.0, "close": 11.0, "prev_close": 9.0},
    ]
    for bars_value in (
        inconsistent,
        [dict(row, adjustment_factor=1.0) for row in inconsistent],
    ):
        with pytest.raises(ValueError, match="prev_close is inconsistent"):
            normalize_signal_snapshot(
                {
                    "universe": universe(), "bars": bars_value, "signals": [],
                    "execution": {}, "source": {},
                },
                strategy_version_artifact_id="artifact_" + "a" * 32,
                strategy_version_id="version_prev_close",
            )


@pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"),
    reason="BYQ_DATABASE_URL is not set",
)
def test_job_worker_is_idempotent_bounded_and_stores_result_by_reference(tmp_path) -> None:
    # The worker and Artifact completion contract require the same persisted
    # workspace identity on the task, Job, and result Artifact. Provision the
    # real tenancy trigger before creating domain rows, as Backend startup does.
    workspace = trusted_agent_context("product-user")["x-byq-workspace-id"]
    research = ResearchStore()
    task = research.create_task({
        "owner_principal": "product-user", "title": "Backtest", "objective": "Native fixture",
        "trace_id": "byq-trace-backtest-test", "idempotency_key": "task-backtest-1",
    })
    assert task["workspace_id"] == workspace
    prepared = prepare_strategy({
        "strategy_id": "MomentumStrategy", "name": "Momentum", "category": "momentum",
        "source_type": "python_script",
        "script": "class CustomStrategy:\n    def generate_signals(self, data, parameters=None):\n        return {}",
    })
    version = research.create_artifact({
        "task_id": task["task_id"], "kind": "strategy_version", "content": strategy_version_content(prepared),
        "lineage": [], "trace_id": task["trace_id"], "idempotency_key": "version-backtest-1",
    })
    version = research.transition("artifact", version["artifact_id"], "validated", "version-backtest-validate")
    approval = research.create_artifact({
        "task_id": task["task_id"], "kind": "strategy_approval", "content": {
            "strategy_version_artifact_id": version["artifact_id"], "decision": "approved",
            "execution_authorized": True, "execution_outcome": "not_started",
        }, "lineage": [{"kind": "artifact", "id": version["artifact_id"]}],
        "trace_id": task["trace_id"], "idempotency_key": "approval-backtest-1",
    })
    approval = research.transition("artifact", approval["artifact_id"], "validated", "approval-backtest-validate")
    payload = request(
        task_id=task["task_id"],
        strategy_version_artifact_id=version["artifact_id"],
        approval_artifact_id=approval["artifact_id"],
    )
    job_request = normalize_backtest_request(
        payload,
        strategy_version_artifact_id=version["artifact_id"],
        approval_artifact_id=approval["artifact_id"],
    )
    jobs = BacktestJobStore()
    job = jobs.create(job_request, owner_principal="product-user")
    assert job["workspace_id"] == task["workspace_id"]
    assert jobs.create(job_request, owner_principal="product-user")["job_id"] == job["job_id"]
    with pytest.raises(BacktestConflict):
        jobs.create({**job_request, "idempotency_key": job_request["idempotency_key"], "manifest": {**job_request["manifest"], "signals": []}}, owner_principal="product-user")

    objects = LocalObjectStore(tmp_path / "objects")
    completed = BacktestWorker(jobs, research, objects).run_once(job["job_id"])
    assert completed["status"] == "completed"
    assert completed["result_reference"]["sha256"] == completed["result_reference"]["object_id"]
    result = json.loads(objects.get(completed["result_reference"]))
    assert result["input_manifest_id"] == job["input_manifest_id"]
    artifact = research.get_artifact(completed["result_artifact_id"])
    assert artifact["kind"] == "backtest_result"
    assert artifact["content"]["result_reference"]["sha256"] == completed["result_reference"]["sha256"]
    assert jobs.claim(job["job_id"]) is None

    def persisted_request(key: str) -> dict[str, object]:
        return normalized(
            task_id=task["task_id"],
            strategy_version_artifact_id=version["artifact_id"],
            approval_artifact_id=approval["artifact_id"],
            idempotency_key=key,
        )

    # A worker process that disappears leaves a recoverable queued job.
    recovery_job_request = persisted_request("backtest-recovery-1")
    recovery_job = jobs.create(recovery_job_request, owner_principal="product-user")
    assert jobs.next_queued_id() == recovery_job["job_id"]
    second_worker_store = BacktestJobStore()
    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(lambda store: store.claim(recovery_job["job_id"]), (jobs, second_worker_store)))
    assert sum(claim is not None for claim in claims) == 1
    assert jobs.get(recovery_job["job_id"])["attempts"] == 1
    second_worker_store.close()
    stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    jobs._execute(
        "UPDATE backtest_jobs SET updated_at = :updated_at WHERE job_id = :job_id",
        {"updated_at": stale, "job_id": recovery_job["job_id"]},
    )
    assert jobs.requeue_stale(older_than_seconds=60) == 1
    assert jobs.get(recovery_job["job_id"])["status"] == "queued"
    restarted_claim = jobs.claim(recovery_job["job_id"])
    assert restarted_claim is not None and restarted_claim["attempts"] == 2
    assert jobs.requeue_stale(older_than_seconds=60) == 0
    with pytest.raises(BacktestConflict, match="claim or result artifact is no longer current"):
        jobs.complete(recovery_job["job_id"], expected_attempt=1,
                      result_reference={"namespace": "backtest-results", "object_id": "stale"},
                      result_artifact_id="artifact_stale", summary={})
    assert jobs.cancel(recovery_job["job_id"])["status"] == "cancelled"
    with pytest.raises(BacktestConflict, match="claim or result artifact is no longer current"):
        jobs.complete(recovery_job["job_id"], expected_attempt=2,
                      result_reference={"namespace": "backtest-results", "object_id": "late"},
                      result_artifact_id="artifact_late", summary={})
    assert jobs.get(recovery_job["job_id"])["result_artifact_id"] is None

    exhausted_job = jobs.create(persisted_request("backtest-exhausted-1"), owner_principal="product-user")
    jobs._execute("UPDATE backtest_jobs SET max_attempts=1 WHERE job_id=:job_id", {"job_id": exhausted_job["job_id"]})
    assert jobs.claim(exhausted_job["job_id"])["attempts"] == 1
    jobs._execute("UPDATE backtest_jobs SET updated_at=:stale WHERE job_id=:job_id",
                  {"stale": stale, "job_id": exhausted_job["job_id"]})
    assert jobs.requeue_stale(older_than_seconds=60) == 0
    assert jobs.get(exhausted_job["job_id"])["status"] == "failed"
    assert jobs.claim(exhausted_job["job_id"]) is None
    assert jobs.next_queued_id() is None

    object_reference = objects.put("backtest-results", b"immutable", media_type="application/json")
    assert objects.get(object_reference) == b"immutable"
    objects._path(object_reference["namespace"], object_reference["object_id"]).write_bytes(b"tampered")
    with pytest.raises(ObjectIntegrityError, match="integrity"):
        objects.get(object_reference)
    objects._path(object_reference["namespace"], object_reference["object_id"]).write_bytes(b"immutable")
    with pytest.raises(BacktestConflict):
        objects.delete_if_unreferenced(object_reference, live_references=[], actor_scope="owner-a", owner_scope="owner-b")
    assert not objects.delete_if_unreferenced(object_reference, live_references=[object_reference], actor_scope="owner", owner_scope="owner")
    assert objects.delete_if_unreferenced(object_reference, live_references=[], actor_scope="owner", owner_scope="owner")
    research.close()
    jobs.close()


def _production_snapshot_bars(
    symbols: int = 300, sessions: int = 727, *, reverse: bool = False,
) -> tuple[list[str], list[dict[str, object]]]:
    """Mirror the full ``build_ready_input`` production field set.

    ``market-data-requirement.v3`` freezes stock_daily/trading_status/price_limits
    fields, so every row carries the adjusted OHLC, previous close, exact
    suspension flag and the up/down price limits.
    """
    symbol_list = [f"{index:06d}.SZ" for index in range(symbols)]
    trade_dates: list[str] = []
    cursor = date(2023, 1, 2)
    while len(trade_dates) < sessions:
        if cursor.weekday() < 5:
            trade_dates.append(cursor.isoformat())
        cursor += timedelta(days=1)
    rows: list[dict[str, object]] = []
    for symbol_index, symbol in enumerate(symbol_list):
        previous = round(10.0 + symbol_index * 0.01, 2)
        for session, trade_date in enumerate(trade_dates):
            close = round(10.0 + symbol_index * 0.01 + (session % 40) * 0.03, 2)
            rows.append({
                "symbol": symbol, "trade_date": trade_date,
                "open": close, "high": round(close * 1.03, 2), "low": round(close * 0.97, 2),
                "close": close, "prev_close": previous, "volume": 12_345_600 + session,
                "is_suspended": session % 997 == 0,
                "up_limit": round(close * 1.1, 2), "down_limit": round(close * 0.9, 2),
            })
            previous = close
    if reverse:
        rows = list(reversed(rows))
    return symbol_list, rows


def _production_snapshot_payload(
    symbols: list[str], rows: list[dict[str, object]],
) -> dict[str, object]:
    signal_dates = sorted({str(row["trade_date"]) for row in rows})[:3]
    return {
        "universe": {
            "universe_id": "production-universe",
            "version_id": "pool-snapshot-production",
            "membership_fingerprint": membership_fingerprint(symbols),
            "symbols": symbols,
        },
        "bars": rows,
        "signals": [
            {"symbol": symbol, "trade_date": trade_date, "side": "buy" if index % 2 else "sell"}
            for index, symbol in enumerate(symbols)
            for trade_date in signal_dates
        ],
        "execution": {"initial_capital": 1_000_000.0, "lot_size": 100},
        "corporate_actions": [
            {"symbol": symbol, "end_date": "2022-12-31", "ex_date": "2023-06-15",
             "cash_dividend_per_share": 0.35, "share_ratio": 0.0}
            for symbol in symbols
        ],
        "benchmark": [
            {"symbol": "000300.CSI", "trade_date": trade_date, "open": 4000.0,
             "high": 4040.0, "low": 3960.0, "close": 4020.0, "prev_close": 4000.0,
             "volume": 1_000_000_000, "amount": 2_000_000_000.0}
            for trade_date in sorted({str(row["trade_date"]) for row in rows})[:727]
        ],
        "source": {
            "producer": "byq-signal-python-v1",
            "data_readiness": {
                "requirement_sha256": "a" * 64, "ready_input_sha256": "b" * 64,
                "research_view_sha256": "c" * 64,
            },
        },
    }


def test_production_snapshot_fits_unchanged_object_bounds() -> None:
    symbols, rows = _production_snapshot_bars()
    assert len(rows) == 300 * 727 == 218_100 > 50_000
    document = normalize_signal_snapshot(
        _production_snapshot_payload(symbols, rows),
        strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_production",
    )
    assert "bars_frame" in document and "bars" not in document
    assert document["bars_frame"]["schema_version"] == "bars_frame.v1"
    assert document["bars_frame"]["basis"] == "snapshot"
    decoded = snapshot_bars(document)
    assert len(decoded) == 218_100
    encoded = _canonical_bytes(document)
    assert len(encoded) < MAX_SNAPSHOT_BYTES
    assert len(encoded) < 32 * 1024 * 1024
    print(f"\nproduction snapshot={len(encoded) / 1024 / 1024:.2f}MiB rows={len(decoded)}")


def test_snapshot_bars_decodes_legacy_and_rejects_corrupt_or_oversized(monkeypatch) -> None:
    legacy_rows = bars()
    assert snapshot_bars({"bars": legacy_rows}) == legacy_rows

    corrupt = {
        "bars_frame": {
            "schema_version": "bars_frame.v1", "basis": "snapshot",
            "symbols": [SYMBOL], "dates": ["2026-01-05"],
            "symbol_index": [0, 0], "date_index": [0, 0],
            "bars_fields": ["close"], "research_fields": ["close"],
            "columns": {"close": [10.0]},
        }
    }
    with pytest.raises(ValueError, match="misaligned"):
        snapshot_bars(corrupt)

    frames = encode_snapshot_bars([
        {"symbol": SYMBOL, "trade_date": f"2026-01-{day:02d}", "open": 10.0, "high": 10.0,
         "low": 10.0, "close": 10.0, "prev_close": 10.0, "volume": 0, "is_suspended": False}
        for day in range(1, 3)
    ])
    monkeypatch.setattr("app.backtest.MAX_BARS", 1)
    with pytest.raises(BacktestResourceExceeded, match="bars exceeds 1 rows"):
        snapshot_bars({"bars_frame": frames})


def test_snapshot_accepts_adr_0047_aggregate_beyond_retired_bound() -> None:
    symbols, aggregate_bars = _production_snapshot_bars(symbols=40, sessions=60)
    payload = {
        "universe": {
            "universe_id": "aggregate-universe",
            "version_id": "aggregate-v1",
            "membership_fingerprint": membership_fingerprint(symbols),
            "symbols": symbols,
        },
        "bars": aggregate_bars,
        "signals": [],
        "execution": {},
        "corporate_actions": [],
        "benchmark": [],
        "source": {},
    }
    first = normalize_signal_snapshot(
        payload,
        strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_aggregate",
    )
    repeat = normalize_signal_snapshot(
        payload,
        strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_aggregate",
    )
    assert len(snapshot_bars(first)) == 40 * 60
    assert first["source"]["content_sha256"] == repeat["source"]["content_sha256"]


def test_snapshot_identity_is_deterministic_across_row_order() -> None:
    symbols, rows = _production_snapshot_bars(symbols=12, sessions=20)
    forward = normalize_signal_snapshot(
        _production_snapshot_payload(symbols, rows),
        strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_order",
    )
    reversed_document = normalize_signal_snapshot(
        _production_snapshot_payload(symbols, list(reversed(rows))),
        strategy_version_artifact_id="artifact_" + "a" * 32,
        strategy_version_id="version_order",
    )
    assert forward["source"]["content_sha256"] == reversed_document["source"]["content_sha256"]
    assert signal_snapshot_content_sha256(forward) == signal_snapshot_content_sha256(reversed_document)
    assert snapshot_bars(forward) == snapshot_bars(reversed_document)


def test_adr_0047_row_bounds_are_shared_and_fail_closed_when_oversized(monkeypatch) -> None:
    assert MAX_BARS == MAX_SIGNALS == AGGREGATE_ROW_LIMIT == 2_000_001

    monkeypatch.setattr("app.backtest.MAX_BARS", 2)
    over_bars = [
        {"symbol": SYMBOL, "trade_date": f"2026-01-{day:02d}", "open": 10.0,
         "high": 10.0, "low": 10.0, "close": 10.0}
        for day in range(1, 4)
    ]
    with pytest.raises(BacktestResourceExceeded, match="bars exceeds 2 rows"):
        normalize_signal_snapshot(
            {
                "universe": {**universe(), "symbols": [SYMBOL]},
                "bars": over_bars,
                "signals": [],
                "execution": {},
                "source": {},
            },
            strategy_version_artifact_id="artifact_" + "a" * 32,
            strategy_version_id="version_oversized",
        )

    monkeypatch.setattr("app.backtest.MAX_SIGNALS", 1)
    monkeypatch.setattr("app.backtest.MAX_BARS", AGGREGATE_ROW_LIMIT)
    with pytest.raises(BacktestResourceExceeded, match="signals exceeds 1 rows"):
        normalize_signal_snapshot(
            {
                "universe": {**universe(), "symbols": [SYMBOL]},
                "bars": bars(),
                "signals": [
                    {"symbol": SYMBOL, "trade_date": "2026-01-05", "side": "buy"},
                    {"symbol": SYMBOL, "trade_date": "2026-01-06", "side": "sell"},
                ],
                "execution": {},
                "source": {},
            },
            strategy_version_artifact_id="artifact_" + "a" * 32,
            strategy_version_id="version_oversized",
        )
