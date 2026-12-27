"""Trusted Data Plane worker for daily calendar and full-market snapshots."""

from __future__ import annotations

import os
import signal
import time
from threading import Event, Thread
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.credentials import CredentialStore
from app.research_progress import track_repair
from app.data_provider import ProviderUnavailable, ProviderRateLimited
from app.data_demand import DataDemandStore
from app.data_sync import DataSyncLeaseLost, DataSyncStore
from app.industry_market_data import IndustryMarketDataStore
from app.market_series import MarketSeriesStore, SERIES_KIND
from app.macro_releases import MACRO_KIND, MacroReleaseStore
from app.fund_catalog import FundCatalogStore
from app.fund_event_research import FUND_EVENT_KINDS, FundEventResearchStore
from app.fund_research import FUND_NAV_KIND, FUND_RESEARCH_KINDS, FundResearchStore
from app.industry_preparation import INDUSTRY_REPAIR_KINDS, prepare_industry_comparison
from app.market_automation import (
    CONVERSATION_REPAIR_ACTOR,
    CONVERSATION_REPAIR_MAX_BULK_DATES,
    MarketAutomationStore,
    RepairLeaseLost,
    REPAIR_LEASE_SECONDS,
    conversation_repair_bulk_dates,
    run_scheduler_cycle,
    sync_declared_inputs,
    sync_session_supplements,
)
from app.market_data import MarketDataStore
from app.market_readiness import MarketReadinessStore
from app.provider_runtime import resolved_tushare_provider
from app.research import ResearchStore
from app.security_master import SecurityMasterStore
from app.stock_pool_producer import StockPoolProducerStore


def process_one_data_import_job(data_demands, research, readiness, automation):
    """Run one persisted workspace DataImportJob cycle from the trusted Worker."""
    pending = data_demands.list_pending_task_bound(limit=1)
    if not pending:
        return None
    return data_demands.process_task_bound(
        pending[0], readiness_store=readiness,
        automation_store=automation, research_store=research,
    )


def _renew_repair(automation, repair, done):
    # Provider I/O may outlive a lease. Never hold a DB transaction over it.
    while not done.wait(REPAIR_LEASE_SECONDS / 4):
        try:
            if not automation.renew_repair_lease(repair):
                return
        except Exception:
            # Expiry remains authoritative. Checkpoints fail closed on loss.
            return


