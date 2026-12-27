from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import main
from app.credentials import CredentialCipher, CredentialStore
from app.data_provider import (
    AdjustmentFactor,
    AdjustmentFactorResult,
    CorporateAction,
    CorporateActionResult,
    DailyBar,
    DailyBasicResult,
    DailyResult,
    IndexDailyBar,
    IndexDailyResult,
    IndexWeight,
    IndexWeightResult,
    PriceLimitResult,
    Provenance,
    SecurityMasterResult,
    SecurityRecord,
    SuspensionResult,
    TradingCalendarResult,
    TradingSession,
)
from app.data_sync import DataSyncConflict, DataSyncLeaseLost, DataSyncStore
from app.market_automation import (
    CONVERSATION_REPAIR_ACTOR,
    MarketAutomationConflict,
    MarketAutomationStore,
    run_scheduler_cycle,
    sync_session_supplements,
    sync_supported_index_catalog,
)
from app.market_data import MarketDataStore
from app.market_readiness import MarketReadinessStore
from app.paper_trading import PaperTradingNotFound, PaperTradingStore
from app.security_master import SecurityMasterStore


pytestmark = pytest.mark.skipif(
    not os.environ.get("BYQ_DATABASE_URL"),
    reason="BYQ_DATABASE_URL is not set",
)


class FakeProvider:
    def __init__(self) -> None:
        self.requests = []

    def fetch_daily(self, request):
        normalized = request.normalized()
        self.requests.append(normalized)
        return DailyResult(
            bars=(DailyBar(
                ts_code=str(normalized.ts_code), trade_date="20240102",
                open=10.0, high=11.0, low=9.5, close=10.5,
                pre_close=10.0, change=0.5, pct_chg=5.0,
                vol=1000.0, amount=10500.0,
            ),),
            provenance=Provenance(
                provider="tushare", endpoint="daily", request_fingerprint="safe-fixture",
                retrieved_at="2026-08-22T00:00:00+00:00", cache_hit=False, row_count=1,
            ),
        )

    def fetch_security_master(self, request):
        request.normalized()
        records = (SecurityRecord(
            symbol="000001.SZ", local_symbol="000001", name="平安银行",
            area="深圳", industry="银行", market="主板", exchange="SZSE",
            list_status="L", list_date="19910403", delist_date=None, is_hs="S",
        ),)
        import hashlib
        import json
        dataset_id = hashlib.sha256(json.dumps(
            [item.as_dict() for item in records], ensure_ascii=False,
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        return SecurityMasterResult(
            records=records,
            provenance=Provenance(
                provider="tushare", endpoint="stock_basic", request_fingerprint="security-fixture",
                retrieved_at="2026-08-24T00:00:00+00:00", cache_hit=False, row_count=1,
            ),
            dataset_id=dataset_id,
            statuses=("L", "P", "D"),
        )


def _payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "mode": "range",
        "symbols": ["000001.SZ"],
        "start_date": "20240102",
        "end_date": "20240112",
        "idempotency_key": "sync-create-1",
    }
    payload.update(overrides)
    return payload


def test_sync_job_is_durable_idempotent_and_updates_coverage() -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    provider = FakeProvider()
    created, is_new = jobs.create_job(_payload(), actor="admin")
    assert is_new is True
    assert created["status"] == "queued"

    completed = jobs.run_job(created["job_id"], provider_factory=lambda: provider, market_store=market)
    assert completed["status"] == "completed"
    assert completed["rows_received"] == 1
    assert completed["rows_inserted"] == 1
    assert completed["symbol_results"][0]["date_min"] == "20240102"
    assert market.get_bar("000001.SZ", "20240102")["data_source"] == "tushare"

    replay, is_new = jobs.create_job(_payload(), actor="admin")
    assert is_new is False
    assert replay["job_id"] == created["job_id"]
    coverage = jobs.coverage_audit()
    assert coverage["quality"] == "observed"
    assert coverage["completeness_claimed"] is False
    assert coverage["row_count"] == 1
    assert coverage["symbols"][0]["symbol"] == "000001.SZ"
    assert coverage["groups"] == [{
        "data_source": "tushare", "asset_type": "stock", "row_count": 1,
        "symbol_count": 1, "date_min": "20240102", "date_max": "20240102",
    }]

    market.import_bars([{
        "symbol": "600000.SH", "trade_date": "20240103", "open": 8.0,
        "high": 8.5, "low": 7.8, "close": 8.2, "volume": 500.0,
        "amount": 4100.0, "adjust": "none", "asset_type": "stock",
        "data_source": "tushare", "volume_unit": "lots",
        "amount_unit": "thousand_cny", "provenance": {"fixture": True},
    }])
    replayed = market.import_bars([{
        "symbol": "600000.SH", "trade_date": "20240103", "open": 8.0,
        "high": 8.5, "low": 7.8, "close": 8.2, "volume": 500.0,
        "amount": 4100.0, "adjust": "none", "asset_type": "stock",
        "data_source": "tushare", "volume_unit": "lots",
        "amount_unit": "thousand_cny", "provenance": {"fixture": True},
    }])
    assert replayed["kept"] == 1
    updated_coverage = jobs.coverage_audit()
    assert updated_coverage["row_count"] == 2
    assert updated_coverage["symbol_count"] == 2
    assert updated_coverage["date_max"] == "20240103"
    jobs.close()
    market.close()


def test_trusted_repair_replaces_only_non_authoritative_daily_bar() -> None:
    market = MarketDataStore()
    fixture = {
        "symbol": "000001.SZ", "trade_date": "20260106", "open": 10.1,
        "high": 10.7, "low": 10.0, "close": 10.6, "volume": 100.0,
        "amount": 1000.0, "adjust": "none", "asset_type": "stock",
        "data_source": "phase48_fixture", "volume_unit": "lots",
        "amount_unit": "thousand_cny", "provenance": {"fixture": True},
    }
    authoritative = {
        **fixture, "open": 11.5, "high": 11.8, "low": 11.3, "close": 11.6,
        "data_source": "tushare", "provenance": {"provider": "tushare"},
    }
    market.import_bars([fixture])

    report = market.import_bars([authoritative], replace_non_authoritative=True)

    assert report["replaced"] == 1
    stored = market.get_bar("000001.SZ", "20260106")
    assert stored is not None
    assert stored["data_source"] == "tushare"
    assert stored["open"] == 11.5
    replay = market.import_bars(
        [{**authoritative, "close": 99.0}], replace_non_authoritative=True,
    )
    assert replay["replaced"] == 0
    assert market.get_bar("000001.SZ", "20260106")["close"] == 11.6
    market.close()


def test_sync_job_rejects_unbounded_invalid_and_conflicting_requests() -> None:
    jobs = DataSyncStore()
    with pytest.raises(ValueError, match="366"):
        jobs.create_job(_payload(end_date="20260101"), actor="admin")
    with pytest.raises(ValueError, match="366"):
        jobs.create_job(
            _payload(start_date="20240101", end_date="20250101"),
            actor="admin",
        )
    with pytest.raises(ValueError, match="canonical"):
        jobs.create_job(_payload(symbols=["000001"]), actor="admin")
    jobs.create_job(_payload(), actor="admin")
    with pytest.raises(DataSyncConflict, match="reused"):
        jobs.create_job(_payload(symbols=["600000.SH"]), actor="admin")
    jobs.close()


def test_sync_rejects_provider_rows_outside_requested_range() -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    provider = FakeProvider()
    created, _ = jobs.create_job(
        _payload(start_date="20240103", end_date="20240112"),
        actor="admin",
    )

    completed = jobs.run_job(
        created["job_id"],
        provider_factory=lambda: provider,
        market_store=market,
    )

    assert completed["status"] == "failed"
    assert completed["symbol_results"][0]["error_code"] == "provider_protocol_error"
    assert market.get_bar("000001.SZ", "20240102") is None
    jobs.close()
    market.close()


def test_incremental_sync_starts_after_latest_persisted_bar() -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    provider = FakeProvider()
    market.import_bars([{
        "symbol": "000001.SZ", "trade_date": "20240102", "open": 10.0,
        "high": 11.0, "low": 9.5, "close": 10.5, "volume": 1000.0,
        "amount": 10500.0, "adjust": "none", "asset_type": "stock",
        "data_source": "tushare", "volume_unit": "lots",
        "amount_unit": "thousand_cny", "provenance": {"fixture": True},
    }])
    created, _ = jobs.create_job(_payload(
        mode="incremental", start_date="20240101", end_date="20240102",
        idempotency_key="incremental-current",
    ), actor="admin")

    completed = jobs.run_job(created["job_id"], provider_factory=lambda: provider, market_store=market)

    assert completed["status"] == "completed"
    assert completed["symbol_results"][0]["message"] == "already_current"
    assert provider.requests == []
    jobs.close()
    market.close()


def test_worker_restart_skips_symbols_with_durable_results() -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    provider = FakeProvider()
    created, _ = jobs.create_job(_payload(
        symbols=["000001.SZ", "600000.SH"],
        idempotency_key="sync-restart-checkpoint",
    ), actor="admin")
    market.import_bars([{
        "symbol": "000001.SZ", "trade_date": "20240102", "open": 10.0,
        "high": 11.0, "low": 9.5, "close": 10.5, "volume": 1000.0,
        "amount": 10500.0, "adjust": "none", "asset_type": "stock",
        "data_source": "tushare", "volume_unit": "lots",
        "amount_unit": "thousand_cny", "provenance": {"fixture": True},
    }])
    jobs._execute(
        """UPDATE data_sync_jobs SET status = 'running', progress = 50,
           rows_received = 1, rows_inserted = 1,
           symbol_results_json = :results, attempts = 1, worker_id = 'dead-worker',
           lease_token = 'expired-claim', lease_expires_at = NOW() - INTERVAL '1 second'
           WHERE job_id = :job_id""",
        {
            "job_id": created["job_id"],
            "results": [{
                "symbol": "000001.SZ", "status": "completed", "rows_received": 1,
                "rows_inserted": 1, "rows_kept": 0,
                "date_min": "20240102", "date_max": "20240102",
            }],
        },
    )

    claim = jobs.claim_job(created["job_id"], worker_id="replacement-worker")
    assert claim is not None
    completed = jobs.run_claimed_job(claim, provider_factory=lambda: provider, market_store=market)

    assert completed is not None
    assert completed["job_id"] == created["job_id"]
    assert completed["status"] == "completed"
    assert [request.ts_code for request in provider.requests] == ["600000.SH"]
    assert [item["symbol"] for item in completed["symbol_results"]] == ["000001.SZ", "600000.SH"]
    assert "lease_token" not in completed and "worker_id" not in completed
    jobs.close()
    market.close()


def test_concurrent_workers_receive_only_one_sync_job_claim() -> None:
    first_store = DataSyncStore()
    second_store = DataSyncStore()
    created, _ = first_store.create_job(_payload(idempotency_key="sync-concurrent-claim"), actor="admin")
    barrier = Barrier(2)

    def try_claim(store: DataSyncStore, worker_id: str):
        barrier.wait(timeout=5)
        try:
            return store.claim_job(created["job_id"], worker_id=worker_id)
        except DataSyncConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(
            lambda args: try_claim(*args),
            [(first_store, "worker-one"), (second_store, "worker-two")],
        ))

    acquired = [claim for claim in claims if claim is not None]
    assert len(acquired) == 1
    assert acquired[0]["lease_token"]
    assert first_store._fetch_one(
        "SELECT attempts FROM data_sync_jobs WHERE job_id = :job_id",
        {"job_id": created["job_id"]},
    )["attempts"] == 1
    first_store.close()
    second_store.close()


def test_expired_provider_call_cannot_checkpoint_and_recovery_is_bounded() -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    created, _ = jobs.create_job(_payload(idempotency_key="sync-expired-provider"), actor="admin")

    class ExpiringProvider(FakeProvider):
        def fetch_daily(self, request):
            jobs._execute(
                "UPDATE data_sync_jobs SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE job_id = :job_id",
                {"job_id": created["job_id"]},
            )
            return super().fetch_daily(request)

    claim = jobs.claim_job(created["job_id"], worker_id="slow-worker")
    assert claim is not None
    with pytest.raises(DataSyncLeaseLost, match="expired"):
        jobs.run_claimed_job(claim, provider_factory=ExpiringProvider, market_store=market)
    assert market.get_bar("000001.SZ", "20240102") is None
    assert jobs.get_job(created["job_id"])["status"] == "running"

    recovery_claim = jobs.claim_job(created["job_id"], worker_id="recovery-worker")
    assert recovery_claim is not None
    completed = jobs.run_claimed_job(recovery_claim, provider_factory=FakeProvider, market_store=market)
    assert completed is not None and completed["status"] == "completed"
    assert market.get_bar("000001.SZ", "20240102") is not None
    assert jobs._fetch_one(
        "SELECT attempts FROM data_sync_jobs WHERE job_id = :job_id", {"job_id": created["job_id"]},
    )["attempts"] == 2

    exhausted, _ = jobs.create_job(_payload(idempotency_key="sync-attempts-exhausted"), actor="admin")
    jobs._execute(
        """UPDATE data_sync_jobs SET status = 'running', attempts = 3,
           lease_token = 'expired-claim', lease_expires_at = NOW() - INTERVAL '1 second'
           WHERE job_id = :job_id""",
        {"job_id": exhausted["job_id"]},
    )
    assert jobs.claim_job(exhausted["job_id"], worker_id="recovery-worker") is None
    failed = jobs.get_job(exhausted["job_id"])
    assert failed["status"] == "failed"
    assert failed["error_code"] == "worker_attempts_exhausted"

    queued, _ = jobs.create_job(_payload(idempotency_key="sync-queue-ahead-of-exhausted"), actor="admin")
    exhausted_poll, _ = jobs.create_job(_payload(idempotency_key="sync-poll-exhausted"), actor="admin")
    jobs._execute(
        """UPDATE data_sync_jobs SET status = 'running', attempts = 3,
           lease_token = 'expired-poll-claim', lease_expires_at = NOW() - INTERVAL '1 second'
           WHERE job_id = :job_id""",
        {"job_id": exhausted_poll["job_id"]},
    )
    next_claim = jobs.claim_next_job(worker_id="poll-worker")
    assert next_claim is not None and next_claim["job_id"] == queued["job_id"]
    assert jobs.get_job(exhausted_poll["job_id"])["status"] == "failed"
    jobs.close()
    market.close()