def main() -> int:
    worker_id = os.environ.get("BYQ_DATA_WORKER_ID", "data-worker-1").strip() or "data-worker-1"
    poll_seconds = max(1.0, float(os.environ.get("BYQ_DATA_POLL_SECONDS", "10")))
    credentials = CredentialStore.from_env()
    data_sync = DataSyncStore.from_env()
    data_demands = DataDemandStore.from_env()
    research = ResearchStore.from_env()
    automation = MarketAutomationStore.from_env()
    market = MarketDataStore.from_env()
    industry = IndustryMarketDataStore.from_env()
    funds = FundResearchStore.from_env()
    fund_catalog = FundCatalogStore.from_env()
    fund_events = FundEventResearchStore.from_env()
    series = MarketSeriesStore.from_env()
    macro = MacroReleaseStore.from_env()
    readiness = MarketReadinessStore(
        series_assessor=series.assess,
        macro_release_assessor=macro.assess,
        fund_research_assessor=lambda requirement: funds.assess_conversation(requirement, calendar=industry),
        industry_research_assessor=industry.assess_conversation,
        fund_event_assessor=lambda requirement, scope: fund_events.assess_conversation(requirement, scope, calendar=industry),
    )
    securities = SecurityMasterStore.from_env()
    pool_producers = StockPoolProducerStore.from_env()
    running = True

    def provider_factory():
        return resolved_tushare_provider(credentials)[0]

    def stop(_number: int, _frame: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    automation.recover_stale_jobs()
    pool_producers.recover_stale_runs()
    automation.heartbeat(worker_id)
    next_scheduler_at = 0.0
    next_pool_scheduler_at = 0.0
    next_repair_reconcile_at = 0.0
    next_calendar_check_at = 0.0

    try:
        while running:
            if time.monotonic() >= next_calendar_check_at:
                try:
                    if automation.refresh_current_calendar_if_missing(provider_factory):
                        automation.heartbeat(worker_id, calendar_refreshed=True)
                    next_calendar_check_at = time.monotonic() + 60
                except Exception as error:
                    automation.heartbeat(worker_id, last_error=type(error).__name__)
                    next_calendar_check_at = time.monotonic() + 300
            if time.monotonic() >= next_repair_reconcile_at:
                try:
                    automation.recover_expired_repairs()
                    automation.reconcile_data_repairs(readiness)
                    data_demands.settle_conversation_preparations(
                        readiness_store=readiness, automation_store=automation,
                    )
                except Exception as error:
                    automation.heartbeat(worker_id, last_error=type(error).__name__)
                finally:
                    next_repair_reconcile_at = time.monotonic() + poll_seconds
            try:
                process_one_data_import_job(data_demands, research, readiness, automation)
            except Exception as error:
                # A failed terminal write rolls back both Job and Artifact; the
                # next bounded Worker pass can safely retry the same demand ID.
                automation.heartbeat(worker_id, last_error=type(error).__name__)
            if time.monotonic() >= next_pool_scheduler_at:
                try:
                    pool_producers.enqueue_validated_index_refreshes()
                    pool_producers.enqueue_due_dynamic_runs()
                    next_pool_scheduler_at = time.monotonic() + 60
                except Exception as error:
                    next_pool_scheduler_at = time.monotonic() + 300
                    automation.heartbeat(worker_id, last_error=type(error).__name__)
            try:
                catalog_run = fund_catalog.run_next(provider_factory, stopping=lambda: not running)
            except Exception as error:
                automation.heartbeat(worker_id, last_error=type(error).__name__)
            else:
                if catalog_run is not None:
                    continue
            pool_run = pool_producers.claim_next_run(worker_id=worker_id)
            if pool_run is not None:
                pool_producers.materialize_claimed(pool_run, worker_id=worker_id)
                continue
            repair = automation.claim_data_repair()
            if repair is not None:
                generation = repair["repair_generation"]
                done = Event()
                renewer = Thread(target=_renew_repair, args=(automation, repair, done), daemon=True)
                renewer.start()
                try:
                    def complete(error=None):
                        automation.complete_data_repair(repair["request_id"], error=error,
                                                        expected_generation=generation)

                    def stop_requested():
                        return automation.stop_at_checkpoint(repair["request_id"], repair["attempt"], generation)

                    if stop_requested():
                        continue
                    requirement = dict(repair["requirement_json"])
                    kind = requirement.get("kind")
                    if kind == SERIES_KIND:
                        if repair["requested_by"] != CONVERSATION_REPAIR_ACTOR:
                            raise ValueError("series preparation requires a verified research request")
                        with track_repair(automation, repair):
                            error = series.prepare(requirement, provider_factory, calendar=industry,
                                                   automation=automation, stop=lambda: not running or stop_requested(),
                                                   guard=lambda conn: automation.guard_repair(conn, repair))
                        if error != "series_stopped":
                            complete(error)
                        continue
                    if kind == MACRO_KIND:
                        if repair["requested_by"] != CONVERSATION_REPAIR_ACTOR:
                            raise ValueError("macro preparation requires a verified research request")
                        macro.prepare(requirement)
                        complete(None)
                        continue
                    if kind in (*FUND_RESEARCH_KINDS, *FUND_EVENT_KINDS):
                        requested_by = str(repair["requested_by"])
                        conversation_fund = requested_by == CONVERSATION_REPAIR_ACTOR
                        if not conversation_fund and not requested_by.startswith("research-preparation:"):
                            raise ValueError("fund research preparation requires a verified research request")
                        if conversation_fund and kind in FUND_RESEARCH_KINDS:
                            state = readiness.assess(requirement)["state"]
                            if state in {"ready", "not_published"}:
                                error = None
                                if state == "not_published":
                                    error = "fund_nav_not_published" if kind == FUND_NAV_KIND else "fund_not_historical"
                                complete(error)
                                continue
                        store = fund_events if kind in FUND_EVENT_KINDS else funds
                        error = store.prepare(requirement, automation=automation, calendar=industry,
                                              provider_factory=provider_factory)
                        if (conversation_fund and kind == FUND_NAV_KIND and error in {None, "fund_coverage_incomplete"}
                                and readiness.assess(requirement)["state"] == "not_published"):
                            error = "fund_nav_not_published"
                        complete(error)
                        continue
                    if kind in INDUSTRY_REPAIR_KINDS:
                        requested_by = str(repair["requested_by"])
                        if requested_by != CONVERSATION_REPAIR_ACTOR and not requested_by.startswith("research-preparation:"):
                            raise ValueError("SW2021 preparation requires a verified research request")
                        with track_repair(automation, repair):
                            error = prepare_industry_comparison(
                                requirement, automation=automation, readiness=readiness,
                                industry=industry, provider_factory=provider_factory,
                            )
                        complete(error)
                        continue
                    scoped = repair["requested_by"] == CONVERSATION_REPAIR_ACTOR
                    before = readiness.assess(requirement)
                    # A verified frozen demand needs neither credentials nor another fetch.
                    if before.get("state") == "ready":
                        complete()
                        continue
                    is_index_history = requirement.get("kind") == "index_history"
                    is_index_valuation = requirement.get("kind") == "index_valuation"
                    if is_index_valuation and before.get("state") == "not_published":
                        complete("index_valuation_not_published")
                        continue
                    if before.get("state") == "no_sessions":
                        error = "index_valuation_no_sessions" if is_index_valuation else "index_history_no_sessions"
                        complete(error)
                        continue
                    provider = provider_factory()
                    cursor = datetime.strptime(str(repair["start_date"]), "%Y%m%d")
                    end = datetime.strptime(str(repair["end_date"]), "%Y%m%d")
                    declared_index_valuation = isinstance(requirement.get("declared"), dict) and (
                        requirement["declared"].get("index_valuation") is not None
                    )
                    refresh_calendar = requirement.get("kind") != "index_snapshot" and (
                        not scoped or not before.get("calendar_complete")
                    )
                    if refresh_calendar and (is_index_history or is_index_valuation or declared_index_valuation):
                        for gap in readiness.calendar_missing_ranges(
                            str(repair["start_date"]), str(repair["end_date"]), max_days=401,
                        ):
                            automation.refresh_calendar(
                                provider, start_date=gap["start_date"], end_date=gap["end_date"],
                                only_missing=True,
                            )
                        before = readiness.assess(requirement)
                        if not before.get("calendar_complete"):
                            error = (
                                "index_valuation_calendar_incomplete"
                                if is_index_valuation else "index_history_calendar_incomplete"
                            )
                            complete(error)
                            continue
                        if before.get("state") == "no_sessions":
                            error = "index_valuation_no_sessions" if is_index_valuation else "index_history_no_sessions"
                            complete(error)
                            continue
                    else:
                        while refresh_calendar and cursor <= end:
                            chunk_end = min(end, cursor + timedelta(days=400))
                            automation.refresh_calendar(
                                provider, start_date=cursor.strftime("%Y%m%d"),
                                end_date=chunk_end.strftime("%Y%m%d"),
                            )
                            cursor = chunk_end + timedelta(days=1)
                    bulk_dates = set()
                    if scoped and not (is_index_history or is_index_valuation):
                        bulk_dates = conversation_repair_bulk_dates(requirement, readiness.assess(requirement), readiness)
                        if len(bulk_dates) > CONVERSATION_REPAIR_MAX_BULK_DATES:
                            complete("self_service_scope_exceeds_bulk_dates")
                            continue
                    if stop_requested():
                        continue
                    sync_declared_inputs(requirement, provider=provider, readiness_store=readiness)
                    assessment = readiness.assess(requirement)
                    if is_index_history:
                        if assessment.get("state") == "ready":
                            complete()
                        else:
                            error = (
                                "index_history_not_published"
                                if assessment.get("state") == "not_published"
                                else "index_history_not_ready"
                            )
                            complete(error)
                        continue
                    if is_index_valuation:
                        if assessment.get("state") == "ready" and assessment.get("required_session_count", 0) > 0:
                            complete()
                        elif not assessment.get("calendar_complete"):
                            error = "index_valuation_calendar_incomplete"
                            complete(error)
                        elif assessment.get("state") == "no_sessions":
                            complete("index_valuation_no_sessions")
                        elif assessment.get("state") == "not_published":
                            complete("index_valuation_not_published")
                        elif any(
                            item.get("reason") == "index_daily_basic_fields_missing"
                            for item in assessment.get("missing", []) if isinstance(item, dict)
                        ):
                            complete("index_valuation_missing_fields")
                        else:
                            complete("index_valuation_not_ready")
                        continue
                    plan = dict(assessment.get("repair_plan") or {})
                    supplement_dates = list(plan.get("session_supplements") or [])
                    if scoped:
                        bulk_dates.update(supplement_dates)
                        if len(bulk_dates.union(plan.get("full_sessions") or ())) > CONVERSATION_REPAIR_MAX_BULK_DATES:
                            complete("self_service_scope_exceeds_bulk_dates")
                            continue
                    if stop_requested():
                        continue
                    if supplement_dates:
                        sync_session_supplements(
                            supplement_dates, provider=provider, readiness_store=readiness,
                        )
                        assessment = readiness.assess(dict(repair["requirement_json"]))
                        plan = dict(assessment.get("repair_plan") or {})
                    full_session_dates = list(plan.get("full_sessions") or [])
                    if scoped and len(bulk_dates.union(full_session_dates)) > CONVERSATION_REPAIR_MAX_BULK_DATES:
                        complete("self_service_scope_exceeds_bulk_dates")
                        continue
                    if stop_requested():
                        continue
                    if full_session_dates:
                        automation.enqueue_dates(
                            full_session_dates,
                            scheduled_by=str(repair["requested_by"]),
                            force_completed=True,
                        )
                    if assessment.get("state") == "ready":
                        complete()
                    else:
                        counts = automation.session_job_counts(
                            list(assessment.get("missing_trade_dates", [])),
                        )
                        if counts["queued"] + counts["running"]:
                            automation.defer_data_repair(repair["request_id"], expected_generation=generation)
                        else:
                            error = "session_repair_failed" if counts["failed"] else "readiness_not_satisfied"
                            complete(error)
                except (ProviderRateLimited, ProviderUnavailable) as error:
                    if (repair["requested_by"] != CONVERSATION_REPAIR_ACTOR
                            or repair["research_capability"] not in {"market_series", *INDUSTRY_REPAIR_KINDS}
                            or not automation.retry_transient_research(repair)):
                        complete(type(error).__name__)
                except RepairLeaseLost:
                    stop_requested()
                except Exception as error:
                    complete(type(error).__name__)
                finally:
                    done.set()
                    renewer.join(timeout=1)
                continue
            command = automation.claim_run_request()
            force = command is not None
            if force or time.monotonic() >= next_scheduler_at:
                try:
                    created = run_scheduler_cycle(
                        automation,
                        provider_factory=provider_factory,
                        worker_id=worker_id,
                        force=force,
                        readiness_store=readiness,
                    )
                    next_scheduler_at = time.monotonic() + 60
                    if command is not None:
                        automation.complete_run_request(command["request_id"], result=created)
                    local_date = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
                    config = automation.get_config()
                    if created and config["security_master_enabled"]:
                        security_job, _ = securities.create_sync_job(
                            {"idempotency_key": f"auto-security-master-{local_date}"},
                            actor="data-worker",
                        )
                        if security_job["status"] == "queued":
                            securities.run_sync_job(security_job["job_id"], provider_factory=provider_factory)
                except Exception as error:  # worker boundary records safe class-only diagnostics
                    message = type(error).__name__
                    next_scheduler_at = time.monotonic() + 300
                    automation.heartbeat(worker_id, last_error=message)
                    if command is not None:
                        automation.complete_run_request(command["request_id"], error=message)

            job = automation.claim_next_job(worker_id=worker_id)
            if job is not None:
                try:
                    provider = provider_factory()
                except Exception as error:
                    result = automation.fail_job(job["job_id"], error)
                else:
                    result = automation.execute_job(
                        job, provider=provider, market_store=market, readiness_store=readiness,
                    )
                automation.heartbeat(
                    worker_id,
                    last_job_id=str(result["job_id"]),
                    last_error=None if result["status"] == "completed" else str(result.get("error_code")),
                )
                continue
            try:
                sync_job = data_sync.run_next_job(
                    worker_id=worker_id,
                    provider_factory=provider_factory,
                    market_store=market,
                )
            except DataSyncLeaseLost:
                # A slow provider call may finish after its lease expired;
                # its market import and progress checkpoint are both rejected.
                automation.heartbeat(worker_id, last_error="sync_claim_expired")
                time.sleep(poll_seconds)
                continue
            except Exception as error:
                automation.heartbeat(worker_id, last_error=type(error).__name__)
                time.sleep(poll_seconds)
                continue
            if sync_job is not None:
                automation.heartbeat(
                    worker_id,
                    last_job_id=str(sync_job["job_id"]),
                    last_error=None if sync_job["status"] == "completed"
                    else str(sync_job.get("error_code")),
                )
                continue
            automation.heartbeat(worker_id)
            time.sleep(poll_seconds)
    finally:
        pool_producers.close()
        data_sync.close()
        data_demands.close()
        research.close()
        readiness.close()
        funds.close()
        fund_catalog.close()
        fund_events.close()
        series.close()
        macro.close()
        securities.close()
        market.close()
        automation.close()
        credentials.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