def test_market_import_rolls_back_when_checkpoint_cannot_commit(monkeypatch) -> None:
    jobs = DataSyncStore()
    market = MarketDataStore()
    created, _ = jobs.create_job(_payload(idempotency_key="sync-checkpoint-rollback"), actor="admin")
    claim = jobs.claim_job(created["job_id"], worker_id="rollback-worker")
    assert claim is not None

    def reject_checkpoint(*_args, **_kwargs):
        raise DataSyncLeaseLost("checkpoint rejected")

    monkeypatch.setattr(jobs, "_set_progress", reject_checkpoint)
    with pytest.raises(DataSyncLeaseLost, match="checkpoint rejected"):
        jobs.run_claimed_job(claim, provider_factory=FakeProvider, market_store=market)
    assert market.get_bar("000001.SZ", "20240102") is None
    assert jobs.get_job(created["job_id"])["status"] == "running"
    jobs.close()
    market.close()


def test_orchestrated_job_public_projection_is_bounded() -> None:
    jobs = DataSyncStore()
    symbols = [f"{index:06d}.SZ" for index in range(501)]
    created, _ = jobs.create_job(_payload(
        symbols=symbols,
        selection={"type": "security_master", "snapshot_id": "snapshot_fixture"},
        idempotency_key="orchestrated-bounds",
    ), actor="admin")

    assert created["symbol_count"] == 501
    assert len(created["symbols"]) == 100
    assert created["symbols_truncated"] is True
    jobs.close()


def test_stock_pool_selection_uses_trusted_owner_and_freezes_snapshot(monkeypatch) -> None:
    paper = PaperTradingStore()
    pool = paper.create_pool(
        {"name": "Alice catalogue", "symbols": ["600000.SH", "000001.SZ"]},
        trusted_owner="alice",
    )
    snapshot = paper.get_pool_snapshot(pool["current_snapshot_id"], trusted_owner="alice")
    monkeypatch.setattr(main, "paper_store", paper)
    monkeypatch.setattr(
        main, "_required_agent_context",
        lambda _request: {"owner_principal": "bob", "workspace_id": "workspace_bob"},
    )
    payload = _payload(
        symbols=[],
        selection={"type": "stock_pool", "snapshot_id": pool["current_snapshot_id"]},
    )

    with pytest.raises(PaperTradingNotFound):
        main._resolved_daily_sync_payload(payload, object())

    monkeypatch.setattr(
        main, "_required_agent_context",
        lambda _request: {"owner_principal": "alice", "workspace_id": "workspace_alice"},
    )
    resolved = main._resolved_daily_sync_payload(payload, object())
    assert resolved["symbols"] == ["000001.SZ", "600000.SH"]
    assert resolved["selection"] == {
        "type": "stock_pool",
        "pool_id": pool["pool_id"],
        "snapshot_id": pool["current_snapshot_id"],
        "membership_fingerprint": snapshot["membership_fingerprint"],
    }
    paper.close()


def test_backend_data_center_routes_are_admin_scoped_and_secret_free(monkeypatch) -> None:
    credentials = CredentialStore(cipher=CredentialCipher.for_test({"test": bytes(range(32))}, "test"))
    jobs = DataSyncStore()
    securities = SecurityMasterStore()
    market = MarketDataStore()
    automation = MarketAutomationStore()
    provider = FakeProvider()
    monkeypatch.setattr(main, "credential_store", credentials)
    monkeypatch.setattr(main, "data_sync_store", jobs)
    monkeypatch.setattr(main, "security_master_store", securities)
    monkeypatch.setattr(main, "market_data_store", market)
    monkeypatch.setattr(main, "market_automation_store", automation)
    monkeypatch.setattr(main, "data_provider", provider)
    client = TestClient(main.app)
    admin = {"x-byq-actor-principal": "admin", "x-byq-actor-role": "admin"}

    created = client.post(
        "/v1/data-sources/tushare/credentials",
        headers=admin,
        json={"label": "系统 Tushare", "secret": "phase39-secret-token", "idempotency_key": "source-http-1"},
    )
    assert created.status_code == 201
    assert "phase39-secret-token" not in created.text
    denied = client.post(
        "/v1/data-sources/tushare/test",
        headers={"x-byq-actor-principal": "alice", "x-byq-actor-role": "user"},
        json={"symbol": "000001.SZ", "trade_date": "20240102"},
    )
    assert denied.status_code == 403
    tested = client.post(
        "/v1/data-sources/tushare/test",
        headers=admin,
        json={"symbol": "000001.SZ", "trade_date": "20240102"},
    )
    assert tested.status_code == 200
    assert tested.json()["test"]["status"] == "passed"

    master = client.post(
        "/v1/data-sync/security-master/jobs",
        headers=admin,
        json={"idempotency_key": "security-http-1"},
    )
    assert master.status_code == 201
    assert master.json()["job"]["status"] == "queued"
    master_job = client.get(f"/v1/data-sync/security-master/jobs/{master.json()['job']['job_id']}", headers=admin)
    assert master_job.json()["job"]["status"] == "completed"
    catalogue = client.get("/v1/data-center/securities?query=平安&statuses=L", headers=admin)
    assert catalogue.status_code == 200
    assert catalogue.json()["securities"][0]["symbol"] == "000001.SZ"

    orchestrated = client.post("/v1/data-sync/jobs", headers=admin, json={
        "mode": "range",
        "selection": {"type": "security_master", "statuses": ["L"], "exchanges": ["SZSE"]},
        "start_date": "20240102",
        "end_date": "20240102",
        "idempotency_key": "security-selection-sync-1",
    })
    assert orchestrated.status_code == 201
    assert orchestrated.json()["job"]["symbol_count"] == 1
    assert orchestrated.json()["job"]["selection"]["snapshot_id"] == master_job.json()["job"]["snapshot_id"]
    orchestrated_job = jobs.run_job(
        orchestrated.json()["job"]["job_id"],
        provider_factory=lambda: provider, market_store=market,
    )
    assert orchestrated_job is not None and orchestrated_job["status"] == "completed"

    synced = client.post("/v1/data-sync/jobs", headers=admin, json=_payload(idempotency_key="source-http-sync-1"))
    assert synced.status_code == 201
    assert synced.json()["job"]["status"] == "queued"
    synced_by_worker = jobs.run_job(
        synced.json()["job"]["job_id"],
        provider_factory=lambda: provider, market_store=market,
    )
    assert synced_by_worker is not None
    assert synced_by_worker["job_id"] == synced.json()["job"]["job_id"]
    completed = client.get(f"/v1/data-sync/jobs/{synced.json()['job']['job_id']}", headers=admin)
    assert completed.status_code == 200
    assert completed.json()["job"]["status"] == "completed"
    status = client.get("/v1/data-center/status", headers=admin)
    assert status.status_code == 200
    assert status.json()["source"]["credentials"][0]["masked"].endswith("oken")
    assert status.json()["coverage"]["row_count"] == 1
    assert status.json()["schema_version"] == "data-center.v3"
    assert any(task["kind"] == "manual_sync" for task in status.json()["data_tasks"])
    assert status.json()["security_master"]["total"] == 1
    assert "phase39-secret-token" not in status.text
    catalogue_path = "/v1/data-center/capabilities"
    assert client.get(catalogue_path).status_code == 401
    capabilities = client.get(catalogue_path, headers={
        "x-byq-actor-principal": "research-reader", "x-byq-actor-role": "user",
    })
    assert capabilities.status_code == 200
    payload = capabilities.json()
    assert payload["schema_version"] == "market-data-capabilities.v1"
    assets = payload["asset_status"]
    assert assets["stock_basic"]["total"] == assets["stock_basic"]["listed"] == 1
    assert assets["stock_basic"]["paused"] == assets["stock_basic"]["delisted"] == 0
    assert assets["stock_basic"]["quarantined"] == 0
    assert assets["stock_basic"]["last_sync_at"]
    stock_basic = next(v for v in assets["interfaces"] if v["endpoint"] == "stock_basic")
    assert stock_basic["status"] == "observed" and stock_basic["credential_binding"] == "unverified"
    assert any(v["kind"] == "stock_basic" and v["status"] == "completed" for v in assets["recent_syncs"])
    assert "股票名录共 1 条" in payload["answer_guidance"]
    for private in ("requested_by", "error_message", "credential_id", "snapshot_id", "job_id", "idempotency_key"):
        assert private not in str(assets)
    assert payload["provider_access_checked"] is False
    assert payload["coverage_completeness_claimed"] is False
    datasets = {item["id"]: item for item in payload["datasets"]}
    assert set(datasets) == {
        "stock_daily", "stock_valuation", "stock_fundamentals", "index_daily", "index_valuation", "sw2021_comparison", "sw2021_breadth",
        "market_series", "fund_nav_research", "etf_price_share_research", "fund_holdings_research", "cn_macro_release_research",
        "fund_dividend_research", "etf_split_research",
    }
    for key, symbol in (
        ("fund_nav_research", "015915.OF"), ("etf_price_share_research", "512480.SH"),
        ("fund_holdings_research", "512480.SH"), ("fund_dividend_research", "510880.SH"),
        ("etf_split_research", "512480.SH"),
    ):
        assert datasets[key]["symbols"] == [symbol]
        assert datasets[key]["admin_preparation_scope"] == key
        assert datasets[key]["availability"]["generic_preparation"]["status"] == "bounded_scope_registered"
        assert datasets[key]["availability"]["backtest_eligibility"]["status"] == "not_eligible"
    ordinary = {"x-byq-actor-principal": "research-reader", "x-byq-actor-role": "user"}
    event_scopes = ("fund_holdings_research", "fund_dividend_research", "etf_split_research")
    for key in event_scopes:
        event_scope = {"scope_kind": key, **datasets[key]["qualification_window"]}
        preparation_path = "/v1/data-center/research-preparations"
        assert client.post(preparation_path, headers=ordinary, json=event_scope).status_code == 403
        assert client.post("/v1/data/research/fund", headers=ordinary, json=event_scope).status_code == 401
        assert client.post(preparation_path, headers=admin, json={
            **event_scope, "end_date": "2026-12-11",
        }).status_code == 422
        queued = client.post(preparation_path, headers=admin, json=event_scope)
        assert queued.status_code == 200
        assert queued.json()["status"] == "queued"
        replayed = client.post(preparation_path, headers=admin, json=event_scope)
        assert replayed.json()["request_id"] == queued.json()["request_id"]
    assert datasets["sw2021_comparison"]["read_tool"] == "byq_market_industry_comparison"
    for capability in ("sw2021_comparison", "sw2021_breadth"):
        assert datasets[capability]["preparation_scope"] == capability
        assert datasets[capability]["preparation_symbols"] == ["SW2021"]
        assert datasets[capability]["availability"]["generic_preparation"]["status"] == "bounded_scope_registered"
    assert datasets["sw2021_comparison"]["availability"]["backtest_eligibility"]["status"] == "not_eligible"
    assert datasets["index_valuation"]["symbols"] == ["000905.SH"]
    assert datasets["index_daily"]["preparation_scope"] == "conversation_index_history"
    assert datasets["index_valuation"]["preparation_scope"] == "conversation_index_valuation"
    assert "preparation_scope" not in datasets["stock_daily"]
    assert datasets["stock_daily"]["observed_coverage"]["windows"] == [
        {"start_date": "20240102", "end_date": "20240102"}
    ]
    assert datasets["index_daily"]["observed_coverage"]["windows"] == []
    assert all(item["capability_id"] == item["id"] for item in datasets.values())
    assert datasets["index_daily"]["asset_type"] == "index"
    assert datasets["stock_daily"]["asset_type"] == "stock"
    assert datasets["index_daily"]["availability"]["provider_access"] == {
        "status": "unknown", "checked_at": None, "source": None,
    }
    assert datasets["index_daily"]["availability"]["persisted_coverage"]["status"] == "no_rows_observed"
    assert datasets["stock_daily"]["availability"]["persisted_coverage"]["status"] == "bounds_observed"
    checked_at = datasets["stock_daily"]["availability"]["persisted_coverage"]["checked_at"]
    assert datetime.fromisoformat(checked_at).tzinfo is not None
    assert datasets["index_daily"]["availability"]["generic_preparation"]["status"] == "bounded_scope_registered"
    assert datasets["stock_daily"]["availability"]["generic_preparation"]["status"] == "not_registered"
    assert datasets["index_daily"]["availability"]["backtest_eligibility"]["status"] == "requires_approved_strategy"
    daily_contract = datasets["index_daily"]["research_contract"]
    valuation_contract = datasets["index_valuation"]["research_contract"]
    assert daily_contract["pagination"] == {"default_limit": 20, "max_limit": 200, "max_offset": 7500}
    assert daily_contract["version"]["required_after_first_page"] is True
    assert daily_contract["publication"]["applies_to"] == ["preparation", "unsealed_read"]
    assert daily_contract["publication"]["allow_verified_closed_session"] is False
    assert valuation_contract["publication"]["applies_to"] == ["preparation", "unsealed_read"]
    assert valuation_contract["publication"]["allow_verified_closed_session"] is True
    assert "research_contract" not in datasets["stock_daily"]
    assert "phase39-secret-token" not in capabilities.text
    monkeypatch.setattr(
        main.ml_training_store, "list_recent",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("summary loaded ML runs")),
    )
    summary = client.get("/v1/data-center/status?view=summary", headers=admin)
    assert summary.status_code == 200
    assert summary.json()["data_tasks"] == []
    assert summary.json()["automation"]["jobs"] == []
    assert summary.json()["coverage"]["row_count"] == 1
    config = client.put("/v1/data-sync/automation/config", headers=admin, json={
        "enabled": True, "schedule_time": "18:30", "catchup_days": 7,
        "security_master_enabled": True, "expected_version": 1,
        "idempotency_key": "automation-http-config-1",
    })
    assert config.status_code == 200
    assert config.json()["config"]["enabled"] is True
    run_now = client.post(
        "/v1/data-sync/automation/run-now", headers=admin,
        json={"idempotency_key": "automation-http-run-1"},
    )
    assert run_now.status_code == 202
    assert run_now.json()["run_request"]["status"] == "queued"
    denied_automation = client.put(
        "/v1/data-sync/automation/config",
        headers={"x-byq-actor-principal": "alice", "x-byq-actor-role": "user"},
        json={},
    )
    assert denied_automation.status_code == 403
    credentials.close()
    jobs.close()
    securities.close()
    market.close()
    automation.close()


class FakeAutomationProvider:
    def __init__(self) -> None:
        self.calendar_requests = []
        self.daily_requests = []
        self.index_weight_requests: list[str] = []

    def fetch_trading_calendar(self, request):
        normalized = request.normalized()
        self.calendar_requests.append(normalized)
        sessions = tuple(
            session for session in (
                TradingSession("20260823", False, "20260821"),
                TradingSession("20260824", True, "20260821"),
                TradingSession("20260825", True, "20260824"),
            )
            if normalized.start_date <= session.trade_date <= normalized.end_date
        )
        return TradingCalendarResult(
            sessions=sessions,
            provenance=Provenance(
                provider="tushare", endpoint="trade_cal", request_fingerprint="calendar-fixture",
                retrieved_at="2026-08-25T10:31:00+00:00", cache_hit=False,
                row_count=len(sessions),
            ),
        )

    def fetch_daily(self, request):
        normalized = request.normalized()
        self.daily_requests.append(normalized)
        trade_date = str(normalized.trade_date)
        return DailyResult(
            bars=(
                DailyBar("000001.SZ", trade_date, 10, 11, 9, 10.5, 10, .5, 5, 100, 2000),
                DailyBar("600000.SH", trade_date, 8, 8.5, 7.8, 8.2, 8, .2, 2.5, 80, 1200),
            ),
            provenance=Provenance(
                provider="tushare", endpoint="daily", request_fingerprint=f"daily-{trade_date}",
                retrieved_at="2026-08-25T10:32:00+00:00", cache_hit=False, row_count=2,
            ),
        )

    def fetch_index_weights(self, symbol: str, start_date: str, end_date: str):
        self.index_weight_requests.append(symbol)
        return IndexWeightResult(
            weights=(
                IndexWeight(symbol, "000001.SZ", "20260731", 60.0),
                IndexWeight(symbol, "600000.SH", "20260731", 40.0),
            ),
            provenance=Provenance(
                provider="tushare", endpoint="index_weight",
                request_fingerprint=f"automation-weights-{symbol}",
                retrieved_at="2026-08-29T00:00:00+00:00", cache_hit=False, row_count=2,
            ),
        )


class FakeMultiIndexProvider:
    def __init__(self, failed_symbol: str | None = None) -> None:
        self.failed_symbol = failed_symbol
        self.requests: list[str] = []

    def fetch_index_weights(self, symbol: str, start_date: str, end_date: str):
        self.requests.append(symbol)
        if symbol == self.failed_symbol:
            raise ProviderProtocolError("fixture index failure")
        return IndexWeightResult(
            weights=(
                IndexWeight(symbol, "000001.SZ", "20260731", 60.0),
                IndexWeight(symbol, "600000.SH", "20260731", 40.0),
            ),
            provenance=Provenance(
                provider="tushare", endpoint="index_weight",
                request_fingerprint=f"weights-{symbol}",
                retrieved_at="2026-08-29T00:00:00+00:00", cache_hit=False, row_count=2,
            ),
        )


def test_closed_multi_index_sync_isolated_and_snapshot_verified() -> None:
    readiness = MarketReadinessStore()
    provider = FakeMultiIndexProvider(failed_symbol="000688.SH")

    first = sync_supported_index_catalog("20260829", provider=provider, readiness_store=readiness)

    assert first["status"] == "partial"
    assert first["ready_count"] == 5
    assert len(provider.requests) == 6
    assert next(item for item in first["items"] if item["index_symbol"] == "000688.SH")["status"] == "failed"
    evidence = readiness._execute(
        "SELECT index_symbol,member_count,weight_sum,status FROM market_index_weight_snapshots ORDER BY index_symbol"
    )
    assert len(evidence) == 5
    assert all(item["member_count"] == 2 and item["weight_sum"] == "100" for item in evidence)

    repaired = sync_supported_index_catalog(
        "20260829", provider=FakeMultiIndexProvider(), readiness_store=readiness,
    )
    assert repaired["status"] == "completed"
    assert repaired["ready_count"] == 6
    readiness.close()


def test_scheduler_persists_bounded_index_catalogue_summary() -> None:
    automation = MarketAutomationStore()
    readiness = MarketReadinessStore()
    provider = FakeAutomationProvider()

    run_scheduler_cycle(
        automation, provider_factory=lambda: provider, worker_id="index-catalogue-worker",
        now=datetime(2026, 8, 29, 18, 31, tzinfo=ZoneInfo("Asia/Shanghai")),
        force=True, readiness_store=readiness,
    )

    assert len(provider.index_weight_requests) == 6
    summary = automation.status()["index_catalog_sync_runs"]
    assert len(summary) == 1
    assert summary[0]["status"] == "completed"
    assert summary[0]["requested_by"] == "run-now"
    assert summary[0]["result_json"]["ready_count"] == 6
    readiness.close()
    automation.close()


def test_daily_automation_uses_open_sessions_and_full_market_snapshots() -> None:
    automation = MarketAutomationStore()
    market = MarketDataStore()
    provider = FakeAutomationProvider()
    config = automation.get_config()
    updated = automation.update_config({
        "enabled": True,
        "schedule_time": "18:30",
        "catchup_days": 3,
        "security_master_enabled": True,
        "expected_version": config["version"],
        "idempotency_key": "automation-config-1",
    }, actor="admin")
    assert updated["timezone"] == "Asia/Shanghai"

    created = run_scheduler_cycle(
        automation,
        provider_factory=lambda: provider,
        worker_id="test-worker",
        now=datetime(2026, 8, 25, 18, 31, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    assert [item["trade_date"] for item in created] == ["20260824", "20260825"]
    assert len(provider.calendar_requests) == 1
    assert run_scheduler_cycle(
        automation,
        provider_factory=lambda: provider,
        worker_id="test-worker",
        now=datetime(2026, 8, 25, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    ) == []
    assert len(provider.calendar_requests) == 1

    for expected_date in ("20260824", "20260825"):
        job = automation.claim_next_job(
            worker_id="test-worker",
            now=datetime(2026, 8, 25, 18, 31, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        assert job is not None and job["trade_date"] == expected_date
        completed = automation.execute_job(job, provider=provider, market_store=market)
        assert completed["status"] == "completed"
        assert completed["rows_received"] == 2
    assert market.get_bar("000001.SZ", "20260825")["pre_close"] == 10
    status = automation.status()
    assert status["latest_complete_session"]["trade_date"] == "20260825"
    assert status["latest_complete_session"]["row_count"] == 2
    context = automation.market_session_context(
        now=datetime(2026, 8, 25, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    assert context == {
        "schema_version": "market-session-context.v1",
        "exchange": "SSE",
        "timezone": "Asia/Shanghai",
        "evaluated_at": "2026-08-25T19:00:00+08:00",
        "current_date": "20260825",
        "current_session": {
            "state": "open",
            "pre_open": False,
            "calendar_verified": True,
            "previous_open_date": "20260824",
            "calendar_retrieved_at": "2026-08-25T10:31:00+00:00",
        },
        "calendar_through_date": "20260825",
        "latest_complete_session": {
            "trade_date": "20260825",
            "row_count": 2,
            "verified_at": context["latest_complete_session"]["verified_at"],
        },
        "source": "persisted_byq",
        "live_provider_called": False,
    }
    closed_context = automation.market_session_context(
        now=datetime(2026, 8, 23, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    assert closed_context["current_session"]["state"] == "closed"
    assert closed_context["current_session"]["pre_open"] is False
    assert closed_context["current_session"]["calendar_verified"] is True
    assert closed_context["current_session"]["previous_open_date"] == "20260821"
    assert closed_context["calendar_through_date"] == "20260823"
    assert closed_context["latest_complete_session"] is None
    automation.close()
    market.close()


def test_current_calendar_refresh_runs_before_schedule_and_deduplicates_verified_dates() -> None:
    automation = MarketAutomationStore()
    provider = FakeAutomationProvider()
    config = automation.get_config()
    automation.update_config({
        "enabled": True,
        "schedule_time": "18:30",
        "catchup_days": 3,
        "security_master_enabled": True,
        "expected_version": config["version"],
        "idempotency_key": "automation-current-calendar-refresh",
    }, actor="admin")
    before_schedule = datetime(2026, 8, 25, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    assert automation.refresh_current_calendar_if_missing(
        lambda: provider, now=before_schedule,
    ) is True
    assert [(item.start_date, item.end_date) for item in provider.calendar_requests] == [
        ("20260825", "20260825"),
    ]
    context = automation.market_session_context(now=before_schedule)
    assert context["current_session"]["state"] == "open"
    assert context["current_session"]["calendar_verified"] is True
    for hour, minute, pre_open in [(8, 45, True), (9, 14, True), (9, 15, False)]:
        local = before_schedule.replace(hour=hour, minute=minute)
        assert automation.market_session_context(now=local)["current_session"]["pre_open"] is pre_open
    assert automation.claim_next_job(worker_id="test-worker", now=before_schedule) is None

    assert automation.refresh_current_calendar_if_missing(
        lambda: provider, now=before_schedule,
    ) is False
    assert run_scheduler_cycle(
        automation, provider_factory=lambda: provider, worker_id="test-worker",
        now=before_schedule,
    ) == []
    assert len(provider.calendar_requests) == 1
    automation.close()


def test_current_calendar_refresh_obeys_existing_automation_switch() -> None:
    automation = MarketAutomationStore()
    provider = FakeAutomationProvider()
    now = datetime(2026, 8, 25, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    assert automation.refresh_current_calendar_if_missing(lambda: provider, now=now) is False
    assert provider.calendar_requests == []
    automation.close()


def test_repair_enqueue_returns_jobs_only_after_transaction_commit() -> None:
    automation = MarketAutomationStore()
    provider = FakeAutomationProvider()
    automation.refresh_calendar(provider, start_date="20260823", end_date="20260825")

    created = automation.enqueue_dates(["20260824", "20260825"], scheduled_by="ml-training")

    assert [(item["trade_date"], item["status"]) for item in created] == [
        ("20260824", "queued"),
        ("20260825", "queued"),
    ]
    assert automation.enqueue_dates(["20260824", "20260825"], scheduled_by="ml-training") == []
    first_job = created[0]
    automation._execute(
        "UPDATE market_session_sync_jobs SET status='completed' WHERE job_id=:id",
        {"id": first_job["job_id"]},
    )
    automation._execute("""INSERT INTO market_session_completeness
        (trade_date,state,row_count,dataset_sha256,request_fingerprint,verified_at,job_id)
        VALUES ('20260824','provider_snapshot_with_declared_inputs_complete',2,
                'data','request',now(),:id)""", {"id": first_job["job_id"]})
    assert automation.enqueue_dates(["20260824"], scheduled_by="ml-training") == []
    forced = automation.enqueue_dates(
        ["20260824"], scheduled_by="ml-training", force_completed=True,
    )
    assert [(item["trade_date"], item["status"]) for item in forced] == [
        ("20260824", "queued"),
    ]
    automation.close()


def test_conversation_preparation_cannot_requeue_same_date_repeatedly() -> None:
    automation = MarketAutomationStore()
    automation.refresh_calendar(FakeAutomationProvider(), start_date="20260824", end_date="20260824")
    dates = ["20260824"]
    original = automation.enqueue_dates(dates, scheduled_by="scheduler")[0]
    mark_failed = """UPDATE market_session_sync_jobs SET status='failed', attempts=4,
        completed_at=:completed_at,error_code='provider_unavailable' WHERE job_id=:id"""
    automation._execute(mark_failed, {"completed_at": "2026-08-24T15:00:00+00:00", "id": original["job_id"]})
    accepted = automation.enqueue_dates(dates, scheduled_by=CONVERSATION_REPAIR_ACTOR)
    assert [job["job_id"] for job in accepted] == [original["job_id"]]
    automation._execute(mark_failed, {"completed_at": "2026-08-24T15:10:00+00:00", "id": original["job_id"]})
    assert automation.enqueue_dates(dates, scheduled_by=CONVERSATION_REPAIR_ACTOR) == []
    record = automation._fetch_one("SELECT * FROM market_session_sync_jobs WHERE job_id=:id", {"id": original["job_id"]})
    assert record["status"] == "failed"
    assert record["self_service_requeue_evidence"]["error_code"] == "provider_unavailable"
    assert automation.enqueue_dates(dates, scheduled_by="administrator")[0]["status"] == "queued"


class FakeSupplementProvider:
    def __init__(self) -> None:
        self.factor_dates: list[str] = []
        self.action_dates: list[str] = []

    def fetch_adjustment_factors(self, trade_date: str) -> AdjustmentFactorResult:
        self.factor_dates.append(trade_date)
        return AdjustmentFactorResult(
            (AdjustmentFactor("000001.SZ", trade_date, 1.25),),
            Provenance("tushare", "adj_factor", f"factor-{trade_date}",
                       "2026-08-31T00:00:00+00:00", False, 1),
        )

    def fetch_corporate_actions(self, ex_date: str) -> CorporateActionResult:
        self.action_dates.append(ex_date)
        return CorporateActionResult(
            (CorporateAction(
                "000001.SZ", "20231231", "20240101", "20240102", "20240102",
                ex_date, ex_date, None, 0, 0, 0, 0.2, 0.25,
            ),),
            Provenance("tushare", "dividend", f"action-{ex_date}",
                       "2026-08-31T00:00:00+00:00", False, 1),
        )


def test_supplement_repair_does_not_redownload_existing_daily_bars() -> None:
    readiness = MarketReadinessStore()
    provider = FakeSupplementProvider()

    result = sync_session_supplements(
        ["20240102"], provider=provider, readiness_store=readiness,
    )

    assert result == {"sessions": 1, "factors": 1, "corporate_actions": 1}
    assert provider.factor_dates == ["20240102"]
    assert provider.action_dates == ["20240102"]
    completeness = readiness._fetch_one(
        "SELECT * FROM market_session_supplement_completeness WHERE trade_date='20240102'"
    )
    assert completeness is not None
    assert completeness["adjustment_complete"] is True
    assert completeness["corporate_actions_complete"] is True
    readiness.close()


def test_full_session_repair_reuses_verified_index_daily_and_fills_missing_day() -> None:
    class FullSessionProvider(FakeAutomationProvider, FakeSupplementProvider):
        def __init__(self) -> None:
            FakeAutomationProvider.__init__(self)
            FakeSupplementProvider.__init__(self)
            self.index_dates: list[str] = []

        def fetch_trading_calendar(self, request):
            calendar = super().fetch_trading_calendar(request)
            return replace(calendar, provenance=replace(calendar.provenance, request_fingerprint="c" * 64))

        def fetch_price_limits(self, trade_date, *, symbols):
            return PriceLimitResult((), Provenance("tushare", "stk_limit", "limits", timestamp, False, 0))

        def fetch_suspensions(self, trade_date):
            return SuspensionResult((), Provenance("tushare", "suspend_d", "suspensions", timestamp, False, 0))

        def fetch_daily_basic(self, trade_date):
            return DailyBasicResult((), Provenance("tushare", "daily_basic", "basics", timestamp, False, 0))

        def fetch_index_weights(self, symbol, start_date, end_date):
            return IndexWeightResult((), Provenance("tushare", "index_weight", "weights", timestamp, False, 0))

        def fetch_index_daily(self, symbol, start_date, end_date):
            assert start_date == end_date
            self.index_dates.append(start_date)
            return IndexDailyResult(
                (IndexDailyBar(symbol, start_date, 100.0, 102.0, 99.0, 101.0, 100.0, 1.0, 1.0, 1000.0, 100000.0),),
                Provenance("tushare", "index_daily", "b" * 64, timestamp, False, 1),
            )

    timestamp = "2026-08-25T10:32:00+00:00"
    cached_date, missing_date = "20260824", "20260825"
    symbol = "000300.SH"
    automation, readiness, market = MarketAutomationStore(), MarketReadinessStore(), MarketDataStore()
    provider = FullSessionProvider()
    try:
        automation.refresh_calendar(provider, start_date=cached_date, end_date=missing_date)
        readiness.import_index_daily(
            symbol, [IndexDailyBar(symbol, cached_date, 100.0, 102.0, 99.0, 101.0, 100.0, 1.0, 1.0, 1000.0, 100000.0)],
            Provenance("tushare", "index_daily", "a" * 64, timestamp, False, 1).as_dict(),
        )
        query = "SELECT * FROM market_index_daily WHERE index_symbol=:symbol AND trade_date=:date"
        cached_key = {"symbol": symbol, "date": cached_date}
        before = readiness._fetch_one(query, cached_key)
        assert before is not None
        assert readiness.index_daily_missing_ranges(symbol, cached_date, missing_date) == [
            {"start_date": missing_date, "end_date": missing_date},
        ]
        automation.enqueue_dates([cached_date, missing_date], scheduled_by="backtest-repair", force_completed=True)
        now = datetime(2026, 8, 26, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        for trade_date in (cached_date, missing_date):
            job = automation.claim_next_job(worker_id="test-worker", now=now)
            assert job is not None and job["trade_date"] == trade_date
            result = automation.execute_job(job, provider=provider, market_store=market, readiness_store=readiness)
            assert result["status"] == "completed", result.get("error_message")
        assert provider.index_dates == [missing_date]
        assert readiness._fetch_one(query, cached_key) == before
        assert readiness.index_daily_missing_ranges(symbol, cached_date, missing_date) == []
        assert all(market.get_bar("000001.SZ", trade_date) for trade_date in (cached_date, missing_date))
    finally:
        automation.close()
        readiness.close()
        market.close()


def test_repair_waits_for_session_jobs_and_reports_terminal_failure() -> None:
    automation = MarketAutomationStore()
    provider = FakeAutomationProvider()
    automation.refresh_calendar(provider, start_date="20260823", end_date="20260825")
    requirement = {
        "requirement_sha256": "f" * 64,
        "start_date": "20260824", "end_date": "20260824",
    }
    repair = automation.request_data_repair(requirement=requirement, requested_by="ml:test")
    claimed = automation.claim_data_repair()
    assert claimed is not None and claimed["request_id"] == repair["request_id"]
    jobs = automation.enqueue_dates(["20260824"], scheduled_by="ml:test")
    automation.defer_data_repair(repair["request_id"], expected_generation=claimed["repair_generation"])

    class MissingReadiness:
        def assess(self, _requirement):
            return {
                "state": "partial", "missing_trade_dates": ["20260824"],
                "missing_count": 1,
            }

    assert automation.reconcile_data_repairs(MissingReadiness()) == {"completed": 0, "failed": 0}
    assert automation.get_data_repairs([repair["request_id"]])[0]["status"] == "waiting_for_sessions"
    automation._execute(
        "UPDATE market_session_sync_jobs SET status='failed' WHERE job_id=:id",
        {"id": jobs[0]["job_id"]},
    )
    assert automation.reconcile_data_repairs(MissingReadiness()) == {"completed": 0, "failed": 1}
    failed = automation.get_data_repairs([repair["request_id"]])[0]
    assert failed["status"] == "failed"
    assert failed["error_message"] == "session_repair_failed"

    retried = automation.retry_data_repair(repair["request_id"])
    assert retried["status"] == "queued"
    assert retried["error_message"] is None
    automation.close()


def test_concurrent_repair_requests_share_identity_and_do_not_restart_terminal_work() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    stores = [MarketAutomationStore(), MarketAutomationStore()]
    barrier = Barrier(2)
    requirement = {"requirement_sha256": "e" * 64, "start_date": "20260824", "end_date": "20260824"}
    try:
        def submit(store):
            barrier.wait(timeout=5)
            return store.request_data_repair(requirement=requirement, requested_by="ml:synthetic", retry_terminal=False)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(submit, stores))
        identity = results[0]["request_id"]
        assert results[1]["request_id"] == identity
        for status in ("failed", "completed"):
            stores[0]._execute("UPDATE market_data_repair_requests SET status=:status WHERE request_id=:id",
                               {"status": status, "id": identity})
            observed = stores[1].request_data_repair(requirement=requirement, requested_by="ml:synthetic", retry_terminal=False)
            assert observed["request_id"] == identity and observed["status"] == status
    finally:
        for store in stores:
            store.close()


def test_research_preparation_terminal_retry_is_single_use() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.market_automation import MarketAutomationConflict, data_repair_terminal_revision

    store = MarketAutomationStore()
    try:
        requirement = {"requirement_sha256": "c" * 64, "start_date": "20260824", "end_date": "20260824"}
        repair = store.request_data_repair(requirement=requirement, requested_by="research-preparation:test")
        request_id = repair["request_id"]
        claimed = store.claim_data_repair()
        store.complete_data_repair(request_id, error="session_repair_failed", expected_generation=claimed["repair_generation"])
        first = data_repair_terminal_revision(store.get_data_repair(request_id))
        barrier = Barrier(2)

        def retry():
            barrier.wait(timeout=5)
            try:
                return store.retry_data_repair_if_terminal(request_id, terminal_revision=first)["status"]
            except MarketAutomationConflict:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(retry) for _ in range(2)]
            assert sorted(f.result(timeout=10) for f in futures) == ["queued", "stale"]
        claimed = store.claim_data_repair()
        store.complete_data_repair(request_id, error="session_repair_failed", expected_generation=claimed["repair_generation"])
        assert data_repair_terminal_revision(store.get_data_repair(request_id)) != first
        with pytest.raises(MarketAutomationConflict):
            store.retry_data_repair_if_terminal(request_id, terminal_revision=first)
    finally:
        store.close()


def test_bad_waiting_repair_does_not_block_following_reconciliation() -> None:
    automation = MarketAutomationStore()
    repairs = []
    for marker in ("a", "b"):
        repair = automation.request_data_repair(
            requirement={
                "requirement_sha256": marker * 64,
                "start_date": "20260824", "end_date": "20260824",
                "marker": marker,
            },
            requested_by="ml:test",
        )
        claimed = automation.claim_data_repair()
        assert claimed is not None and claimed["request_id"] == repair["request_id"]
        automation.defer_data_repair(repair["request_id"], expected_generation=claimed["repair_generation"])
        repairs.append(repair)

    class IsolatedReadiness:
        def assess(self, requirement):
            if requirement["marker"] == "a":
                raise ValueError("bad fixture requirement")
            return {"state": "ready", "missing_trade_dates": [], "missing_count": 0}

    assert automation.reconcile_data_repairs(IsolatedReadiness()) == {
        "completed": 1, "failed": 1,
    }
    states = {
        item["request_id"]: item for item in automation.get_data_repairs(
            [item["request_id"] for item in repairs]
        )
    }
    assert states[repairs[0]["request_id"]]["error_message"] == "readiness_assessment_failed"
    assert states[repairs[1]["request_id"]]["status"] == "completed"
    automation.close()


def test_market_session_context_reports_unknown_without_inventing_calendar_or_cutoff() -> None:
    automation = MarketAutomationStore()

    context = automation.market_session_context(
        now=datetime(2026, 8, 29, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    assert context["current_session"] == {
        "state": "unknown",
        "pre_open": None,
        "calendar_verified": False,
        "previous_open_date": None,
        "calendar_retrieved_at": None,
    }
    assert context["calendar_through_date"] is None
    assert context["latest_complete_session"] is None
    assert context["live_provider_called"] is False
    automation.close()


def test_daily_worker_defers_current_session_until_configured_close_time() -> None:
    automation = MarketAutomationStore()
    provider = FakeAutomationProvider()
    config = automation.get_config()
    automation.update_config({
        "enabled": True,
        "schedule_time": "18:30",
        "catchup_days": 1,
        "security_master_enabled": True,
        "expected_version": config["version"],
        "idempotency_key": "automation-current-session-cutoff",
    }, actor="admin")
    noon = datetime(2026, 8, 25, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    created = run_scheduler_cycle(
        automation, provider_factory=lambda: provider, worker_id="test-worker",
        now=noon, force=True,
    )

    assert [item["trade_date"] for item in created] == ["20260825"]
    assert automation.claim_next_job(worker_id="test-worker", now=noon) is None
    claimed = automation.claim_next_job(
        worker_id="test-worker",
        now=datetime(2026, 8, 25, 18, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    assert claimed is not None
    assert claimed["trade_date"] == "20260825"
    assert claimed["attempts"] == 1
    automation.close()


def test_automation_config_is_versioned_and_idempotent() -> None:
    automation = MarketAutomationStore()
    payload = {
        "enabled": True, "schedule_time": "18:30", "catchup_days": 7,
        "security_master_enabled": True, "expected_version": 1,
        "idempotency_key": "automation-config-replay",
    }
    first = automation.update_config(payload, actor="admin")
    assert automation.update_config(payload, actor="admin") == first
    with pytest.raises(MarketAutomationConflict, match="version conflict"):
        automation.update_config({**payload, "idempotency_key": "automation-config-stale"}, actor="admin")
    automation.close()
