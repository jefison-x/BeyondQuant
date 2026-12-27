import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import anyio
from fastapi import BackgroundTasks, FastAPI, Query
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from collections.abc import Callable
from typing import Any, Literal
from zoneinfo import ZoneInfo
from .domain_call_admission import DomainValidationRejected, _canonical_acp_arguments
from .research_data_continuation import ResearchDataContinuationStore
from .index_history import INDEX_PAGE_DEFAULT, INDEX_PUBLICATION_EARLIEST_TIME, build_index_history_requirement
from .index_indicators import IndexIndicatorPersistenceError
from .index_valuation import build_index_valuation_requirement
from .industry_market_data import IndustryMarketDataStore
from .market_series import MarketSeriesStore, series_scope, SERIES_TOOL, SERIES_KIND
from .macro_database import MacroDatabaseStore
from .research_calculations import CalculationStore, local_series, attach_calculations
from .macro_releases import MACRO_KIND, MACRO_TOOL, MacroReleaseStore, macro_scope
from .fund_catalog import (
    FundCatalogConflict, FundCatalogNotFound, FundCatalogStore, catalog_error,
)
from .fund_event_research import (
    FUND_EVENT_DISCLOSURES, FUND_EVENT_KINDS, FundEventResearchStore,
    fund_event_conversation_scope, fund_event_preparation_requirement,
)
from .fund_research import (
    FUND_NAV_KIND, FUND_RESEARCH_KINDS, FUND_RESEARCH_SYMBOLS,
    FundResearchStore, fund_preparation_requirement,
)
from .industry_preparation import (
    BREADTH_REPAIR_KIND, INDUSTRY_REPAIR_KIND, INDUSTRY_REPAIR_KINDS,
    industry_conversation_scope, industry_preparation_requirement,
)
from .business_job import project_business_job
from .artifact_contract import project_artifact

from .tushare_budget import provider_budget
from .data_provider import (
    DAILY_BASIC_FIELDS,
    FINANCIAL_INDICATOR_FIELDS,
    DailyRequest,
    ProviderAuthorizationError,
    ProviderCredentialsMissing,
    ProviderError,
    ProviderRateLimited,
    TushareProvider,
)
from .data_sync import (
    DataSyncConflict,
    DataSyncNotFound,
    DataSyncPersistenceError,
    DataSyncStore,
)
from .data_capabilities import capability_preparation_scope, market_data_capabilities
from .data_demand import (
    DataDemandConflict,
    DataDemandForbidden,
    DataDemandNotFound,
    DataDemandPersistenceError,
    DataDemandStore,
)
from .market_automation import (
    CONVERSATION_REPAIR_MAX_BULK_DATES,
    conversation_repair_bulk_dates,
    conversation_repair_retry_revision,
    MarketAutomationConflict,
    ResearchSyncAdmissionBlocked,
    MarketAutomationNotFound,
    MarketAutomationPersistenceError,
    MarketAutomationStore,
    data_repair_terminal_revision,
)
from .provider_runtime import resolved_tushare_provider
from .security_master import (
    SecurityMasterConflict,
    SecurityMasterNotFound,
    SecurityMasterPersistenceError,
    SecurityMasterStore,
)
from .conversation_catalog import (
    ConversationCatalogStore,
    ConversationConflict,
    ConversationNotFound,
    ConversationPersistenceError,
)
from .workspace_runtime_reset import (
    WorkspaceRuntimeResetConflict,
    WorkspaceRuntimeResetNotFound,
    WorkspaceRuntimeResetPersistenceError,
    WorkspaceRuntimeResetStore,
)
from .market_data import MarketDataPersistenceError, MarketDataStore
from .market_readiness import MAX_REQUIRED_CELLS, MarketReadinessPersistenceError, MarketReadinessStore
from .market_plan import (
    MAX_PARTITION_CHUNK_DAYS,
    aggregate_market_readiness,
    build_requirement_plan,
    partition_market_requirements,
)
from .signal_producer import (
    SignalJobStore,
    SignalProducerConflict,
    SignalProducerNotFound,
    SignalProducerPersistenceError,
    prepare_signal_job_input,
)
from .credentials import (
    MODEL_CATALOG,
    MODEL_PROVIDERS,
    CredentialConflict,
    CredentialForbidden,
    CredentialNotFound,
    CredentialPersistenceError,
    CredentialStore,
    CredentialUnavailable,
    authorize_resolver,
)
from .factor_research import FactorValidationError, compute_factor
from .factor_submission import submit_factor
from .factor_job import FactorJobStore
from .optimization_job import (
    OptimizationConflict,
    OptimizationJobStore,
    OptimizationValidationError,
)
from .backtest_request import strategy_payload as _strategy_payload, validated_backtest_request
from .backtest import (
    BacktestConflict,
    BacktestError,
    BacktestJobStore,
    BacktestNotFound,
    ObjectIntegrityError,
    BacktestStorageError,
    LocalObjectStore,
    build_backtest_analysis,
    load_result,
    build_manifest,
    normalize_signal_snapshot,
    normalize_execution_profile,
    project_backtest_summary,
    signal_snapshot_content_sha256,
    membership_fingerprint,
)
from packages.contracts.signal_snapshot_summary import summarize_signal_snapshot
from .backtest_task import (
    task_id_from_signal_job,
    is_ml_backtest_task,
    ml_prediction_id_from_task,
    project_backtest_task,
    signal_job_id_from_task,
    task_id_from_ml_prediction,
)
from .agent_research import (
    AgentConflict,
    AgentForbidden,
    AgentNotFound,
    AgentPersistenceError,
    AgentResearchStore,
    AgentUnauthorized,
    role_catalog,
)
from .learning_loop import (
    LearningConflict,
    LearningForbidden,
    LearningNotFound,
    LearningPersistenceError,
    LearningUnauthorized,
    LearningLoopStore,
)
from .engineering import (
    EngineeringConflict,
    EngineeringForbidden,
    EngineeringNotFound,
    EngineeringPersistenceError,
    EngineeringUnauthorized,
    EngineeringTaskStore,
)
from .product_feedback import (
    FeedbackConflict,
    FeedbackForbidden,
    FeedbackNotFound,
    FeedbackPersistenceError,
    FeedbackRateLimited,
    FeedbackUnsafe,
    ProductFeedbackStore,
)
from .paper_trading import (
    PaperTradingConflict,
    PaperTradingForbidden,
    PaperTradingNotFound,
    PaperTradingPersistenceError,
    PaperTradingStore,
)
from .stock_pool_producer import (
    StockPoolProducerConflict,
    StockPoolProducerForbidden,
    StockPoolProducerNotFound,
    StockPoolProducerPersistenceError,
    StockPoolProducerStore,
)
from .user_auth import (
    UserAuthError,
    UserAuthPersistenceError,
    UserAuthStore,
    UserConflict,
    UserForbidden,
    research_sync_groups,
    UserNotFound,
    UserRateLimited,
)
from .workspace_tenancy import WorkspaceTenancyStore
from .user_policy import (
    UserPolicyConflict,
    UserPolicyNotFound,
    UserPolicyStore,
    UserPolicyError,
    UserPolicyPersistenceError,
    public_policy,
)
from .research import (
    PRODUCER_OWNED_ARTIFACT_KINDS,
    IdempotencyConflict,
    InvalidTransition,
    ResearchNotFound,
    ResearchPersistenceError,
    ResearchStore,
)
from .product_approval_requests import ProductApprovalConflict, ProductApprovalNotFound
from packages.contracts.product_approval_requests import (
    validate_decision_shape as validate_product_approval_decision,
    validate_request_shape as validate_product_approval_request,
)
from .research_judgment import StageModelCallLimitExceeded
from .strategy_artifact import (
    content_sha256,
    export_strategy_version,
    prepare_strategy,
    prepare_strategy_draft,
    strategy_draft_content,
    strategy_version_content,
    strategy_output_method,
    validate_version_content,
)
from .ml_strategy import ml_capability_catalog, normalize_ml_strategy, validate_ml_strategy_version
from .ml_capabilities import STRATEGY_SCHEMA as ML_V2_SCHEMA, strategy_data_window
from .ml_regime import BENCHMARK_SYMBOL, validate_model_bundle
from .ml_training import (
    MLTrainingConflict,
    MLTrainingNotFound,
    MLTrainingPersistenceError,
    MLTrainingRunStore,
    aggregate_ml_readiness,
    recommend_compatible_training_dates,
    recommend_walk_forward_training_dates,
)
from .task_progress import task_progress
from .ml_prediction import (
    MLPredictionConflict,
    MLPredictionNotFound,
    MLPredictionPersistenceError,
    MLPredictionRunStore,
)
from .operations import (
    OperationsConflict,
    OperationsForbidden,
    OperationsPersistenceError,
    OperationsStore,
)
from .plugin_center import (
    PluginCenterConflict,
    PluginCenterForbidden,
    PluginCenterNotFound,
    PluginCenterPersistenceError,
    PluginCenterStore,
)


from .ml_validation import MLValidationError


SERVICE = "byq-backend"
VERSION = "0.1.0"

logger = logging.getLogger("byq.backend")

from .data_schedule import ScheduleStore, product_lifespan
from .data_center import DataCenterClient, LocalTransport

app = FastAPI(title="BeyondQuant Backend", version=VERSION, lifespan=product_lifespan)


class _RuntimeAuthorityRejected(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class ProductAgentAuthorityGuard:
    """Serialize Product Agent requests with runtime boot rotation.

    A dedicated, small pool keeps these long-lived session locks away from the
    domain stores' pools. The session lock remains held through the complete
    ASGI response, so rotation cannot revoke a boot while its business request
    is still in flight.
    """

    _LOCK_KEY = "runtime-authority:agent-writers"
    _LOCK_TIMEOUT = "500ms"

    def __init__(self, app, *, engine) -> None:
        self.app = app
        self.engine = engine

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers: dict[str, str] = {}
        protected = {
            "x-byq-owner-principal", "x-byq-workspace-id", "x-byq-actor-principal",
            "x-byq-trace-id", "x-byq-session-id", "x-byq-dsh-run-id",
            "x-byq-runtime-boot-id", "x-byq-root-run-id", "x-byq-acp-observation-id",
            "x-byq-acp-native-agent-session-id", "x-byq-acp-native-root-session-id",
            "x-byq-acp-native-parent-session-id", "x-byq-acp-origin", "x-byq-acp-depth",
            "x-byq-judgment-task-id", "x-byq-judgment-call-identity",
        }
        duplicate_protected_header = False
        for raw_key, raw_value in scope.get("headers", ()):
            key = raw_key.decode("latin1").lower()
            if key in protected and key in headers:
                duplicate_protected_header = True
            headers.setdefault(key, raw_value.decode("latin1"))
        if duplicate_protected_header:
            await self._respond(send, 401, "duplicate Product Agent authority headers are not allowed")
            return
        actor = headers.get("x-byq-actor-principal")
        if not isinstance(actor, str) or not actor.startswith("byq-product-agent-"):
            await self.app(scope, receive, send)
            return

        boot_id = headers.get("x-byq-runtime-boot-id")
        if not isinstance(boot_id, str) or re.fullmatch(r"[0-9a-f]{32}", boot_id) is None:
            await self._respond(send, 401, "current Product Agent runtime boot is required")
            return

        try:
            connection = await anyio.to_thread.run_sync(self._acquire_current_boot, self.engine, boot_id)
        except _RuntimeAuthorityRejected as error:
            await self._respond(send, error.status_code, error.detail)
            return
        except (SQLAlchemyError, TimeoutError) as error:
            logger.warning("Product Agent runtime authority guard unavailable: %s", error)
            await self._respond(send, 503, "runtime authority is unavailable")
            return

        try:
            await self.app(scope, receive, send)
        finally:
            # Cancellation must not strand a session lock or return its
            # physical PostgreSQL session to the pool while still locked.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self._release_connection, connection)

    @classmethod
    def _acquire_current_boot(cls, engine, boot_id: str):
        connection = engine.connect()
        lock_held = False
        try:
            with connection.begin():
                connection.execute(text(f"SET LOCAL lock_timeout = '{cls._LOCK_TIMEOUT}'"))
                # Invalidate on any error from this call: the server might
                # have granted the lock before the client observed a failure.
                lock_held = True
                connection.execute(
                    text("SELECT pg_advisory_lock_shared(hashtextextended(:key, 0))"),
                    {"key": cls._LOCK_KEY},
                )
                row = connection.execute(text("""SELECT boot_id FROM agent_runtime_authority_current
                    WHERE authority_key='current'""")).mappings().first()
            if row is None:
                raise _RuntimeAuthorityRejected(503, "runtime authority is not initialized")
            if row["boot_id"] != boot_id:
                raise _RuntimeAuthorityRejected(401, "Product Agent runtime boot is no longer current")
            return connection
        except BaseException:
            cls._release_connection(connection, lock_held=lock_held)
            raise

    @classmethod
    def _release_connection(cls, connection, *, lock_held: bool = True) -> None:
        if lock_held:
            try:
                released = connection.execute(
                    text("SELECT pg_advisory_unlock_shared(hashtextextended(:key, 0))"),
                    {"key": cls._LOCK_KEY},
                ).scalar_one()
                if released is not True:
                    raise RuntimeError("runtime authority session lock was not held")
                connection.commit()
            except BaseException:
                # Closing a pooled connection with a session lock would leak
                # the lock to its next borrower. Invalidate closes that
                # physical session and PostgreSQL releases its advisory lock.
                try:
                    connection.invalidate()
                finally:
                    connection.close()
                return
        connection.close()

    @staticmethod
    async def _respond(send, status_code: int, detail: str) -> None:
        body = (f'{{"detail":"{detail}"}}').encode("utf-8")
        await send({"type": "http.response.start", "status": status_code,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode("ascii"))]})
        await send({"type": "http.response.body", "body": body})


# Tests may install an explicit provider at this seam. Production resolves the
# active database credential at call time so rotation takes effect immediately.
data_provider: TushareProvider | None = None
research_store = ResearchStore.from_env()
agent_store = AgentResearchStore.from_env()
app.state.runtime_authority_guard_engine = agent_store.runtime_authority_guard_engine
app.add_middleware(ProductAgentAuthorityGuard, engine=agent_store.runtime_authority_guard_engine)
learning_store = LearningLoopStore.from_env(research_store)
engineering_store = EngineeringTaskStore.from_env()
paper_store = PaperTradingStore.from_env()
stock_pool_producer_store = StockPoolProducerStore.from_env()
user_store = UserAuthStore.from_env()
feedback_store = ProductFeedbackStore.from_env()
user_policy_store = UserPolicyStore.from_env()
credential_store = CredentialStore.from_env()
research_store.task_ready_model_route_resolver = lambda owner: credential_store.resolve_model_route(
    owner, "byq-product")
operations_store = OperationsStore.from_env()
plugin_center_store = PluginCenterStore.from_env()
market_data_store = MarketDataStore.from_env()
signal_job_store = SignalJobStore.from_env()
ml_training_store = MLTrainingRunStore.from_env()
ml_prediction_store = MLPredictionRunStore.from_env()
data_sync_store = DataSyncStore.from_env()
data_demand_store = DataDemandStore.from_env()
market_automation_store = MarketAutomationStore.from_env()
industry_market_data_store = IndustryMarketDataStore.from_env()
fund_research_store = FundResearchStore.from_env()
fund_catalog_store = FundCatalogStore.from_env()
fund_event_research_store = FundEventResearchStore.from_env()
series_store = MarketSeriesStore.from_env()
macro_database = MacroDatabaseStore.from_env()
calculation_store = CalculationStore.from_env()
schedule_store = ScheduleStore.from_env()
data_center = DataCenterClient(LocalTransport(macro_database, series_store))
macro_release_store = MacroReleaseStore.from_env()
market_readiness_store = MarketReadinessStore(
    series_assessor=series_store.assess,
    macro_release_assessor=macro_release_store.assess,
    fund_research_assessor=lambda requirement: fund_research_store.assess_conversation(
        requirement, calendar=industry_market_data_store,
    ),
    industry_research_assessor=industry_market_data_store.assess_conversation,
    fund_event_assessor=lambda requirement, scope: fund_event_research_store.assess_conversation(
        requirement, scope, calendar=industry_market_data_store,
    ),
)
security_master_store = SecurityMasterStore.from_env()
conversation_store = ConversationCatalogStore.from_env()
research_data_continuation_store = ResearchDataContinuationStore.from_env()
backtest_store = BacktestJobStore.from_env()
factor_job_store = FactorJobStore.from_env()
optimization_job_store = OptimizationJobStore.from_env()
workspace_tenancy_store = WorkspaceTenancyStore.from_env()
workspace_runtime_reset_store = WorkspaceRuntimeResetStore.from_env()
CREDENTIAL_RESOLVER_TOKEN = os.environ.get("BYQ_CREDENTIAL_RESOLVER_TOKEN")
FEEDBACK_HUB_RELAY_TOKEN = os.environ.get("BYQ_FEEDBACK_HUB_RELAY_TOKEN")
RUNTIME_AUTHORITY_TOKEN = os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")
MCP_BACKEND_PROOF_TOKEN = os.environ.get("BYQ_MCP_BACKEND_PROOF_TOKEN")
MCP_ACP_JUDGMENT_PROOF_TOKEN = os.environ.get("BYQ_MCP_ACP_JUDGMENT_PROOF_TOKEN")
GATEWAY_SERVICE_TOKEN = os.environ.get("BYQ_GATEWAY_SERVICE_TOKEN")
if GATEWAY_SERVICE_TOKEN is not None and len(GATEWAY_SERVICE_TOKEN.encode("utf-8")) < 32:
    raise RuntimeError("Gateway Backend service credential must be at least 32 UTF-8 bytes")
if (MCP_ACP_JUDGMENT_PROOF_TOKEN and MCP_ACP_JUDGMENT_PROOF_TOKEN in {
        MCP_BACKEND_PROOF_TOKEN, RUNTIME_AUTHORITY_TOKEN}):
    raise RuntimeError("ACP judgment Backend proof credential must be distinct")
if (GATEWAY_SERVICE_TOKEN and GATEWAY_SERVICE_TOKEN in {
        MCP_BACKEND_PROOF_TOKEN, RUNTIME_AUTHORITY_TOKEN, MCP_ACP_JUDGMENT_PROOF_TOKEN}):
    raise RuntimeError("Gateway Backend service credential must be distinct")
if os.environ.get("BYQ_BOOTSTRAP_ADMIN_USERNAME") and os.environ.get("BYQ_BOOTSTRAP_ADMIN_PASSWORD"):
    user_store.ensure_bootstrap_admin(
        os.environ["BYQ_BOOTSTRAP_ADMIN_USERNAME"],
        os.environ["BYQ_BOOTSTRAP_ADMIN_PASSWORD"],
    )
backtest_objects = LocalObjectStore.from_env()


def _resolved_tushare_provider(*, source: str = "sync") -> tuple[TushareProvider, dict[str, object]]:
    if data_provider is not None:
        return data_provider, {"source": "test_override", "credential_id": None, "version": None}
    return resolved_tushare_provider(credential_store, source=source)


def _operations_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except OperationsForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except OperationsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OperationsPersistenceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _plugin_center_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except PluginCenterForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PluginCenterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PluginCenterConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PluginCenterPersistenceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _ml_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except MLValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.public_problem()) from exc
    except (MLTrainingNotFound, MLPredictionNotFound, ResearchNotFound, PaperTradingNotFound, SecurityMasterNotFound,
            MarketAutomationNotFound) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (MLTrainingConflict, MLPredictionConflict, PaperTradingConflict, SecurityMasterConflict,
            MarketAutomationConflict, IdempotencyConflict, InvalidTransition) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PaperTradingForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (MLTrainingPersistenceError, MLPredictionPersistenceError, ResearchPersistenceError, PaperTradingPersistenceError,
            SecurityMasterPersistenceError, MarketReadinessPersistenceError,
            MarketAutomationPersistenceError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _health_payload() -> dict[str, str]:
    return {
        "service": SERVICE,
        "status": "ok",
        "version": VERSION,
    }


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return _health_payload()


@app.get("/readyz")
def readyz() -> dict[str, str]:
    try:
        with agent_store.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = '1000ms'")
            ready = connection.exec_driver_sql("SELECT 1").scalar()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="backend database is unavailable") from exc
    if ready != 1:
        raise HTTPException(status_code=503, detail="backend database is unavailable")
    return {**_health_payload(), "database": "ready"}


def _conversation_owner(request: Request) -> str:
    owner = request.headers.get("x-byq-owner-principal")
    workspace_id = request.headers.get("x-byq-workspace-id")
    try:
        workspace_tenancy_store.resolve_context(owner, workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="trusted workspace context required") from exc
    assert owner is not None
    return owner


def _feedback_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except FeedbackNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FeedbackForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FeedbackConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FeedbackRateLimited as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (FeedbackUnsafe, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FeedbackPersistenceError as exc:
        raise HTTPException(status_code=503, detail="feedback storage is unavailable") from exc


def _conversation_call(call: Callable[[], dict[str, object] | list[dict[str, object]]]) -> Any:
    try:
        return call()
    except ConversationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConversationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConversationPersistenceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/v1/product/conversations", status_code=201)
def create_conversation(payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _conversation_call(lambda: {"conversation": conversation_store.create(
        _conversation_owner(request), payload.get("runtime_session_id"), payload.get("trace_id")
    )})


@app.get("/v1/product/conversations")
def list_conversations(
    request: Request,
    status: str = "active",
    search: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, object]:
    return _conversation_call(lambda: conversation_store.list(
        _conversation_owner(request), status=status, search=search, limit=limit, offset=offset
    ))


@app.get("/v1/product/conversations/by-runtime/{session_id}")
def conversation_by_runtime(session_id: str, request: Request) -> dict[str, object]:
    return _conversation_call(lambda: {"conversation": conversation_store.get_by_runtime_session(
        _conversation_owner(request), session_id
    )})


@app.get("/v1/product/conversations/{conversation_id}")
def get_conversation(conversation_id: str, request: Request,
                     latest_message_only: bool = False) -> dict[str, object]:
    owner = _conversation_owner(request)
    return _conversation_call(lambda: {
        "conversation": conversation_store.get(owner, conversation_id),
        "messages": (conversation_store.messages(owner, conversation_id, limit=1, newest_first=True)
                     if latest_message_only else conversation_store.messages(owner, conversation_id)),
    })


@app.post("/v1/product/conversations/{conversation_id}/messages", status_code=201)
def append_conversation_message(conversation_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    owner = _conversation_owner(request)
    role = payload.get("role", "user")
    if role == "user":
        return _conversation_call(lambda: {"message": conversation_store.append_user_message(
            owner, conversation_id, payload.get("content"),
            expected_previous_sequence=payload.get("expected_previous_sequence"),
        )})
    if role == "assistant":
        return _conversation_call(lambda: {"message": conversation_store.append_assistant_message(
            owner, conversation_id, payload.get("content"), payload.get("workflow_sequence")
        )})
    return _conversation_call(lambda: (_ for _ in ()).throw(ValueError("role must be user or assistant")))


@app.post("/internal/agent-lifecycle/{conversation_id}")
def consume_agent_lifecycle(conversation_id: str, payload: dict[str, Any], request: Request) -> dict:
    # This private consumer may record exact terminal facts for an existing
    # disabled-owner root. The store validates ownership and terminal-only authority.
    # Ordinary conversation and Agent APIs retain active-context validation.
    owner = request.headers.get("x-byq-owner-principal")
    if not owner:
        raise HTTPException(status_code=401, detail="trusted workspace context required")
    if request.headers.get("x-byq-actor-principal") != owner:
        raise HTTPException(status_code=403, detail="trusted catalog consumer required")
    conversation = _conversation_call(lambda: conversation_store.get(owner, conversation_id))
    if (set(payload) != {"session_id", "trace_id", "event"}
            or payload["session_id"] != conversation["runtime_session_id"]
            or payload["trace_id"] != conversation["trace_id"]
            or conversation["workspace_id"] != request.headers.get("x-byq-workspace-id")):
        raise HTTPException(status_code=422, detail="lifecycle conversation identity mismatch")
    return _agent_call(lambda: {"receipt": agent_store.consume_runtime_lifecycle_event(
        payload["event"], trusted_owner=owner, trusted_workspace=conversation["workspace_id"],
        trusted_session_id=conversation["runtime_session_id"], trusted_trace_id=conversation["trace_id"],
        trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"))})


@app.get("/internal/runtime-authority/current")
def get_current_runtime_authority() -> dict[str, object]:
    """Read the current public boot identity; never returns a service secret."""
    current = agent_store.current_runtime_authority()
    if current is None:
        raise HTTPException(status_code=503, detail="runtime authority is not initialized")
    return current


def _require_runtime_authority_bearer(request: Request) -> None:
    if not RUNTIME_AUTHORITY_TOKEN:
        raise HTTPException(status_code=503, detail="runtime authority service credential is unavailable")
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {RUNTIME_AUTHORITY_TOKEN}"
    if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="runtime authority service credential required")


def _require_gateway_service_bearer(request: Request) -> None:
    if not GATEWAY_SERVICE_TOKEN:
        raise HTTPException(status_code=503, detail="Gateway Backend service credential is unavailable")
    if len(GATEWAY_SERVICE_TOKEN.encode("utf-8")) < 32:
        raise HTTPException(status_code=503, detail="Gateway Backend service credential is too short")
    if GATEWAY_SERVICE_TOKEN in {RUNTIME_AUTHORITY_TOKEN, MCP_BACKEND_PROOF_TOKEN,
                                 MCP_ACP_JUDGMENT_PROOF_TOKEN}:
        raise HTTPException(status_code=503, detail="Gateway Backend service credential is not distinct")
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {GATEWAY_SERVICE_TOKEN}"
    if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Gateway Backend service credential required")


def _workspace_runtime_reset_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except WorkspaceRuntimeResetNotFound as error:
        raise HTTPException(status_code=404, detail="exact personal Workspace reset scope was not found") from error
    except WorkspaceRuntimeResetConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except WorkspaceRuntimeResetPersistenceError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _runtime_reset_identity_headers(request: Request) -> tuple[str, str]:
    owner = request.headers.get("x-byq-owner-principal")
    workspace = request.headers.get("x-byq-workspace-id")
    if not owner or not workspace:
        raise HTTPException(status_code=401, detail="exact owner and Workspace headers are required")
    return owner, workspace


@app.post("/internal/workspace-runtime-reset/begin")
def begin_workspace_runtime_reset(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if set(payload) != {"schema_version"} or payload.get("schema_version") != "workspace-runtime-reset-begin.v1":
        raise HTTPException(status_code=422, detail="exact Workspace runtime reset begin request required")
    owner, workspace = _runtime_reset_identity_headers(request)
    return _workspace_runtime_reset_call(lambda: workspace_runtime_reset_store.begin(
        owner_principal=owner, workspace_id=workspace))


@app.post("/internal/workspace-runtime-reset/finalize")
def finalize_workspace_runtime_reset(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if (set(payload) != {"schema_version", "reset_id", "released_sessions"}
            or payload.get("schema_version") != "workspace-runtime-reset-finalize.v1"):
        raise HTTPException(status_code=422, detail="exact Workspace runtime reset finalize request required")
    owner, workspace = _runtime_reset_identity_headers(request)
    return _workspace_runtime_reset_call(lambda: workspace_runtime_reset_store.finalize(
        owner_principal=owner, workspace_id=workspace,
        reset_id=payload.get("reset_id"), released_sessions=payload.get("released_sessions")))


@app.post("/internal/workspace-reset/begin")
def begin_workspace_reset(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if (set(payload) != {"schema_version", "request_key"}
            or payload.get("schema_version") != "workspace-reset-begin.v1"):
        raise HTTPException(status_code=422, detail="exact Workspace reset begin request required")
    owner, workspace = _runtime_reset_identity_headers(request)
    return _workspace_runtime_reset_call(lambda: workspace_runtime_reset_store.begin_workspace_reset(
        owner_principal=owner, workspace_id=workspace, idempotency_key=payload.get("request_key")))


@app.post("/internal/workspace-reset/finalize")
def finalize_workspace_reset(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if (set(payload) != {"schema_version", "reset_id", "request_key", "released_sessions"}
            or payload.get("schema_version") != "workspace-reset-finalize.v1"):
        raise HTTPException(status_code=422, detail="exact Workspace reset finalize request required")
    owner, workspace = _runtime_reset_identity_headers(request)
    return _workspace_runtime_reset_call(lambda: workspace_runtime_reset_store.finalize_workspace_reset(
        owner_principal=owner, workspace_id=workspace, reset_id=payload.get("reset_id"),
        idempotency_key=payload.get("request_key"), released_sessions=payload.get("released_sessions")))


@app.post("/internal/runtime-authority/boot")
def rotate_runtime_authority(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if set(payload) != {"schema_version", "boot_id"} or payload.get("schema_version") != "byq-runtime-authority-boot.v1":
        raise HTTPException(status_code=422, detail="exact runtime authority boot request required")
    return _agent_call(lambda: {"receipt": agent_store.rotate_runtime_authority(payload["boot_id"])})


@app.get("/internal/runtime-authority/sessions/{session_id}/roots")
def get_runtime_roots_for_session(session_id: str, request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    return _agent_call(lambda: agent_store.runtime_roots_for_scope(
        owner_principal=request.headers.get("x-byq-owner-principal"),
        workspace_id=request.headers.get("x-byq-workspace-id"),
        session_id=session_id,
        trace_id=request.headers.get("x-byq-trace-id"),
    ))


@app.post("/internal/runtime-authority/sessions/{session_id}/replacement")
def authorize_runtime_session_replacement(session_id: str, payload: dict[str, Any],
                                          request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    from .session_replacement import authorize_session_replacement
    return _agent_call(lambda: authorize_session_replacement(agent_store, session_id,
        owner_principal=request.headers.get("x-byq-owner-principal"),
        workspace_id=request.headers.get("x-byq-workspace-id"),
        trace_id=request.headers.get("x-byq-trace-id"), payload=payload,
        readiness_store=market_readiness_store))


@app.post("/internal/runtime-authority/roots/{root_run_id}/close")
def close_runtime_authority_root(root_run_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if (set(payload) != {"schema_version", "boot_id", "sequence", "outcome", "event_sha256"}
            or payload.get("schema_version") != "byq-runtime-root-close.v1"):
        raise HTTPException(status_code=422, detail="exact runtime root close request required")
    return _agent_call(lambda: {"receipt": agent_store.close_runtime_root(
        root_run_id, boot_id=payload["boot_id"], sequence=payload["sequence"],
        outcome=payload["outcome"], event_sha256=payload["event_sha256"])})


@app.get("/internal/runtime-authority/workspaces/{workspace_id}/agent-admission")
def workspace_agent_admission(workspace_id: str, root_run_id: str, session_id: str,
                              request: Request, runner_identity: str | None = None,
                              operator_scope: str | None = None) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    if runner_identity is None and operator_scope is None:
        return _agent_call(lambda: agent_store.workspace_agent_admission(
            owner_principal=request.headers.get("x-byq-owner-principal"),
            workspace_id=workspace_id, root_run_id=root_run_id, session_id=session_id,
            boot_id=request.headers.get("x-byq-runtime-boot-id")))
    if runner_identity is None or operator_scope is None:
        raise HTTPException(status_code=422,
                            detail="runner_identity and operator_scope must be provided together")
    query_names = {"root_run_id", "session_id", "runner_identity", "operator_scope"}
    if (set(request.query_params.keys()) != query_names
            or any(len(request.query_params.getlist(name)) != 1 for name in query_names)):
        raise HTTPException(status_code=422, detail="qualified admission query fields are invalid")
    return _agent_call(lambda: agent_store.workspace_agent_admission_qualified(
        owner_principal=request.headers.get("x-byq-owner-principal"),
        workspace_id=workspace_id, root_run_id=root_run_id, session_id=session_id,
        trace_id=request.headers.get("x-byq-trace-id"),
        boot_id=request.headers.get("x-byq-runtime-boot-id"),
        runner_identity_json=runner_identity, operator_scope_json=operator_scope))


@app.post("/internal/runtime-authority/workspaces/{workspace_id}/session-isolation/{stage}")
def handoff_session_isolation(workspace_id: str, stage: str, payload: dict[str, Any], request: Request):
    from .session_isolation import isolate

    _require_runtime_authority_bearer(request)
    if request.headers.get("x-byq-actor-principal"):
        raise HTTPException(status_code=403, detail="private runtime context required")
    return _agent_call(lambda: isolate(
        agent_store, workspace=workspace_id, stage=stage, envelope=payload,
        owner=request.headers.get("x-byq-owner-principal"),
        boot=request.headers.get("x-byq-runtime-boot-id")))


@app.post("/internal/runtime-authority/roots/{root_run_id}/transfer")
def transfer_runtime_root_authority(root_run_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_runtime_authority_bearer(request)
    actor = request.headers.get("x-byq-actor-principal", "")
    if actor.startswith("byq-product-agent-"):
        raise HTTPException(status_code=403, detail="runtime root transfer requires private service context")
    fields = {"schema_version", "previous_boot_id", "previous_authority_epoch", "boot_id", "authority_epoch"}
    if set(payload) != fields or payload.get("schema_version") != "byq-runtime-root-authority-transfer.v1":
        raise HTTPException(status_code=422, detail="exact runtime root authority transfer request required")
    owner = request.headers.get("x-byq-owner-principal")
    workspace = request.headers.get("x-byq-workspace-id")
    session = request.headers.get("x-byq-session-id")
    trace = request.headers.get("x-byq-trace-id")
    if not all((owner, workspace, session, trace)):
        raise HTTPException(status_code=401, detail="exact runtime root transfer scope is required")
    return _agent_call(lambda: {"receipt": agent_store.transfer_runtime_root_authority(
        root_run_id, previous_boot_id=payload["previous_boot_id"],
        previous_authority_epoch=payload["previous_authority_epoch"], boot_id=payload["boot_id"],
        authority_epoch=payload["authority_epoch"], owner_principal=owner,
        workspace_id=workspace, session_id=session, trace_id=trace)})


def _continuation_consumer_context(request: Request) -> dict:
    # This is the existing private Gateway catalog consumer, before a model
    # root exists. MCP action admission below still requires full Agent context.
    owner = _conversation_owner(request)
    if request.headers.get('x-byq-actor-principal') != owner:
        raise HTTPException(status_code=403, detail='trusted continuation consumer required')
    return {'owner_principal': owner, 'actor_principal': owner,
        'workspace_id': request.headers['x-byq-workspace-id']}


@app.post('/internal/task-continuation/{reservation_id}/authorize-tool')
def authorize_continuation_tool(reservation_id: str, payload: dict[str, Any], request: Request) -> dict:
    from .continuation_scope import authorize
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: authorize(research_store, reservation_id, payload, context))


@app.post('/internal/task-continuation/{conversation_id}/claim')
def claim_task_continuation(conversation_id: str, request: Request,
        payload: dict[str, Any] | None = None) -> dict:
    context = _continuation_consumer_context(request)
    if payload:
        from packages.contracts.continuation_request import RESERVATION_SCHEMA_VERSION_V3
        if (set(payload) != {'reservation_schema_version', 'signal_job_id'}
                or payload.get('reservation_schema_version') != RESERVATION_SCHEMA_VERSION_V3
                or not isinstance(payload.get('signal_job_id'), str)):
            raise HTTPException(status_code=422, detail='exact v3 SignalJob claim required')
        return _research_call(lambda: research_store.claim_default_continuation_v3(
            conversation_id, signal_job_id=payload['signal_job_id'], trusted_context=context))
    # The empty-body form is the separately gated legacy F6/internal path. The
    # default consumer enters through /peek and may claim only typed v3 work.
    return _research_call(lambda: research_store.claim_conversation_continuation(
        conversation_id, trusted_context=context))


@app.post('/internal/task-continuation/{conversation_id}/peek')
def peek_task_continuation(conversation_id: str, request: Request) -> dict:
    context = _continuation_consumer_context(request)
    candidate = _research_call(lambda: research_store.peek_default_continuation_v3(
        conversation_id, trusted_context=context))
    # The default consumer is v3-only. Historical v1/v2 liabilities remain
    # available through the explicitly gated claim path, but a missing or
    # blocked v3 candidate must never fall back to a legacy eligible intent.
    result = candidate if candidate is not None else {'status': 'waiting'}
    receipt = result.get("receipt")
    terminal = isinstance(receipt, dict) and receipt.get("status") in {"settled", "rejected", "cancelled"}
    data_waiting = research_data_continuation_store.has_waiting(
        conversation_id, owner=context["owner_principal"], workspace=context["workspace_id"],
    )
    if data_waiting and (candidate is None or terminal):
        result = {**result, "research_data_waiting": True}
    pending = (data_waiting or result.get("status") == "eligible"
               or (isinstance(receipt, dict) and not terminal)
               or research_store.has_inflight_continuation_work(conversation_id, trusted_context=context))
    return {**result, "background_pending": pending}


@app.get('/internal/task-continuation/{conversation_id}/reservations/{reservation_id}')
def get_exact_task_continuation(conversation_id: str, reservation_id: str,
        request: Request) -> dict:
    context = _continuation_consumer_context(request)
    return _research_call(lambda: research_store.get_default_continuation_v3_exact(
        conversation_id, reservation_id, trusted_context=context))


@app.post('/internal/task-continuation/{conversation_id}/cancel')
def cancel_task_continuation(conversation_id: str, payload: dict[str, Any], request: Request) -> dict:
    context = _continuation_consumer_context(request)
    if set(payload) != {'reservation_id'}:
        raise HTTPException(status_code=422, detail='exact v3 continuation reservation required')
    return _research_call(lambda: research_store.cancel_default_continuation_v3(
        conversation_id, payload['reservation_id'], trusted_context=context))


@app.post('/internal/task-continuation/{task_id}/dispatch')
def dispatch_task_continuation(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    context = _continuation_consumer_context(request)
    if set(payload) != {'reservation_id'}:
        raise HTTPException(status_code=422, detail='exact continuation reservation required')
    return _research_call(lambda: research_store.claim_continuation_dispatch(
        task_id, payload['reservation_id'], trusted_context=context))


@app.post('/internal/task-continuation/{task_id}/block')
def block_task_continuation(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    context = _continuation_consumer_context(request)
    if set(payload) != {'reason'}:
        raise HTTPException(status_code=422, detail='exact continuation blocker required')
    return _research_call(lambda: research_store.block_continuation(task_id, payload['reason'], trusted_context=context))


@app.post('/internal/task-continuation/{task_id}/receipt')
def record_task_continuation_receipt(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    context = _continuation_consumer_context(request)
    allowed = {'reservation_id', 'status', 'run_id', 'charged_tokens', 'settlement_sha256',
        'outcome', 'request_usage', 'idempotency_key'}
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail='invalid continuation receipt fields')
    if not {'reservation_id', 'status'} <= set(payload):
        raise HTTPException(status_code=422, detail='original reservation and status required')
    if 'request_usage' in payload and 'charged_tokens' in payload:
        raise HTTPException(status_code=422, detail='request usage cannot be combined with legacy token charges')
    return _research_call(lambda: research_store.record_continuation_receipt(
        task_id, trusted_context=context, **payload))


@app.post('/internal/research-judgment/{task_id}/admit')
def admit_research_judgment_call(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    # ADR-0085 P3 private runtime-adapter consumer. It reserves one bounded
    # model call for the current plan stage; the count is server-derived.
    context = _continuation_consumer_context(request)
    try:
        return _research_call(lambda: research_store.admit_research_stage_call(
            task_id, payload, trusted_context=context))
    except StageModelCallLimitExceeded as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post('/internal/research-judgment/{task_id}/stage-claim')
def claim_research_judgment_stage(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    # ADR-0107 judgment-only consumer lease. The claim never authorizes a
    # dispatch and never creates a model-call admission; it is unknown-safe
    # (a possibly-dispatched or non-admitted call is never re-claimable). A real
    # runtime-authority service bearer is required (never just an x-byq-* header).
    _require_runtime_authority_bearer(request)
    context = _continuation_consumer_context(request)
    call_identity = request.headers.get('x-byq-judgment-call-identity', '')
    return _research_call(lambda: research_store.claim_judgment_stage_call(
        task_id, call_identity, payload, trusted_context=context))


@app.get("/internal/research-judgment/recovery-candidates")
def judgment_recovery_candidates(request: Request, after: str = Query("", pattern="^([0-9a-f]{32})?$")) -> dict:
    _require_runtime_authority_bearer(request)
    boot = request.headers.get("x-byq-runtime-boot-id")
    if not boot or not re.fullmatch("[0-9a-f]{32}", boot):
        raise HTTPException(status_code=401, detail="current runtime boot required")
    return _research_call(lambda: _agent_call(lambda: {
        "roots": research_store.judgment_recovery_candidates(
            runtime_boot_id=boot, agent_store=agent_store, after=after)}))


@app.get('/internal/research-judgment/stages')
def list_research_judgment_stages(request: Request) -> dict:
    # ADR-0107 consumer selection (READ-ONLY): tasks whose current plan stage is
    # a judgment stage. This global list is service-only (runtime-authority
    # bearer) and deliberately tenant-agnostic; it is never exposed to an
    # ordinary Product caller and needs no per-tenant context.
    _require_runtime_authority_bearer(request)
    return _research_call(lambda: {'stages': research_store.list_judgment_turn_tasks()})


@app.post('/internal/research-judgment/{task_id}/stage-dispatch-intent')
def record_research_judgment_dispatch_intent(task_id: str, payload: dict[str, Any],
                                             request: Request) -> dict:
    # ADR-0107: persist the dispatch-intent BEFORE the consumer sends the Adapter
    # run request; only the live lease owner may persist it, so an expired owner
    # cannot late-start a run. A real runtime-authority service bearer is required.
    _require_runtime_authority_bearer(request)
    context = _continuation_consumer_context(request)
    call_identity = request.headers.get('x-byq-judgment-call-identity', '')
    return _research_call(lambda: research_store.record_judgment_dispatch_intent(
        task_id, call_identity, payload, trusted_context=context))


@app.get('/internal/research-judgment/{task_id}/dispatch')
def research_judgment_dispatch_descriptor(task_id: str, request: Request) -> dict:
    # ADR-0107: the real business gate before any dispatch. The consumer must read
    # this bounded descriptor (task status/approval/version/stage) and only
    # dispatch when kind == "judgment_turn"; the SQL stage whitelist alone is not
    # authorization. Service-only (runtime-authority bearer).
    _require_runtime_authority_bearer(request)
    context = _continuation_consumer_context(request)
    return _research_call(lambda: research_store.plan_continuation_dispatch(
        task_id, trusted_context=context))


def _acp_judgment_scope(request: Request) -> tuple[dict[str, str], str]:
    owner = request.headers.get("x-byq-owner-principal")
    workspace = request.headers.get("x-byq-workspace-id")
    boot_id = request.headers.get("x-byq-runtime-boot-id")
    if not owner or not workspace or not boot_id:
        raise HTTPException(status_code=401, detail="trusted owner, Workspace and runtime boot are required")
    return {"owner_principal": owner, "workspace_id": workspace}, boot_id


def _acp_judgment_gateway_user_scope(request: Request) -> dict[str, str]:
    """Read the authenticated owner identity forwarded by the trusted Gateway."""
    owner = request.headers.get("x-byq-owner-principal")
    workspace = request.headers.get("x-byq-workspace-id")
    actor = request.headers.get("x-byq-actor-principal")
    if not owner or not workspace or not actor:
        raise HTTPException(status_code=401, detail="Gateway owner, Workspace and actor are required")
    if actor != owner:
        raise HTTPException(status_code=403, detail="ACP judgment cancel intent requires the authenticated task owner")
    return {"owner_principal": owner, "workspace_id": workspace, "actor_principal": actor}


@app.post("/internal/research-judgment/{task_id}/acp-root/begin")
def begin_acp_research_judgment_root(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    _require_runtime_authority_bearer(request)
    from packages.contracts.research_judgment import validate_acp_judgment_root_begin_request

    try:
        validate_acp_judgment_root_begin_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context, boot_id = _acp_judgment_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.begin_acp_judgment_root(
        task_id, payload, trusted_context=context, runtime_boot_id=boot_id,
        agent_store=agent_store)))


@app.post("/internal/research-judgment/{task_id}/acp-root/register-agent")
def register_acp_research_judgment_root_agent(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    _require_runtime_authority_bearer(request)
    from packages.contracts.research_judgment import validate_acp_judgment_agent_register_request

    try:
        validate_acp_judgment_agent_register_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context, boot_id = _acp_judgment_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.register_acp_judgment_root_agent(
        task_id, payload, trusted_context=context, runtime_boot_id=boot_id,
        agent_store=agent_store)))


@app.post("/internal/research-judgment/{task_id}/acp-root/result")
def record_acp_research_judgment_root_result(task_id: str, payload: dict[str, Any],
                                             request: Request) -> dict:
    _require_runtime_authority_bearer(request)
    from packages.contracts.research_judgment import validate_acp_judgment_result_request

    try:
        validate_acp_judgment_result_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context, boot_id = _acp_judgment_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.record_acp_judgment_root_result(
        task_id, payload, trusted_context=context, runtime_boot_id=boot_id,
        agent_store=agent_store)))


@app.post("/internal/research-judgment/{task_id}/acp-root/settle")
def settle_acp_research_judgment_root(task_id: str, payload: dict[str, Any],
                                      request: Request) -> dict:
    _require_runtime_authority_bearer(request)
    from .research_judgment import validate_acp_judgment_settlement_request

    try:
        validate_acp_judgment_settlement_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context, boot_id = _acp_judgment_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.settle_acp_judgment_root(
        task_id, payload, trusted_context=context, runtime_boot_id=boot_id,
        agent_store=agent_store)))


@app.post("/internal/research-judgment/{task_id}/acp-root/cancel-intent")
def record_acp_research_judgment_cancel_intent(task_id: str, payload: dict[str, Any],
                                               request: Request) -> dict:
    _require_gateway_service_bearer(request)
    from .research_judgment import validate_acp_judgment_cancel_intent_request

    try:
        validate_acp_judgment_cancel_intent_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context = _acp_judgment_gateway_user_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.record_acp_judgment_cancel_intent(
        task_id, payload, trusted_context=context, agent_store=agent_store)))


@app.post("/internal/research-judgment/{task_id}/acp-root/status")
def get_acp_research_judgment_root_status(task_id: str, payload: dict[str, Any],
                                          request: Request) -> dict:
    _require_runtime_authority_bearer(request)
    from packages.contracts.research_judgment import validate_acp_judgment_status_request

    try:
        validate_acp_judgment_status_request(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    context, boot_id = _acp_judgment_scope(request)
    return _research_call(lambda: _agent_call(lambda: research_store.get_acp_judgment_root_status(
        task_id, payload, trusted_context=context, runtime_boot_id=boot_id,
        agent_store=agent_store)))


@app.post('/internal/research-judgment/{task_id}/result')
def record_research_judgment_result(task_id: str, payload: dict[str, Any], request: Request) -> dict:
    # ADR-0085 P3 private runtime-adapter consumer. ONE atomic named store
    # operation validates/commits an accepted proposal, records the authoritative
    # durable-progress receipt, completes the stage-call admission and converges a
    # terminal ResearchTask. A failure leaves plan/task/call/receipts unchanged.
    context = _continuation_consumer_context(request)
    return _research_call(lambda: research_store.record_research_judgment_result(
        task_id, payload, trusted_context=context))


@app.post("/internal/domain-call-evidence/{conversation_id}")
def consume_domain_call_evidence(conversation_id: str, payload: dict[str, Any], request: Request) -> dict:
    # Private Gateway consumer. Never exposed through Product API or MCP.
    owner = request.headers.get("x-byq-owner-principal")
    if not owner:
        raise HTTPException(status_code=401, detail="trusted workspace context required")
    if request.headers.get("x-byq-actor-principal") != owner:
        raise HTTPException(status_code=403, detail="trusted catalog consumer required")
    conversation = _conversation_call(lambda: conversation_store.get(owner, conversation_id))
    if (set(payload) != {"session_id", "trace_id", "event"}
            or payload["session_id"] != conversation["runtime_session_id"]
            or payload["trace_id"] != conversation["trace_id"]
            or conversation["workspace_id"] != request.headers.get("x-byq-workspace-id")):
        raise HTTPException(status_code=422, detail="private call conversation identity mismatch")
    return _agent_call(lambda: {"receipt": agent_store.consume_domain_call_evidence(
        payload["event"], trusted_owner=owner, trusted_workspace=conversation["workspace_id"],
        trusted_session_id=conversation["runtime_session_id"], trusted_trace_id=conversation["trace_id"],
        conversation_id=conversation_id, trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"))})


@app.post("/internal/acp/agent-bind")
def bind_acp_native_agent(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if (not isinstance(payload, dict) or payload.get("schema_version") != "byq-acp-agent-bind.v1"):
        raise HTTPException(status_code=422, detail="exact ACP Agent bind request required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                              runtime_boot_id=payload.get("runtime_boot_id"))
    return _agent_call(lambda: agent_store.bind_acp_agent(payload, trusted_scope=scope))


@app.get("/internal/acp/agent-binding")
def get_acp_native_agent_binding(request: Request, root_run_id: str,
                                 native_agent_session_id: str) -> dict[str, object]:
    scope = _acp_private_scope(request, root_run_id=root_run_id)
    return _agent_call(lambda: agent_store.get_acp_agent_binding(
        root_run_id=root_run_id, native_agent_session_id=native_agent_session_id,
        trusted_scope=scope))


@app.post("/internal/acp/domain-call-observe")
def observe_acp_domain_call(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != "byq-acp-domain-call-observe.v1"):
        raise HTTPException(status_code=422, detail="exact ACP domain call observation required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                              runtime_boot_id=payload.get("runtime_boot_id"))
    return _agent_call(lambda: agent_store.observe_acp_domain_call(payload, trusted_scope=scope))


@app.get("/internal/acp/domain-call-observation")
def get_acp_domain_call_observation(request: Request, mcp_request_id: str) -> dict[str, object]:
    scope = _acp_private_scope(request)
    return _agent_call(lambda: agent_store.get_acp_domain_call_observation(
        mcp_request_id=mcp_request_id, trusted_scope=scope))


@app.post("/internal/acp/tool-ingress-observe")
def observe_acp_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != "byq-acp-tool-ingress-observe.v1"):
        raise HTTPException(status_code=422, detail="exact ACP tool ingress observation required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                              runtime_boot_id=payload.get("runtime_boot_id"))
    return _agent_call(lambda: agent_store.observe_acp_tool_ingress(payload, trusted_scope=scope))


@app.post("/internal/acp/tool-ingress-abort")
def abort_acp_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != "byq-acp-tool-ingress-abort.v1"):
        raise HTTPException(status_code=422, detail="exact ACP tool ingress abort request required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                              runtime_boot_id=payload.get("runtime_boot_id"))
    return _agent_call(lambda: agent_store.abort_acp_tool_ingress_before_dispatch(
        payload, trusted_scope=scope))


@app.post("/internal/acp/tool-ingress-settle")
def settle_acp_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != "byq-acp-tool-ingress-settle.v1"):
        raise HTTPException(status_code=422, detail="exact ACP tool ingress settlement required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                              runtime_boot_id=payload.get("runtime_boot_id"))
    return _agent_call(lambda: agent_store.settle_acp_tool_ingress(payload, trusted_scope=scope))


@app.post("/internal/acp/agent-authorize")
def authorize_acp_agent_tool(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Authorize one exact observed ACP ingress with a narrow durable denial receipt."""
    scope = _acp_private_scope(request)
    if any(name not in request.headers for name in _ACP_RUN_HEADERS):
        raise HTTPException(status_code=401, detail="exact trusted ACP native Agent headers are required")
    depth_value = request.headers.get("x-byq-acp-depth")
    if depth_value not in {"0", "1"}:
        raise HTTPException(status_code=422, detail="invalid exact ACP Agent depth")
    trusted_identity = {
        "root_run_id": scope["root"],
        "runtime_boot_id": scope["boot_id"],
        "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
        "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
        "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
        "origin": request.headers.get("x-byq-acp-origin"),
        "depth": int(depth_value),
    }

    def operation() -> dict[str, object]:
        result = agent_store.authorize_acp_agent_tool(payload, trusted_scope=scope,
            trusted_identity=trusted_identity)
        if result["status"] == "denied":
            return result
        effective = user_policy_store.evaluate_authorization(scope["owner"], result["authorization"])
        if effective.get("decision") == "policy_denied":
            agent_store.record_audit(
                {
                    "run_id": result["authorization"].get("run_id"),
                    "action": "policy.enforce",
                    "outcome": "denied",
                    "resource_type": payload["arguments"].get("resource_type"),
                    "resource_id": payload["arguments"].get("resource_id"),
                    "detail": {
                        "domain_action": payload["arguments"].get("action"),
                        "policy_rule_id": effective.get("policy_rule_id"),
                    },
                },
                trusted_owner=scope["owner"],
                trusted_actor=scope["actor"],
            )
            raise HTTPException(status_code=403, detail="authorization denied by user policy")
        return {"status": "ok", "authorization": effective}

    return _agent_call(operation)


@app.post("/internal/acp/market-read-audit")
def record_acp_market_read_audit(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Persist the actual MCP callback outcome for an exactly authorized metadata read."""
    scope, trusted_identity, observation_id = _acp_market_read_identity(request) or (
        None, None, None)
    if scope is None or trusted_identity is None:
        raise HTTPException(status_code=401, detail="exact trusted ACP market read identity is required")
    if not isinstance(payload, dict) or payload.get("mcp_request_id") != observation_id:
        raise HTTPException(status_code=409, detail="ACP market read audit must match its observed ingress")
    return _agent_call(lambda: agent_store.record_acp_market_read_audit(
        payload, trusted_scope=scope, trusted_identity=trusted_identity))


@app.post("/internal/acp/judgment-tool-ingress-observe")
def observe_acp_judgment_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if payload.get("schema_version") != "byq-acp-tool-ingress-observe.v1":
        raise HTTPException(status_code=422, detail="exact ACP judgment tool observation required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                               runtime_boot_id=payload.get("runtime_boot_id"), judgment=True)
    return _agent_call(lambda: agent_store.observe_acp_tool_ingress(payload, trusted_scope=scope))


@app.post("/internal/acp/judgment-tool-ingress-abort")
def abort_acp_judgment_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if payload.get("schema_version") != "byq-acp-tool-ingress-abort.v1":
        raise HTTPException(status_code=422, detail="exact ACP judgment tool abort required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                               runtime_boot_id=payload.get("runtime_boot_id"), judgment=True)
    return _agent_call(lambda: agent_store.abort_acp_tool_ingress_before_dispatch(
        payload, trusted_scope=scope))


@app.post("/internal/acp/judgment-tool-ingress-settle")
def settle_acp_judgment_tool_ingress(payload: dict[str, Any], request: Request) -> dict[str, object]:
    if payload.get("schema_version") != "byq-acp-tool-ingress-settle.v1":
        raise HTTPException(status_code=422, detail="exact ACP judgment tool settlement required")
    scope = _acp_private_scope(request, root_run_id=payload.get("root_run_id"),
                               runtime_boot_id=payload.get("runtime_boot_id"), judgment=True)
    return _agent_call(lambda: agent_store.settle_acp_tool_ingress(payload, trusted_scope=scope))


@app.patch("/v1/product/conversations/{conversation_id}")
def update_conversation(conversation_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _conversation_call(lambda: {"conversation": conversation_store.update(
        _conversation_owner(request), conversation_id, payload
    )})


@app.delete("/v1/product/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, request: Request) -> dict[str, object]:
    return _conversation_call(lambda: conversation_store.delete(
        _conversation_owner(request), conversation_id
    ))


def _feedback_context(request: Request) -> dict[str, str]:
    return _required_agent_context(request, include_workspace=True)


def _feedback_client_context(request: Request) -> tuple[str, str]:
    browser = request.headers.get("x-byq-feedback-browser-family", "unavailable")
    operating_system = request.headers.get("x-byq-feedback-os-family", "unavailable")
    allowed_browsers = {"chrome", "edge", "firefox", "safari", "other", "unavailable"}
    allowed_systems = {"windows", "macos", "linux", "android", "ios", "other", "unavailable"}
    return (
        browser if browser in allowed_browsers else "unavailable",
        operating_system if operating_system in allowed_systems else "unavailable",
    )


@app.get("/v1/feedback/options")
def feedback_options(request: Request) -> dict[str, object]:
    _feedback_context(request)
    return _feedback_call(lambda: feedback_store.public_options())


@app.get("/v1/feedback/items")
def feedback_items(
    request: Request, status: str = "all", category: str = "all", query: str = "",
    limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.list_owner(
        trusted_workspace=context["workspace_id"], status=status, category=category,
        query=query, limit=limit, offset=offset,
    ))


@app.post("/v1/feedback/items", status_code=201)
def feedback_create(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.create(
        payload, trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    ))


@app.get("/v1/feedback/receipts")
def feedback_receipt(request: Request, operation: str, idempotency_key: str, feedback_id: str | None = None):
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.reconcile_command(operation, idempotency_key, feedback_id=feedback_id,
        trusted_workspace=context["workspace_id"], trusted_actor=context["actor_principal"]))


@app.get("/v1/feedback/items/{feedback_id}")
def feedback_get(feedback_id: str, request: Request) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.get_owner(
        feedback_id, trusted_workspace=context["workspace_id"],
    ))


@app.put("/v1/feedback/items/{feedback_id}")
def feedback_update(feedback_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.update(
        feedback_id, payload, trusted_workspace=context["workspace_id"],
        trusted_actor=context["actor_principal"],
    ))


@app.get("/v1/feedback/items/{feedback_id}/revisions")
def feedback_revisions(
    feedback_id: str, request: Request, limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.list_revisions(
        feedback_id, trusted_workspace=context["workspace_id"], limit=limit, offset=offset,
    ))


@app.post("/v1/feedback/items/{feedback_id}/preview")
def feedback_preview(feedback_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    if set(payload) != {"expected_version"}:
        raise HTTPException(status_code=422, detail="feedback preview request has invalid fields")
    context = _feedback_context(request)
    browser, operating_system = _feedback_client_context(request)
    return _feedback_call(lambda: feedback_store.preview(
        feedback_id, trusted_workspace=context["workspace_id"], expected_version=payload["expected_version"],
        browser_family=browser, os_family=operating_system,
    ))


@app.post("/v1/feedback/items/{feedback_id}/submit")
def feedback_submit(feedback_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _feedback_context(request)
    submit_payload = dict(payload)
    approval_id = submit_payload.pop("agent_approval_id", None)
    is_product_agent = context["actor_principal"].startswith("byq-product-agent-")
    if is_product_agent and approval_id is None:
        raise HTTPException(status_code=403, detail="Agent feedback submission requires an exact approved agent_approval_id")
    if approval_id is not None:
        try:
            _approved_agent_domain_request(
                approval_id, expected_action="byq_feedback_submit",
                expected_resource_type="product_feedback", expected_resource_id=feedback_id,
                context=context,
            )
        except AgentPersistenceError as exc:
            raise HTTPException(status_code=503, detail="agent approval storage is unavailable") from exc
        except (AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized, ValueError) as exc:
            raise HTTPException(
                status_code=403,
                detail="agent approval does not authorize this exact feedback submission",
            ) from exc
    browser, operating_system = _feedback_client_context(request)
    return _feedback_call(lambda: feedback_store.submit(
        feedback_id, submit_payload, trusted_workspace=context["workspace_id"],
        trusted_actor=context["actor_principal"], browser_family=browser, os_family=operating_system,
    ))


@app.post("/v1/feedback/items/{feedback_id}/withdraw")
def feedback_withdraw(feedback_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _feedback_context(request)
    return _feedback_call(lambda: feedback_store.withdraw(
        feedback_id, payload, trusted_workspace=context["workspace_id"], trusted_actor=context["actor_principal"],
    ))


def _require_feedback_hub_relay(request: Request) -> None:
    supplied = request.headers.get("x-byq-feedback-hub-relay-token", "")
    if not FEEDBACK_HUB_RELAY_TOKEN:
        raise HTTPException(status_code=503, detail="feedback hub relay endpoint is disabled")
    if not supplied or not secrets.compare_digest(supplied, FEEDBACK_HUB_RELAY_TOKEN):
        raise HTTPException(status_code=401, detail="feedback hub relay authentication failed")


@app.post("/internal/feedback-hub/heartbeat")
def feedback_hub_heartbeat(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.hub_relay_heartbeat(payload))


@app.post("/internal/feedback-hub/claim")
def feedback_hub_claim(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.claim_hub_deliveries(payload))


@app.post("/internal/feedback-hub/{event_id}/complete")
def feedback_hub_complete(event_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.complete_hub_delivery(event_id, payload))


@app.post("/internal/feedback-hub/{event_id}/retry")
def feedback_hub_retry(event_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.retry_hub_delivery(event_id, payload))


@app.post("/internal/feedback-hub/status-checks/claim")
def feedback_hub_status_checks_claim(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.claim_hub_status_checks(payload))


@app.get("/internal/feedback-hub/status-candidates")
def feedback_hub_status_candidates(request: Request, limit: int = 10) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.hub_status_candidates(limit=limit))


@app.post("/internal/feedback-hub/{event_id}/status")
def feedback_hub_status(event_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_feedback_hub_relay(request)
    return _feedback_call(lambda: feedback_store.update_hub_status(event_id, payload))


@app.get("/v1/operations/overview")
def operations_overview(request: Request) -> dict[str, object]:
    """Return bounded aggregate state to the admin Product BFF only."""

    return _operations_call(lambda: operations_store.overview(
        actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.put("/v1/operations/budget")
def operations_budget_update(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Update monitoring thresholds; this grants no DSH execution authority."""

    return _operations_call(lambda: operations_store.update_budget(
        payload,
        actor_principal=request.headers.get("x-byq-actor-principal"),
        actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.get("/v1/plugin-center")
def plugin_center_projection(request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.projection(
        actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.get("/v1/plugin-center/plugins/{plugin_id}")
def plugin_center_detail(plugin_id: str, request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.detail(
        plugin_id, actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.post("/v1/plugin-center/changes", status_code=202)
def plugin_center_change(payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.request_change(
        payload,
        actor_principal=request.headers.get("x-byq-actor-principal"),
        actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.post("/v1/plugin-center/qualifications", status_code=202)
def plugin_center_qualification(payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.request_qualification(
        payload,
        actor_principal=request.headers.get("x-byq-actor-principal"),
        actor_role=request.headers.get("x-byq-actor-role"),
    ))


@app.get("/internal/plugin-center/requests/{request_id}")
def plugin_deployment_input(request_id: str, request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.deployment_input(
        request_id, service_token=request.headers.get("x-byq-plugin-deployment-token"),
    ))


@app.post("/internal/plugin-center/requests/{request_id}/result")
def plugin_deployment_result(request_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _plugin_center_call(lambda: plugin_center_store.record_result(
        request_id, payload, service_token=request.headers.get("x-byq-plugin-deployment-token"),
    ))


@app.get("/v1/data/daily")
def daily_data(
    ts_code: str | None = None,
    trade_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, object]:
    try:
        request = DailyRequest(
            ts_code=ts_code,
            trade_date=trade_date,
            start_date=start_date,
            end_date=end_date,
        ).normalized()
        provider, _metadata = _resolved_tushare_provider()
        result = provider.fetch_daily(request)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ProviderCredentialsMissing as error:
        raise HTTPException(status_code=503, detail="data provider is unavailable") from error
    except ProviderAuthorizationError as error:
        raise HTTPException(status_code=503, detail="data provider is unavailable") from error
    except ProviderRateLimited as error:
        raise HTTPException(status_code=429, detail="data provider is rate limited") from error
    except ProviderError as error:
        raise HTTPException(status_code=502, detail="data provider request failed") from error

    return {
        "data": [bar.as_dict() for bar in result.bars],
        "provenance": result.provenance.as_dict(),
    }


def _research_error_detail(error: ValueError):
    # Map known validation failures only. Do not echo upstream text to the model.
    message = str(error)
    historical = {
        "series requires a bounded historical date interval": "end_date",
        "NAV as_of_date must be a completed historical date": "as_of_date",
        "macro as_of_date must be a completed Shanghai date": "as_of_date",
        "as_of_date must be a completed historical Shanghai date": "as_of_date",
    }
    if message in historical:
        yesterday = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
        return {"code": "historical_date_required", "field": historical[message],
                "latest_allowed_date": yesterday.strftime("%Y%m%d")}
    constraints = {
        "invalid research series symbol": ("unsupported_symbol", "symbol"),
        "incorrect macro indicator": ("invalid_symbol", "symbol"),
        "invalid stock series symbol": ("invalid_symbol", "symbol"),
        "invalid series date range": ("invalid_date_range", "start_date"),
        "series interval does not include a period end": ("period_end_required", "end_date"),
        "stock reports require quarter ends, exactly one for market screens": ("period_end_required", "end_date"),
        "invalid single-period financial screen": ("invalid_screen", "screen"),
    }
    if message in constraints:
        code, field = constraints[message]
        return {"code": code, "field": field}
    return message


def _market_research_read(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=_research_error_detail(error)) from error
    except (
        MarketReadinessPersistenceError,
        MarketDataPersistenceError,
        SecurityMasterPersistenceError,
        IndexIndicatorPersistenceError,
    ) as error:
        raise HTTPException(status_code=503, detail="market research data is unavailable") from error


def _closed_market_research_payload(payload: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail="market research request contains unsupported fields")
    return payload


@app.post("/v1/data/research/valuation")
def research_valuation(payload: dict[str, Any]) -> dict[str, object]:
    """Read exact-session valuation evidence already persisted by the Data Plane."""

    request = _closed_market_research_payload(payload, {"symbols", "trade_date", "fields"})
    return _market_research_read(lambda: market_readiness_store.research_valuation(
        symbols=request.get("symbols"),
        trade_date=request.get("trade_date"),
        fields=request.get("fields"),
    ))


@app.post("/v1/data/research/daily")
def research_daily(payload: dict[str, Any]) -> dict[str, object]:
    """Read durable daily bars; Agent research never triggers a Provider call."""

    request = _closed_market_research_payload(
        payload, {"ts_code", "trade_date", "start_date", "end_date"},
    )
    normalized = DailyRequest(
        ts_code=request.get("ts_code"), trade_date=request.get("trade_date"),
        start_date=request.get("start_date"), end_date=request.get("end_date"),
    )
    return _market_research_read(lambda: market_data_store.research_daily(normalized))


@app.get("/v1/data/research/session-context")
def research_market_session_context(request: Request) -> dict[str, object]:
    """Read verified exchange-session and durable market-data cutoff facts."""
    acp = _acp_market_read_identity(request)
    if acp is not None:
        scope, identity, observation_id = acp
        _agent_call(lambda: agent_store.require_acp_market_read_authorization(
            mcp_request_id=observation_id, trusted_scope=scope,
            trusted_identity=identity, tool_name="byq_market_session_context"))
    return _market_research_read(market_automation_store.market_session_context)


@app.post("/v1/data/research/index-daily")
def research_index_daily(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Read an authorized page of durable index history and its coverage evidence."""
    scope = _acp_private_scope(request)
    observation = request.headers.get("x-byq-acp-observation-id", "")
    if re.fullmatch(r"[0-9a-f]{32}", observation) is None:
        raise HTTPException(status_code=403, detail="exact index history tool observation required")
    _closed_market_research_payload(payload, {"symbols", "start_date", "end_date", "offset", "limit", "data_version", "fields"})

    def read(sealed: bool):
        valuation = "fields" in payload
        scope_args = (payload.get("symbols"), payload.get("start_date"), payload.get("end_date"))
        if valuation:
            requirement = build_index_valuation_requirement(*scope_args, payload["fields"])
        else:
            requirement = build_index_history_requirement(*scope_args)
        if not sealed:
            local = datetime.now(ZoneInfo("Asia/Shanghai"))
            if valuation:
                _require_recent_index_valuation(requirement, local)
            if _index_publication_pending(str(requirement["end_date"]), local, allow_closed_session=valuation):
                return {**_unpublished_index_read(requirement), "rows": [], "total": 0, "has_more": False}
        query = (market_readiness_store.index_indicators.history_query if valuation
                 else market_readiness_store.index_history_query)
        return query(
            requirement, offset=payload.get("offset", 0), limit=payload.get("limit", INDEX_PAGE_DEFAULT),
            data_version=payload.get("data_version"),
        )

    def operation():
        return research_data_continuation_store.read_index_history(scope, observation, payload,
            lambda sealed: _market_research_read(lambda: read(sealed)))

    try:
        return _data_demand_call(operation)
    except AgentUnauthorized as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


@app.post("/v1/data/research/industry-comparison")
def research_industry_comparison(payload: dict[str, Any], request: Request) -> dict[str, object]:
    scope = _acp_private_scope(request)
    observation = request.headers.get("x-byq-acp-observation-id", "")
    if re.fullmatch(r"[0-9a-f]{32}", observation) is None:
        raise HTTPException(status_code=403, detail="exact industry comparison observation required")
    mode = payload.get("mode", "comparison")
    if mode == "breadth":
        _closed_market_research_payload(payload, {
            "mode", "start_date", "end_date", "data_version", "industry_code", "offset", "limit",
        })
    elif mode == "comparison":
        _closed_market_research_payload(payload, {"start_date", "end_date", "fields", "data_version"})
    else:
        raise HTTPException(status_code=422, detail="invalid SW2021 comparison mode")

    def read(sealed):
        requirement = industry_preparation_requirement({
            "scope_kind": BREADTH_REPAIR_KIND if mode == "breadth" else INDUSTRY_REPAIR_KIND,
            "start_date": payload.get("start_date"), "end_date": payload.get("end_date"),
        })
        if not sealed and _index_publication_pending(requirement["end_date"], datetime.now(ZoneInfo("Asia/Shanghai"))):
            return _unpublished_index_read(requirement)
        if mode == "breadth":
            return _market_research_read(lambda: industry_market_data_store.read_breadth(
                requirement["start_date"], requirement["end_date"], industry_code=payload.get("industry_code"),
                offset=payload.get("offset"), limit=payload.get("limit"), data_version=payload.get("data_version"),
            ))
        return industry_market_data_store.read_comparison(
            requirement["start_date"], requirement["end_date"], payload.get("fields"),
            data_version=payload.get("data_version"),
        )

    return _data_demand_call(lambda: research_data_continuation_store.read_index_history(
        scope, observation, payload, read, foreground_tool="byq_market_industry_comparison",
    ))


@app.post("/v1/data/research/series")
def research_series(payload: dict[str, Any], request: Request) -> dict[str, object]:
    scope = _acp_private_scope(request)
    observation = request.headers.get("x-byq-acp-observation-id", "")
    acp = _acp_market_read_identity(request)
    if acp is None or not re.fullmatch(r"[0-9a-f]{32}", observation):
        raise HTTPException(status_code=403, detail="exact series authorization required")
    _agent_call(lambda: agent_store.require_acp_market_read_authorization(
        mcp_request_id=observation, trusted_scope=scope, trusted_identity=acp[1],
        tool_name=SERIES_TOOL, fund_symbol=payload.get("symbol")))
    _closed_market_research_payload(payload, {"symbol", "endpoint", "start_date", "end_date", "data_version", "offset", "screen", "as_of_date", "compare_version",
                                                 "metric","compare_metric","include_baseline"})
    if payload.get("endpoint") != "macro_local" and {"metric","compare_metric","include_baseline"} & payload.keys():
        raise HTTPException(status_code=422,detail="metric options require local series")
    version = payload.get("data_version")
    if version is not None and (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)):
        raise HTTPException(status_code=422, detail="invalid series version")

    def read(sealed):
        if payload.get("endpoint") == "macro_local":
            if sealed:
                raise ValueError("local catalog unavailable in sealed continuation")
            result = local_series(data_center, payload)
        else:
            if "as_of_date" in payload:
                raise ValueError("only official macro history supports release cutoffs")
            result = history()
        return attach_calculations(calculation_store, data_center, data_center,
                                   scope, observation, payload, result, sealed)

    def history():
        _, requirement = series_scope({"symbols": [payload.get("symbol")], "fields": [payload.get("endpoint")],
                                       "start_date": payload.get("start_date"), "end_date": payload.get("end_date")})
        return data_center.history(requirement, version, payload.get("offset", 0), payload.get("screen"))

    return _data_demand_call(lambda: research_data_continuation_store.read_index_history(
        scope, observation, payload, lambda sealed: _market_research_read(lambda: read(sealed)), foreground_tool=SERIES_TOOL,
    ))


@app.post("/v1/data/research/macro-releases")
def research_macro_releases(payload: dict[str, Any], request: Request) -> dict[str, object]:
    scope = _acp_private_scope(request)
    observation = request.headers.get("x-byq-acp-observation-id", "")
    if re.fullmatch(r"[0-9a-f]{32}", observation) is None:
        raise HTTPException(status_code=403, detail="exact macro release observation required")
    _closed_market_research_payload(payload, {"as_of_date", "data_version"})
    version = payload.get("data_version")
    if version is not None and (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)):
        raise HTTPException(status_code=422, detail="data_version must be a SHA-256 digest")
    return _data_demand_call(lambda: research_data_continuation_store.read_index_history(
        scope, observation, payload,
        lambda _sealed: _market_research_read(lambda: macro_release_store.read(
            payload.get("as_of_date"), data_version=version,
        )), foreground_tool=MACRO_TOOL,
    ))


@app.post("/v1/data/research/fund")
def research_fund(payload: dict[str, Any], request: Request) -> dict[str, object]:
    scope = _acp_private_scope(request)
    observation = request.headers.get("x-byq-acp-observation-id", "")
    if re.fullmatch(r"[0-9a-f]{32}", observation) is None:
        raise HTTPException(status_code=403, detail="exact fund research observation required")
    acp = _acp_market_read_identity(request)
    if acp is None:
        raise HTTPException(status_code=403, detail="fund authorization required")
    _agent_call(lambda: agent_store.require_acp_market_read_authorization(
        mcp_request_id=observation, trusted_scope=scope, trusted_identity=acp[1],
        tool_name="byq_market_fund_research", fund_symbol=payload.get("symbol")))
    _closed_market_research_payload(payload, {
        "scope_kind", "symbol", "start_date", "end_date", "as_of_date", "nav_basis", "data_version",
    })

    def read(sealed):
        request_scope = {
            key: payload.get(key) for key in ("scope_kind", "symbol", "start_date", "end_date")
        }
        if request_scope["scope_kind"] in FUND_EVENT_KINDS:
            if "nav_basis" in payload:
                raise ValueError("fund event research does not accept a NAV basis")
            return fund_event_research_store.read(
                fund_event_preparation_requirement(request_scope), calendar=industry_market_data_store,
                as_of_date=payload.get("as_of_date"), data_version=payload.get("data_version"),
            )
        result = fund_research_store.read(
            fund_preparation_requirement(request_scope), calendar=industry_market_data_store,
            as_of_date=payload.get("as_of_date"),
            nav_basis=payload.get("nav_basis"), data_version=payload.get("data_version"),
        )
        if sealed and request_scope["scope_kind"] == FUND_NAV_KIND and isinstance(result.get("rows"), list):
            result["rows"] = [{key: row[key] for key in ("nav_date", "ann_date", "unit_nav", "value")}
                              for row in result["rows"]]
        return result

    return _data_demand_call(lambda: research_data_continuation_store.read_index_history(
        scope, observation, payload, lambda sealed: _market_research_read(lambda: read(sealed)),
        foreground_tool="byq_market_fund_research",
    ))


@app.post("/v1/data/research/fundamentals")
def research_fundamentals(payload: dict[str, Any]) -> dict[str, object]:
    """Read announcement-visible fundamentals already persisted by the Data Plane."""

    request = _closed_market_research_payload(payload, {"symbols", "as_of_date", "fields"})
    return _market_research_read(lambda: market_readiness_store.research_fundamentals(
        symbols=request.get("symbols"),
        as_of_date=request.get("as_of_date"),
        fields=request.get("fields"),
    ))


def _require_data_admin(request: Request) -> tuple[str, str]:
    actor = request.headers.get("x-byq-actor-principal", "").strip()
    role = request.headers.get("x-byq-actor-role", "").strip()
    if role != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    if not actor:
        raise HTTPException(status_code=401, detail="actor principal is required")
    return actor, role


def _data_sync_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (DataSyncNotFound, SecurityMasterNotFound, PaperTradingNotFound, PaperTradingForbidden) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (DataSyncConflict, SecurityMasterConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (DataSyncPersistenceError, SecurityMasterPersistenceError, CredentialUnavailable, CredentialPersistenceError) as error:
        raise HTTPException(status_code=503, detail="data synchronization is unavailable") from error


def _data_demand_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=_research_error_detail(error)) from error
    except DataDemandForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except DataDemandNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ResearchSyncAdmissionBlocked as error:
        raise HTTPException(status_code=409, detail={"code": error.code, "message": str(error)}) from error
    except (DataDemandConflict, MarketAutomationConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (DataDemandPersistenceError, SQLAlchemyError) as error:
        raise HTTPException(status_code=503, detail="data demand is unavailable") from error


def _market_automation_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except MarketAutomationNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except MarketAutomationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except MarketAutomationPersistenceError as error:
        raise HTTPException(status_code=503, detail="market synchronization automation is unavailable") from error


def _resolved_daily_sync_payload(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("sync job request must be an object")
    selection = payload.get("selection") or {"type": "explicit"}
    if not isinstance(selection, dict):
        raise ValueError("selection must be an object")
    selection_type = selection.get("type", "explicit")
    result = dict(payload)
    if selection_type == "explicit":
        if set(selection) != {"type"}:
            raise ValueError("explicit selection has unknown fields")
        result["selection"] = {"type": "explicit"}
    elif selection_type == "selected":
        if set(selection) - {"type", "snapshot_id"}:
            raise ValueError("selected security selection has unknown fields")
        symbols, evidence = security_master_store.resolve_selected_symbols(
            payload.get("symbols"), snapshot_id=selection.get("snapshot_id"),
        )
        result["symbols"] = symbols
        result["selection"] = evidence
    elif selection_type == "security_master":
        if set(selection) - {"type", "statuses", "exchanges", "query"}:
            raise ValueError("security-master selection has unknown fields")
        statuses = selection.get("statuses", ["L"])
        exchanges = selection.get("exchanges", [])
        if not isinstance(statuses, list) or not isinstance(exchanges, list):
            raise ValueError("security-master statuses and exchanges must be lists")
        symbols, evidence = security_master_store.resolve_symbols(
            statuses=tuple(str(item) for item in statuses),
            exchanges=tuple(str(item) for item in exchanges),
            query=str(selection.get("query") or ""),
        )
        result["symbols"] = symbols
        result["selection"] = evidence
    elif selection_type == "stock_pool":
        if set(selection) != {"type", "snapshot_id"}:
            raise ValueError("stock-pool selection must name exactly one snapshot_id")
        context = _required_agent_context(request)
        snapshot = paper_store.get_pool_snapshot(
            selection.get("snapshot_id"), trusted_owner=context["owner_principal"],
        )
        symbols = sorted(str(item["symbol"]) for item in snapshot.get("members", []))
        if not symbols:
            raise ValueError("stock-pool snapshot has no members")
        result["symbols"] = symbols
        result["selection"] = {
            "type": "stock_pool",
            "pool_id": snapshot["pool_id"],
            "snapshot_id": snapshot["snapshot_id"],
            "membership_fingerprint": snapshot["membership_fingerprint"],
        }
    else:
        raise ValueError("selection.type is invalid")
    return result


def _security_master_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SecurityMasterNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except SecurityMasterConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SecurityMasterPersistenceError as error:
        raise HTTPException(status_code=503, detail="security master is unavailable") from error


def _source_credentials(actor: str, role: str) -> list[dict[str, object]]:
    return [
        item
        for item in credential_store.list_credentials(actor, actor_role=role)
        if item.get("purpose") == "tushare_token" and item.get("provider") == "tushare"
    ]


@app.post("/v1/data-center/capabilities/catalog")
def data_center_catalog(payload: dict[str, Any], request: Request) -> dict[str, object]:
    from .local_catalog import LocalCatalogVersionError, query_catalog, validate_catalog

    acp = _acp_market_read_identity(request)
    if acp is None:
        raise HTTPException(status_code=401, detail="trusted ACP catalog request required")
    scope, identity, observation_id = acp
    if set(payload) != {"catalog"}:
        raise HTTPException(status_code=422, detail="exact catalog request required")
    try:
        validate_catalog(payload["catalog"])
        _agent_call(lambda: agent_store.require_acp_market_read_authorization(
            mcp_request_id=observation_id, trusted_scope=scope, trusted_identity=identity,
            tool_name="byq_market_data_capabilities", catalog_arguments=payload))
        with agent_store.engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            with connection.begin():
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                return query_catalog(connection, payload["catalog"])
    except LocalCatalogVersionError as error:
        raise HTTPException(status_code=409, detail="catalog changed, restart pagination") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail="invalid catalog request") from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="catalog unavailable") from error


@app.get("/v1/data-center/capabilities")
def data_center_capabilities(request: Request) -> dict[str, object]:
    if not request.headers.get("x-byq-actor-principal", "").strip():
        raise HTTPException(status_code=401, detail="actor principal is required")
    acp = _acp_market_read_identity(request)
    if acp is not None:
        scope, identity, observation_id = acp
        _agent_call(lambda: agent_store.require_acp_market_read_authorization(
            mcp_request_id=observation_id, trusted_scope=scope,
            trusted_identity=identity, tool_name="byq_market_data_capabilities"))
    try:
        with market_readiness_store._transaction() as connection:
            return market_data_capabilities(connection, cipher_ready=credential_store.cipher.configured)
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="market data capabilities are unavailable") from error


@app.get("/v1/data-center/status")
def data_center_status(request: Request, view: str = "full") -> dict[str, object]:
    actor = request.headers.get("x-byq-actor-principal", "").strip()
    role = request.headers.get("x-byq-actor-role", "user").strip()
    if not actor:
        raise HTTPException(status_code=401, detail="actor principal is required")
    if view not in {"summary", "full"}:
        raise HTTPException(status_code=422, detail="data-center view is invalid")
    include_activity = view == "full"
    credentials = _source_credentials(actor, role) if role == "admin" else []
    active = [item for item in credentials if item.get("status") == "active"]
    jobs = data_sync_store.list_jobs(limit=50) if role == "admin" and include_activity else []
    security_jobs = security_master_store.list_sync_jobs(limit=20) if role == "admin" and include_activity else []
    security_master = security_master_store.catalogue_status()
    coverage = data_sync_store.coverage_audit(limit=100)
    environment_configured = bool(os.environ.get("TUSHARE_TOKEN", "").strip())
    demands = data_demand_store.refresh_recent(
        readiness_store=market_readiness_store, automation_store=market_automation_store, limit=50,
    ) if role == "admin" and include_activity else []
    ml_runs = ml_training_store.list_recent(limit=50) if role == "admin" and include_activity else []

    data_tasks: list[dict[str, object]] = []
    for demand in demands:
        progress = dict(demand.get("progress") or {})
        data_tasks.append({
            "schema_version": "data-task.v1", "task_id": demand["demand_id"],
            "kind": "data_demand", "purpose": demand["purpose"], "title": "按需准备研究数据",
            "status": demand["status"], "stage": progress.get("stage", "queued"),
            "progress": task_progress(int(progress.get("completed_units") or 0),
                                      int(progress.get("total_units") or 0),
                                      fallback=int(progress.get("percent") or 0),
                                      unit=str(progress.get("unit") or "symbol_session_cells")),
            "rows": 0, "safe_error": demand["notification"] if demand["status"] in {"failed", "partial"} else None,
            "reference": {"kind": "data_demand", "id": demand["demand_id"]},
            "created_at": demand["created_at"], "updated_at": demand["updated_at"],
        })
    for job in jobs:
        total = int(job.get("symbol_count") or 0)
        completed = round(total * int(job.get("progress") or 0) / 100)
        data_tasks.append({
            "schema_version": "data-task.v1", "task_id": job["job_id"], "kind": "manual_sync",
            "purpose": "market_data", "title": "行情同步", "status": job["status"],
            "stage": "finished" if job["status"] in {"completed", "failed"} else "synchronizing",
            "progress": task_progress(completed, total, fallback=int(job.get("progress") or 0), unit="symbols"),
            "rows": int(job.get("rows_inserted") or 0), "safe_error": job.get("error_message"),
            "reference": {"kind": "data_sync_job", "id": job["job_id"]},
            "created_at": job["created_at"], "updated_at": job["updated_at"],
        })
    for job in security_jobs:
        received = int(job.get("records_received") or 0)
        completed_records = received if job["status"] == "completed" else int(job.get("records_imported") or 0)
        data_tasks.append({
            "schema_version": "data-task.v1", "task_id": job["job_id"], "kind": "security_master",
            "purpose": "catalogue", "title": "股票基本资料同步", "status": job["status"],
            "stage": "finished" if job["status"] in {"completed", "failed"} else "synchronizing",
            "progress": task_progress(completed_records, received,
                                      fallback=int(job.get("progress") or 0), unit="records"),
            "rows": int(job.get("records_imported") or 0), "safe_error": job.get("error_message"),
            "reference": {"kind": "security_master_sync_job", "id": job["job_id"]},
            "created_at": job["created_at"], "updated_at": job["updated_at"],
        })
    for run in ml_runs:
        readiness = dict(run.get("readiness") or {})
        total = int(readiness.get("required_cell_count") or 0)
        completed = max(0, total - int(readiness.get("missing_count") or 0))
        stage = "preparing_data" if run["status"] == "waiting_for_data" else "training" if run["status"] in {"queued", "running"} else "finished"
        data_tasks.append({
            "schema_version": "data-task.v1", "task_id": run["training_run_id"], "kind": "ml_preparation",
            "purpose": "machine_learning", "title": "机器学习数据准备与训练", "status": run["status"],
            "stage": stage, "progress": task_progress(completed, total, fallback=100 if run["status"] == "completed" else 0,
                                                        unit="symbol_session_cells"),
            "rows": 0, "safe_error": run.get("error_detail"),
            "reference": {"kind": "ml_training_run", "id": run["training_run_id"]},
            "created_at": run["created_at"], "updated_at": run["updated_at"],
        })
    data_tasks.sort(key=lambda item: (str(item.get("updated_at")), str(item["task_id"])), reverse=True)
    automation = market_automation_store.status()
    if not include_activity:
        automation = {**automation, "jobs": [], "run_requests": [], "index_catalog_sync_runs": []}
    return {
        "schema_version": "data-center.v3",
        "provider": "tushare",
        "provider_budget": provider_budget(active, admin=role == "admin"),
        "legacy_providers": [],
        "source": {
            "configured": len(active) == 1 or (not active and environment_configured),
            "effective_source": "credential_store" if len(active) == 1 else "ambiguous" if len(active) > 1 else "environment" if environment_configured else "none",
            "credentials": credentials,
            "encryption": credential_store.encryption_status(),
            "secrets_exposed": False,
            "can_manage": role == "admin",
        },
        "jobs": jobs,
        "data_demands": demands,
        "data_tasks": data_tasks[:100],
        "security_master_jobs": security_jobs,
        "security_master": security_master,
        "coverage": coverage,
        "automation": automation,
        "index_catalog": stock_pool_producer_store.list_index_catalog(limit=100),
        "migration": "ready" if coverage["row_count"] else "not_started",
        "quality": coverage["quality"],
    }


def _require_research_sync_group(request: Request, group: str) -> dict[str, str]:
    _require_gateway_service_bearer(request)
    context = _required_agent_context(request, include_workspace=True)
    tenancy = workspace_tenancy_store.resolve_context(context["owner_principal"], context["workspace_id"])
    user = _user_call(lambda: user_store.get_user(tenancy["owner_user_id"]))
    if user.get("status") != "active" or group not in research_sync_groups(user):
        raise HTTPException(status_code=403, detail="research sync group is required")
    return context


@app.get("/v1/data-center/research-sync-controls")
def read_research_sync_controls(request: Request):
    _require_research_sync_group(request, "operations")
    return _market_automation_call(market_automation_store.research_sync_controls)


@app.put("/v1/data-center/research-sync-controls/{capability}")
def write_research_sync_controls(capability: str, payload: dict[str, Any], request: Request):
    context = _require_research_sync_group(request, "operations")
    return _market_automation_call(lambda: {"control": market_automation_store.set_research_sync_control(
        capability, payload, actor=context["owner_principal"],
    )})


@app.post("/v1/data-center/research-sync-requests/{sync_id}/stop")
def stop_research_sync(sync_id: str, payload: dict[str, Any], request: Request):
    context = _require_research_sync_group(request, "operations")
    return _market_automation_call(lambda: market_automation_store.stop_research_sync(
        sync_id, payload, actor=context["owner_principal"],
    ))


@app.get("/v1/data-center/research-sync-requests")
def list_research_sync_requests(request: Request, view: Literal["personal", "operations"] = "personal"):
    context = _require_research_sync_group(request, "operations" if view == "operations" else "research")
    return _data_demand_call(lambda: {"requests": data_demand_store.list_research_sync_requests(
        personal_context=context if view == "personal" else None,
        continuation_status=research_data_continuation_store.status_for_demand,
    )})


def _fund_catalog_actor(request: Request) -> str:
    _require_gateway_service_bearer(request)
    actor = request.headers.get("x-byq-actor-principal", "").strip()
    if not actor:
        raise HTTPException(status_code=401, detail="actor principal is required")
    return actor


def _fund_catalog_call(operation):
    try:
        return operation()
    except FundCatalogNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except FundCatalogConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (ProviderError, SQLAlchemyError) as error:
        raise HTTPException(status_code=503, detail={"code": catalog_error(error)}) from error


@app.get("/v1/data/lifecycle-quality")
def lifecycle_quality(request: Request, dataset: Literal["stocks", "indices", "listed", "otc", "industries"],
                      q: str = Query("", max_length=64), severity: Literal["", "review", "conflict"] = "",
                      offset: int = Query(0, ge=0, le=1000000),
                      version: str | None = Query(None, pattern="^[0-9a-f]{64}$")):
    from .lifecycle_quality import QualityVersionChanged, report

    _fund_catalog_actor(request)
    try:
        with fund_catalog_store._transaction() as connection:
            return report(connection, dataset, q, severity, offset, version)
    except QualityVersionChanged as error:
        raise HTTPException(status_code=409, detail="quality snapshot changed") from error
    except (ValueError, KeyError, SQLAlchemyError) as error:
        raise HTTPException(status_code=503, detail="quality evidence unavailable") from error


@app.get("/v1/data/macro")
def macro_overview(request: Request):
    _fund_catalog_actor(request)
    data = data_center.overview()
    data["schedule"] = schedule_store.current()
    data["task"] = calculation_store._fetch_one("""SELECT task_id, started_at, finished_at,
        CASE WHEN status='running' AND started_at < now()-interval '30 minutes' THEN 'interrupted'
             ELSE status END AS status FROM macro_update_tasks ORDER BY started_at DESC LIMIT 1""")
    return data


@app.get("/v1/data/macro/history")
def macro_history(request: Request, endpoint: str, start: str | None = None, end: str | None = None,
                  data_version: str | None = None, as_of_date: str | None = None,
                  metric: str | None = None, include_baseline: bool | None = None,
                  offset: int = Query(0, ge=0)):
    _fund_catalog_actor(request)
    if offset and not data_version:
        raise HTTPException(status_code=422, detail="macro pagination requires a version")
    return _market_research_read(lambda: data_center.read(endpoint, start=start, end=end, metric=metric, include_baseline=include_baseline,
        data_version=data_version, as_of_date=as_of_date, offset=offset, limit=40))


@app.post("/v1/data/macro/schedule")
def configure_macro_schedule(payload: dict[str, Any], request: Request):
    _require_gateway_service_bearer(request)
    actor, _ = _require_data_admin(request)
    return _market_research_read(lambda: schedule_store.configure(actor, payload))


def _run_macro_sync(task_id, actor, full):
    status = "failed"
    try:
        provider, _ = _resolved_tushare_provider()
        status = macro_database.sync(provider, actor=actor, full=full)["status"]
    except Exception as exc:
        logging.warning("macro refresh failed (%s)", type(exc).__name__)
    finally:
        calculation_store._execute("""UPDATE macro_update_tasks SET status=:status,finished_at=now()
            WHERE task_id=:id AND status='running'""", {"id": task_id, "status": status})
    return status


@app.post("/v1/data/macro/sync", status_code=202)
def macro_sync(payload: dict[str, Any], request: Request, background_tasks: BackgroundTasks):
    from .db import execute, fetch_one
    _require_gateway_service_bearer(request)
    actor, _ = _require_data_admin(request)
    if payload not in ({"mode": "incremental"}, {"mode": "full"}):
        raise HTTPException(status_code=422, detail="invalid macro sync mode")
    task_id = secrets.token_hex(16)
    with calculation_store._transaction() as conn:
        execute(conn, "SELECT pg_advisory_xact_lock(14820261226)")
        if fetch_one(conn, """SELECT task_id FROM macro_update_tasks
                WHERE status='running' AND started_at >= now()-interval '30 minutes'"""):
            raise HTTPException(status_code=409, detail="macro sync in progress")
        execute(conn, """UPDATE macro_update_tasks SET status='interrupted',finished_at=now()
                          WHERE status='running'""")
        execute(conn, """INSERT INTO macro_update_tasks(task_id,actor,status)
            VALUES (:id,:actor,'running')""", {"id": task_id, "actor": actor})
    background_tasks.add_task(_run_macro_sync, task_id, actor, payload["mode"] == "full")
    return {"task_id": task_id, "status": "running"}


@app.get("/v1/data/fund-catalog")
def list_fund_catalog(
    request: Request, q: str = "", market: str | None = None, status: str | None = None,
    category: str | None = None, limit: int = 50, offset: int = 0,
):
    _fund_catalog_actor(request)
    return _fund_catalog_call(lambda: fund_catalog_store.list(
        q=q, market=market, status=status, category=category, limit=limit, offset=offset))


@app.get("/v1/data/fund-catalog/sync")
def fund_catalog_sync_status(request: Request):
    _require_gateway_service_bearer(request)
    _require_data_admin(request)
    return _fund_catalog_call(fund_catalog_store.status)


@app.post("/v1/data/fund-catalog/sync", status_code=202)
def request_fund_catalog_sync(payload: dict[str, Any], request: Request):
    _require_gateway_service_bearer(request)
    actor, _ = _require_data_admin(request)
    if set(payload) != {"mode"}:
        raise HTTPException(status_code=422, detail="fund catalog sync requires an exact mode")
    return _fund_catalog_call(lambda: {"run": fund_catalog_store.enqueue(payload["mode"], actor=actor)})


@app.get("/v1/data/fund-catalog/{symbol}")
def get_fund_catalog_detail(symbol: str, request: Request):
    _fund_catalog_actor(request)
    detail = _fund_catalog_call(lambda: fund_catalog_store.detail(symbol))
    if symbol.endswith((".SH", ".SZ")) and detail["fund"]["status"] == "L":
        detail["tracking"] = data_center.tracking(symbol)
    return detail


@app.get("/v1/data/fund-catalog/{symbol}/managers")
def get_fund_catalog_managers(symbol: str, request: Request):
    _fund_catalog_actor(request)
    return _fund_catalog_call(lambda: fund_catalog_store.managers(symbol))


@app.post("/v1/data/fund-catalog/{symbol}/managers")
def refresh_fund_catalog_managers(symbol: str, request: Request):
    _require_gateway_service_bearer(request)
    _require_data_admin(request)
    return _fund_catalog_call(lambda: fund_catalog_store.refresh_managers(
        symbol, lambda: resolved_tushare_provider(credential_store)[0]))


@app.get("/v1/data-sync/automation")
def get_market_sync_automation(request: Request) -> dict[str, object]:
    _require_data_admin(request)
    return _market_automation_call(lambda: {"automation": market_automation_store.status()})


@app.put("/v1/data-sync/automation/config")
def update_market_sync_automation(payload: dict[str, Any], request: Request) -> dict[str, object]:
    actor, _role = _require_data_admin(request)
    return _market_automation_call(lambda: {
        "config": market_automation_store.update_config(payload, actor=actor),
    })


@app.post("/v1/data-sync/automation/run-now", status_code=202)
def run_market_sync_automation_now(payload: dict[str, Any], request: Request) -> dict[str, object]:
    actor, _role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        run_request, created = market_automation_store.request_run_now(payload, actor=actor)
        return {"run_request": run_request, "created": created}

    return _market_automation_call(operation)


@app.get("/v1/data-sync/automation/run-now/{request_id}")
def get_market_sync_automation_run(request_id: str, request: Request) -> dict[str, object]:
    _require_data_admin(request)
    return _market_automation_call(lambda: {
        "run_request": market_automation_store.get_run_request(request_id),
    })


@app.post("/v1/data-sources/tushare/credentials", status_code=201)
def create_tushare_credential(payload: dict[str, Any], request: Request) -> dict[str, object]:
    actor, role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        credential_store.assert_tushare_create_allowed(payload.get("idempotency_key"))
        return {"credential": credential_store.create_credential(
            actor,
            {**payload, "purpose": "tushare_token", "provider": "tushare", "scope": "system"},
            actor=actor,
            actor_role=role,
        )}

    return _credential_call(operation)


@app.put("/v1/data-sources/tushare/credentials/{credential_id}")
def update_tushare_credential(
    credential_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    actor, role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        existing = credential_store.get_credential(credential_id, owner=actor, actor_role=role)
        if existing.get("purpose") != "tushare_token" or existing.get("provider") != "tushare":
            raise CredentialNotFound("Tushare credential not found")
        return {"credential": credential_store.update_credential(
            credential_id, actor, payload, actor=actor, actor_role=role,
        )}

    return _credential_call(operation)


@app.post("/v1/data-sources/tushare/credentials/{credential_id}/revoke")
def revoke_tushare_credential(
    credential_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    actor, role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        existing = credential_store.get_credential(credential_id, owner=actor, actor_role=role)
        if existing.get("purpose") != "tushare_token" or existing.get("provider") != "tushare":
            raise CredentialNotFound("Tushare credential not found")
        return {"credential": credential_store.revoke_credential(
            credential_id, actor, actor=actor,
            expected_version=payload.get("expected_version"),
            request_id=payload.get("request_id"), actor_role=role,
        )}

    return _credential_call(operation)


@app.post("/v1/data-sources/tushare/test")
def test_tushare_connection(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_data_admin(request)
    allowed = {"symbol", "trade_date"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise HTTPException(status_code=422, detail=f"connection test has unknown fields: {', '.join(unknown)}")
    try:
        provider, metadata = _resolved_tushare_provider(source="connection_test")
        check = DailyRequest(
            ts_code=str(payload.get("symbol", "000001.SZ")),
            trade_date=str(payload.get("trade_date", "20240102")),
        ).normalized()
        started = time.monotonic()
        result = provider.fetch_daily(check)
        latency_ms = round((time.monotonic() - started) * 1000)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ProviderCredentialsMissing as error:
        raise HTTPException(status_code=409, detail="Tushare credentials are not configured") from error
    except ProviderAuthorizationError as error:
        raise HTTPException(status_code=422, detail="Tushare rejected the configured credentials") from error
    except ProviderRateLimited as error:
        raise HTTPException(status_code=429, detail="Tushare request was rate limited") from error
    except ProviderError as error:
        raise HTTPException(status_code=502, detail="Tushare connection test failed") from error
    return {
        "test": {
            "status": "passed",
            "provider": "tushare",
            "endpoint": "daily",
            "credential_source": metadata["source"],
            "credential_id": metadata["credential_id"],
            "credential_version": metadata["version"],
            "row_count": len(result.bars),
            "latency_ms": latency_ms,
            "checked_at": result.provenance.retrieved_at,
        }
    }


@app.post("/v1/data-sync/jobs", status_code=201)
def create_data_sync_job(
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    actor, _role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        resolved_payload = _resolved_daily_sync_payload(payload, request)
        job, created = data_sync_store.create_job(resolved_payload, actor=actor)
        return {"job": job, "created": created}

    return _data_sync_call(operation)


_DEMAND_DECLARED_FIELDS = {"benchmark", "index_universe", "daily_basic", "fundamentals"}
_DEMAND_INDEX = re.compile(r"^\d{6}\.(?:SH|SZ)$")


def _ml_pool_market_scope(
    pool: dict[str, object], pool_snapshot: dict[str, object],
) -> tuple[dict[str, object], str]:
    """Derive immutable optional-data declarations from the frozen ML pool identity."""
    pool_type = str(pool.get("pool_type"))
    if pool_type == "index":
        provenance = pool_snapshot.get("provenance")
        index_symbol = provenance.get("index_symbol") if isinstance(provenance, dict) else None
        if not isinstance(index_symbol, str) or not index_symbol:
            raise ValueError("index stock pool has no canonical index identity")
        return {
            "index_universe": index_symbol,
            "benchmark": index_symbol,
        }, "point_in_time"
    if pool_type == "dynamic":
        raise ValueError("dynamic stock pool historical membership is not supported by Phase 72")
    return {}, "fixed_snapshot"


def _data_demand_requirements(payload: dict[str, Any], context: dict[str, str]) -> tuple[dict[str, object], list[dict[str, object]]]:
    if payload.get("scope_kind") == "index_snapshot":
        from .index_snapshot_demand import index_snapshot_requirement
        scope, requirement = index_snapshot_requirement(payload.get("index_symbol"), payload.get("requested_as_of"))
        return scope, [requirement]
    snapshot = paper_store.get_pool_snapshot(
        payload.get("stock_pool_snapshot_id"), trusted_owner=context["owner_principal"],
    )
    symbols = sorted(str(item["symbol"]) for item in snapshot.get("members", []))
    if not symbols:
        raise ValueError("stock-pool snapshot has no members")
    if len(symbols) > 500:
        raise ValueError("data demand stock-pool snapshot must not exceed 500 members")
    start_raw, end_raw = str(payload.get("start_date", "")), str(payload.get("end_date", ""))
    start_canonical, end_canonical = start_raw.replace("-", ""), end_raw.replace("-", "")
    DailyRequest(ts_code=symbols[0], start_date=start_canonical, end_date=end_canonical).normalized()
    start = datetime.strptime(start_canonical, "%Y%m%d")
    end = datetime.strptime(end_canonical, "%Y%m%d")
    if (end - start).days + 1 > 1_827:
        raise ValueError("data demand date range must not exceed five years")
    declared = payload.get("data_requirements") or {}
    if not isinstance(declared, dict) or set(declared) - _DEMAND_DECLARED_FIELDS:
        raise ValueError("data_requirements contains unsupported fields")
    for field in ("benchmark", "index_universe"):
        value = declared.get(field)
        if value is not None and (not isinstance(value, str) or _DEMAND_INDEX.fullmatch(value) is None):
            raise ValueError(f"data_requirements.{field} is invalid")
    for field in ("daily_basic", "fundamentals"):
        value = declared.get(field, [])
        if not isinstance(value, list) or len(value) > 12 or any(not isinstance(item, str) for item in value):
            raise ValueError(f"data_requirements.{field} is invalid")
        supported = DAILY_BASIC_FIELDS if field == "daily_basic" else FINANCIAL_INDICATOR_FIELDS
        if any(item not in supported for item in value):
            raise ValueError(f"data_requirements.{field} contains unsupported fields")
    latest = security_master_store.latest_snapshot()
    if latest is None:
        raise ValueError("security master must be synchronized before requesting data")
    requirements = partition_market_requirements(
        market_readiness_store, symbols=symbols, start=start, end=end,
        membership_fingerprint_value=membership_fingerprint(symbols),
        security_master_snapshot_id=str(latest["snapshot_id"]), declared=declared,
    )
    scope = {
        "stock_pool_snapshot_id": snapshot["snapshot_id"], "pool_id": snapshot["pool_id"],
        "membership_fingerprint": snapshot["membership_fingerprint"], "symbol_count": len(symbols),
        "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"),
        "partition_count": len(requirements), "datasets": list(requirements[0]["datasets"]),
        "declared": declared,
    }
    return scope, requirements


def _require_data_demand_admin(context: dict[str, str]) -> None:
    tenancy = workspace_tenancy_store.resolve_context(context["owner_principal"], context["workspace_id"])
    user = user_store.get_user(tenancy["owner_user_id"])
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="administrator-owned workspace required")


def _data_demand_response(demand: dict[str, object]) -> dict[str, object]:
    response: dict[str, object] = {"demand": demand}
    business_job = demand.get("job")
    if isinstance(business_job, dict):
        response["business_job"] = business_job
    return response


@app.post("/v1/agent/data-demands", status_code=202)
def create_agent_data_demand(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    scope_kind = payload.get("scope_kind")
    generic_capability = scope_kind == "capability"
    if scope_kind in ("conversation_research", "conversation_index_history", "conversation_index_valuation", "capability"):
        preparation_scope = (capability_preparation_scope(payload.get("capability_id"))
                             if generic_capability else scope_kind)
        if preparation_scope is None:
            raise HTTPException(status_code=422, detail="data capability is not registered for conversation preparation")
        series = preparation_scope == SERIES_KIND
        macro = preparation_scope == MACRO_KIND
        fund_event_scope = preparation_scope in FUND_EVENT_KINDS
        fund_scope = fund_event_scope or preparation_scope in FUND_RESEARCH_KINDS
        industry_scope = preparation_scope in INDUSTRY_REPAIR_KINDS
        index_scope = preparation_scope in {"conversation_index_history", "conversation_index_valuation"}
        index_valuation = preparation_scope == "conversation_index_valuation"
        scope_fields = {"symbols", "start_date", "end_date"}
        if macro:
            scope_fields = {"symbols", "as_of_date"}
        elif series or index_valuation or preparation_scope == INDUSTRY_REPAIR_KIND:
            scope_fields.add("fields")
        elif preparation_scope == BREADTH_REPAIR_KIND:
            scope_fields.add("industry_code")
        elif preparation_scope in FUND_EVENT_DISCLOSURES:
            scope_fields.add("as_of_date")
        elif not index_scope and not fund_scope:
            scope_fields.add("data_requirements")
        allowed_fields = {"scope_kind", "purpose", "idempotency_key", *scope_fields}
        if generic_capability:
            allowed_fields.add("capability_id")
        if (payload.get("purpose") != "research" or set(payload) - allowed_fields
                or not isinstance(payload.get("idempotency_key"), str)):
            raise HTTPException(status_code=422, detail="会话补数需要明确的标的和日期范围。")
        scope_payload = {key: value for key, value in payload.items() if key in scope_fields}

        def conversation_operation():
            scoped = data_demand_store.conversation_context(context)
            continuation = None
            on_submit = None
            if series or macro or index_scope or fund_scope or industry_scope or request.headers.get("x-byq-root-run-id"):
                source = _acp_private_scope(request)
                scoped = {**scoped, "preparation_root": source["root"]}
                observation_id = request.headers.get("x-byq-acp-observation-id")
                if (request.headers.get("x-byq-acp-origin") != "root"
                        or not isinstance(observation_id, str)
                        or re.fullmatch(r"[0-9a-f]{32}", observation_id) is None):
                    raise HTTPException(status_code=403, detail="root Agent data preparation proof required")
                arguments_sha256, _ = _canonical_acp_arguments(payload)

                def on_submit(connection, demand_id):
                    nonlocal continuation
                    continuation = research_data_continuation_store.watch(
                        connection, demand_id, source, observation_id, arguments_sha256,
                    )
                    if preparation_scope in FUND_RESEARCH_KINDS and not fund_event_scope:
                        from .fund_demand_refusal import require_no_fund_refusal
                        require_no_fund_refusal(connection, observation_id)

            if series or macro:
                projection, requirement = (series_scope if series else macro_scope)(scope_payload)
                state = market_readiness_store.assess(requirement, projection_scope=projection)["state"]
                if state in {"ready", "not_published", "empty"}:
                    result, created = {"request_id": None, "status": state, "scope": projection}, False
                else:
                    result, created = data_demand_store.submit_conversation_preparation(
                        context=scoped, scope=projection, requirement=requirement,
                        automation_store=market_automation_store, idempotency_key=payload["idempotency_key"],
                        on_submit=on_submit,
                    )
            elif fund_event_scope:
                result, created = _submit_conversation_fund_event_preparation(
                    scope_payload, scoped, kind=preparation_scope,
                    idempotency_key=payload["idempotency_key"], on_submit=on_submit,
                )
            elif fund_scope:
                result, created = _submit_conversation_fund_preparation(
                    scope_payload, scoped, kind=preparation_scope,
                    idempotency_key=payload["idempotency_key"], on_submit=on_submit,
                    on_refusal=lambda assessment: _record_fund_refusal(request, payload, source, observation_id, assessment),
                )
            elif industry_scope:
                result, created = _submit_conversation_industry_preparation(
                    scope_payload, scoped, kind=preparation_scope,
                    idempotency_key=payload["idempotency_key"], on_submit=on_submit,
                )
            elif index_scope:
                result, created = _submit_conversation_index_preparation(
                    scope_payload, scoped, idempotency_key=payload["idempotency_key"], on_submit=on_submit,
                    valuation=index_valuation,
                )
            else:
                result, created = _submit_conversation_research_preparation(
                    scope_payload, scoped, idempotency_key=payload["idempotency_key"], on_submit=on_submit,
                )
            if "demand_id" not in result:
                return {"preparation": result}
            response = {**_data_demand_response(result), "created": created}
            if continuation is not None:
                response["auto_continuation"] = continuation
            return response

        return _data_demand_call(conversation_operation)
    _require_data_demand_admin(context)

    def operation() -> dict[str, object]:
        demand, created = data_demand_store.submit(payload, context=context,
            planner=_data_demand_requirements, automation_store=market_automation_store)
        current = data_demand_store.refresh(
            demand["demand_id"], trusted_owner=context["owner_principal"],
            readiness_store=market_readiness_store, automation_store=market_automation_store,
            trusted_workspace=context["workspace_id"],
        )
        return {**_data_demand_response(current), "created": created}

    return _data_demand_call(operation)


@app.get("/v1/agent/data-demands/by-key/{idempotency_key}")
def reconcile_agent_data_demand(idempotency_key: str, request: Request):
    context = _required_agent_context(request, include_workspace=True)
    def operation():
        result = data_demand_store.reconcile_submission(idempotency_key,
            trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
            trusted_session=context["session_id"])
        demand = result.get("demand")
        if isinstance(demand, dict) and isinstance(demand.get("job"), dict):
            result["business_job"] = demand["job"]
        return result
    return _data_demand_call(operation)


@app.get("/v1/agent/data-demands/{demand_id}")
def get_agent_data_demand(demand_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _data_demand_call(lambda: _data_demand_response(data_demand_store.refresh(
        demand_id, trusted_owner=context["owner_principal"],
        readiness_store=market_readiness_store, automation_store=market_automation_store,
        trusted_workspace=context["workspace_id"], trusted_session=context["session_id"],
    )))


@app.post("/v1/agent/data-demands/{demand_id}/cancel")
def cancel_agent_data_demand(demand_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    _require_data_demand_admin(context)
    return _data_demand_call(lambda: _data_demand_response(data_demand_store.cancel(
        demand_id, trusted_owner=context["owner_principal"],
        trusted_workspace=context["workspace_id"],
    )))


@app.get("/v1/agent/data-demand-notifications")
def get_agent_data_demand_notifications(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        demands = data_demand_store.list_for_session(
            trusted_owner=context["owner_principal"], session_id=context["session_id"],
            trusted_workspace=context["workspace_id"],
        )
        refreshed = [data_demand_store.refresh(
            item["demand_id"], trusted_owner=context["owner_principal"],
            readiness_store=market_readiness_store, automation_store=market_automation_store,
            trusted_workspace=context["workspace_id"], trusted_session=context["session_id"],
        ) for item in demands]
        data_notifications = [
            {**item, "kind": "data_demand_progress"}
            for item in refreshed if item["status"] in {"ready", "partial", "failed"}
        ]
        ml_notifications = ml_training_store.list_agent_notifications(
            trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
            trusted_session=context["session_id"], trusted_trace=context["trace_id"],
        )
        return {"notifications": [*data_notifications, *ml_notifications]}

    return _data_demand_call(operation)


@app.get("/v1/agent/research-context")
def get_agent_research_context(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    if request.query_params:
        raise HTTPException(status_code=422, detail="research context does not accept scope parameters")
    return _research_call(lambda: research_store.get_agent_task_context(trusted_context=context))


@app.get("/v1/data-sync/jobs")
def list_data_sync_jobs(request: Request, limit: int = 50) -> dict[str, object]:
    _require_data_admin(request)
    return _data_sync_call(lambda: {"jobs": data_sync_store.list_jobs(limit=limit)})


@app.get("/v1/data-sync/jobs/{job_id}")
def get_data_sync_job(job_id: str, request: Request) -> dict[str, object]:
    _require_data_admin(request)
    return _data_sync_call(lambda: {"job": data_sync_store.get_job(job_id)})


@app.get("/v1/data-center/coverage")
def get_data_coverage(request: Request, limit: int = 100) -> dict[str, object]:
    if not request.headers.get("x-byq-actor-principal", "").strip():
        raise HTTPException(status_code=401, detail="actor principal is required")
    return _data_sync_call(lambda: {"coverage": data_sync_store.coverage_audit(limit=limit)})


_READINESS_DATASET_LABELS = {
    "trading_calendar": "交易日历", "security_lifecycle": "证券上市状态",
    "trading_status": "停复牌与交易状态", "stock_daily": "日线行情",
    "price_limits": "涨跌停价格", "adjustment_factors": "复权因子",
    "corporate_actions": "公司行动", "index_daily": "基准行情",
    "index_weights": "指数权重", "index_membership": "指数成分",
    "daily_basic": "估值数据", "financial_indicators": "财务指标",
}


@app.post("/v1/data-center/readiness")
def query_data_readiness(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Explain whether an explicit, bounded task can use durable market data."""

    if not request.headers.get("x-byq-actor-principal", "").strip():
        raise HTTPException(status_code=401, detail="actor principal is required")

    return _market_research_read(
        lambda: _assess_data_readiness(payload)["projection"]  # type: ignore[return-value]
    )


def _normalized_data_readiness_scope(
    payload: dict[str, Any], *, max_calendar_days: int | None = None,
    research_preparation: bool = False,
) -> dict[str, object]:
    """Normalize the shared Product readiness scope before assessment or repair."""

    allowed = {"symbols", "start_date", "end_date", "use_case", "data_requirements"}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError("readiness request contains unsupported fields")
    raw_symbols = payload.get("symbols")
    if not isinstance(raw_symbols, list) or not 1 <= len(raw_symbols) <= 20:
        raise ValueError("symbols must contain between 1 and 20 entries")
    symbols: list[str] = []
    for value in raw_symbols:
        if not isinstance(value, str):
            raise ValueError("symbols must contain stock codes as strings")
        normalized = DailyRequest(ts_code=value, trade_date="20000101").normalized().ts_code
        if normalized is not None and normalized not in symbols:
            symbols.append(normalized)
    if not symbols:
        raise ValueError("symbols must contain at least one valid stock code")

    use_case = str(payload.get("use_case", "research")).strip()
    if use_case not in {"research", "backtest"}:
        raise ValueError("use_case must be research or backtest")
    if research_preparation and use_case != "research":
        raise ValueError("research preparation only supports use_case=research")

    start_date = payload.get("start_date")
    end_date = payload.get("end_date")
    if not isinstance(start_date, str) or not isinstance(end_date, str):
        raise ValueError("start_date and end_date must be YYYYMMDD strings")
    normalized_range = DailyRequest(
        ts_code=symbols[0], start_date=start_date, end_date=end_date,
    ).normalized()
    start_date = str(normalized_range.start_date)
    end_date = str(normalized_range.end_date)
    if max_calendar_days is not None:
        inclusive_days = (
            datetime.strptime(end_date, "%Y%m%d") - datetime.strptime(start_date, "%Y%m%d")
        ).days + 1
        if inclusive_days > max_calendar_days:
            raise ValueError(f"date range must contain at most {max_calendar_days} calendar days")

    data_requirements = payload.get("data_requirements", {})
    if not isinstance(data_requirements, dict):
        raise ValueError("data_requirements must be an object")
    if research_preparation:
        unsupported = set(data_requirements) - {"daily_basic", "fundamentals"}
        if unsupported:
            raise ValueError("research preparation only supports daily_basic and fundamentals")
        field_allowlists = {
            "daily_basic": set(DAILY_BASIC_FIELDS[2:]),
            "fundamentals": set(FINANCIAL_INDICATOR_FIELDS[3:-1]),
        }
        for dataset, fields in data_requirements.items():
            if (not isinstance(fields, list) or not fields or len(fields) > 12
                    or any(not isinstance(field, str) for field in fields)):
                raise ValueError(f"data_requirements.{dataset} must contain 1 to 12 fields")
            if any(field not in field_allowlists[dataset] for field in fields):
                raise ValueError(f"data_requirements.{dataset} contains an unsupported field")
            data_requirements[dataset] = sorted(set(fields))

    return {
        "symbols": symbols,
        "start_date": start_date,
        "end_date": end_date,
        "use_case": use_case,
        "data_requirements": data_requirements,
    }


def _assess_data_readiness(
    payload: dict[str, Any], *, max_calendar_days: int | None = None,
    research_preparation: bool = False,
    sort_symbols: bool = False,
) -> dict[str, object]:
    scope = _normalized_data_readiness_scope(
        payload, max_calendar_days=max_calendar_days,
        research_preparation=research_preparation,
    )
    symbols = sorted(scope["symbols"]) if sort_symbols else list(scope["symbols"])
    scope["symbols"] = symbols
    latest = security_master_store.latest_snapshot()
    if latest is None:
        raise ValueError("security master must be synchronized before checking readiness")
    requirement = market_readiness_store.requirement(
        symbols=symbols, start_date=str(scope["start_date"]), end_date=str(scope["end_date"]),
        membership_fingerprint=membership_fingerprint(symbols),
        security_master_snapshot_id=str(latest["snapshot_id"]),
        data_requirements=dict(scope["data_requirements"]),
    )
    assessment = market_readiness_store.assess(requirement)
    grouped: dict[str, int] = {}
    public_issues: list[dict[str, object]] = []
    missing = assessment.get("missing", [])
    for item in missing if isinstance(missing, list) else []:
        if not isinstance(item, dict):
            continue
        dataset = str(item.get("dataset", "unknown"))
        grouped[dataset] = grouped.get(dataset, 0) + 1
        if len(public_issues) < 50:
            public_issues.append({
                "symbol": item.get("symbol"), "trade_date": item.get("trade_date"),
                "label": f"缺少{_READINESS_DATASET_LABELS.get(dataset, '必要数据')}",
                "impact": "当前范围不能完整用于回测" if scope["use_case"] == "backtest" else "当前范围的研究结论可能不完整",
                "recommended_action": "前往数据同步补齐该范围",
            })
    state = str(assessment.get("state", "missing"))
    missing_count = int(assessment.get("missing_count") or 0)
    required_count = int(assessment.get("required_cell_count") or 0)
    projection = {
        "schema_version": "data-readiness-product.v1",
        "verdict": "usable" if state == "ready" else "limited" if state == "partial" else "unavailable",
        "scope": {
            "selection_type": "explicit", "symbol_count": len(symbols), "symbols": symbols,
            "start_date": str(scope["start_date"]), "end_date": str(scope["end_date"]),
            "use_case": scope["use_case"],
        },
        "summary": {
            "required_sessions": int(assessment.get("required_session_count") or 0),
            "ready_items": max(0, required_count - missing_count), "missing_items": missing_count,
            "calendar_complete": bool(assessment.get("calendar_complete")),
        },
        "datasets": [{
            "label": _READINESS_DATASET_LABELS.get(dataset, "必要数据"),
            "state": "missing", "missing_count": count,
        } for dataset, count in sorted(grouped.items())],
        "issues": public_issues,
        "issues_truncated": missing_count > len(public_issues),
        "checked_against": "persisted_byq",
    }
    return {"scope": scope, "requirement": requirement, "assessment": assessment, "projection": projection}


def _research_preparation_ready(assessment: dict[str, object]) -> bool:
    if assessment.get("state") != "ready":
        return False
    if not assessment.get("required_session_count") or not assessment.get("required_cell_count"):
        raise HTTPException(status_code=422, detail="该范围没有可研究的交易日或证券记录，请调整标的或日期。")
    return True


def _refresh_conversation_research_demand(demand_id: object, context: dict[str, str]) -> dict[str, object]:
    return data_demand_store.refresh(
        demand_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        trusted_session=context["session_id"], readiness_store=market_readiness_store,
        automation_store=market_automation_store,
    )


def _conversation_research_preparation_receipt(
    demand_id: str, context: dict[str, str],
) -> dict[str, object]:
    repair_id = data_demand_store.preparation_repair(demand_id, context)
    demand = _refresh_conversation_research_demand(demand_id, context)
    record = _market_automation_call(lambda: market_automation_store.get_data_repair(repair_id))
    scope = dict(demand["scope"])
    scope.pop("kind")
    status = {
        "ready": "completed", "queued": "queued", "syncing": "running",
        "partial": "failed", "failed": "failed",
    }.get(demand["status"], "failed")
    receipt: dict[str, object] = {"request_id": demand_id, "status": status, "scope": scope}
    from .research_progress import controllable
    if controllable(scope) and status in {"queued", "running"}:
        subscription = data_demand_store._fetch_one(
            "SELECT research_paused,control_revision FROM data_demands WHERE demand_id=:id", {"id": demand_id})
        if subscription:
            receipt["control"] = {"paused": subscription["research_paused"],
                                  "revision": subscription["control_revision"]}
            if record.get("research_progress"):
                receipt["progress"] = record["research_progress"]
    continuation = research_data_continuation_store.status_for_demand(demand_id, context)
    if continuation is not None:
        receipt["auto_continuation"] = {"status": continuation["status"]}
        if continuation.get("wait_reason") in (
                "tool_outcome_unknown", "continuation_delayed", "recovery_pending", "dispatch_unconfirmed"):
            receipt["auto_continuation"]["wait_reason"] = continuation["wait_reason"]
    if demand["status"] == "cancelled":
        receipt["error"] = demand["notification"]
        return receipt
    if status == "failed":
        failure = str(record.get("error_message") or "")
        messages = {
            "self_service_scope_exceeds_bulk_dates": "该范围超过 5 个需整日补数的交易日。请缩短日期范围。",
            "session_repair_failed": "目标交易日同步失败。可重试时将显示重试入口。",
            "ProviderCredentialsMissing": "当前没有可用的数据源配置，请联系管理员检查数据中心。",
            "ProviderUnavailable": "数据源暂时不可用。可重试时将显示重试入口。",
            "ProviderRateLimited": "数据源暂时限流。可重试时将显示重试入口。",
            "ProviderAuthorizationError": "数据源拒绝了请求，请联系管理员检查数据源权限。",
            "index_history_calendar_incomplete": "上交所日历未能覆盖所选日期，暂时无法核验指数行情。",
            "index_history_no_sessions": "所选日期范围没有开市日。",
            "index_history_not_published": "所选范围仍有指数行情尚未发布。",
            "index_history_not_ready": "数据源已返回结果，但所选指数或日期的行情仍有缺口。",
            "index_valuation_calendar_incomplete": "上交所日历未能覆盖所选日期，暂时无法核验估值。",
            "index_valuation_no_sessions": "所选日期范围没有开市日。",
            "index_valuation_not_published": "所选范围仍有指数估值尚未发布。",
            "index_valuation_not_ready": "所选日期的估值记录仍有缺口。",
            "index_valuation_missing_fields": "估值记录已返回，所需字段仍有空值。",
            "sw2021_not_published": "所选范围仍有行业行情尚未发布。",
            "sw2021_calendar_incomplete": "交易日历覆盖不足，无法验证行业数据。",
            "security_master_not_prepared": "没有股票基础清单，无法核验报告期证券存续。",
            "sw2021_coverage_incomplete": "行业数据仍有缺行、缺字段或分类不一致。",
            "sw2021_benchmark_incomplete": "宽基指数数据仍有缺行。",
            "fund_nav_not_published": "指定截止日仍有单位净值尚未公告。",
            "series_empty": "指定范围没有返回记录，不能推断数值为零。",
            "fund_coverage_incomplete": "基金数据仍有缺项，未启动续研。",
            "fund_event_coverage_incomplete": "基金事件缺少来源证据或与已核验公告不一致，未启动续研。",
        }
        receipt["error"] = messages.get(failure, "这次准备后仍有缺项，请复查原范围。")
        if failure in {"ProviderUnavailable", "ProviderRateLimited", "ProviderAuthorizationError"}:
            receipt["failure_kind"] = "provider"
        revision = None if scope.get("asset_type") in {"index", "fund", "industry", "macro", "series"} else conversation_repair_retry_revision(record)
        if revision is not None:
            receipt["retry_token"] = revision
    return receipt


def _require_recent_index_valuation(requirement: dict[str, object], local: datetime) -> None:
    today = local.date()
    try:
        earliest = today.replace(year=today.year - 5)
    except ValueError:
        earliest = today.replace(year=today.year - 5, day=28)
    if str(requirement["start_date"]) < earliest.strftime("%Y%m%d"):
        raise ValueError("中证 500 估值查询限最近五个公历年。")


def _unpublished_index_read(requirement: dict[str, object]) -> dict[str, object]:
    return {
        "state": "not_published",
        "start_date": requirement["start_date"],
        "end_date": requirement["end_date"],
        "data_version": None,
    }


def _index_publication_pending(end_date: str, local: datetime, *, allow_closed_session: bool = False) -> bool:
    today = local.strftime("%Y%m%d")
    if end_date != today:
        return end_date > today
    config = _market_automation_call(market_automation_store.get_config)
    if local.strftime("%H:%M") >= max(INDEX_PUBLICATION_EARLIEST_TIME, config["schedule_time"]):
        return False
    if allow_closed_session:
        context = _market_automation_call(lambda: market_automation_store.market_session_context(now=local))
        return context["current_session"]["state"] != "closed"
    return True


def _submit_conversation_index_preparation(
    payload: dict[str, Any], context: dict[str, str], *, idempotency_key: str, on_submit,
    valuation: bool = False,
) -> tuple[dict[str, object], bool]:
    local = datetime.now(ZoneInfo("Asia/Shanghai"))
    selection = (payload.get("symbols"), payload.get("start_date"), payload.get("end_date"))
    if valuation:
        requirement = build_index_valuation_requirement(*selection, payload.get("fields"))
        _require_recent_index_valuation(requirement, local)
    else:
        requirement = build_index_history_requirement(*selection)
    scope = {key: requirement[key] for key in ("symbols", "start_date", "end_date")}
    scope.update(asset_type="index", use_case="research", data_requirements=requirement["declared"])
    if not valuation or not _index_publication_pending(str(scope["end_date"]), local, allow_closed_session=True):
        assessment = _market_research_read(lambda: market_readiness_store.assess(requirement))
        if _research_preparation_ready(assessment):
            return {"request_id": None, "status": "ready", "scope": scope}, False
        if assessment.get("state") == "no_sessions":
            return {"request_id": None, "status": "no_sessions", "scope": scope,
                    "error": "所选日期范围没有开市日。"}, False
        if valuation or not _index_publication_pending(str(scope["end_date"]), local):
            return data_demand_store.submit_conversation_preparation(
                context=context, scope=scope, requirement=requirement, automation_store=market_automation_store,
                idempotency_key=idempotency_key, on_submit=on_submit,
            )
    return {
        "request_id": None, "status": "not_published", "scope": scope,
        "error": "指定范围仍含未到发布窗口的日期。可先研究已发布的指数数据。",
    }, False


def _submit_conversation_industry_preparation(
    payload: dict[str, Any], context: dict[str, str], *, kind: str, idempotency_key: str, on_submit,
) -> tuple[dict[str, object], bool]:
    if kind == BREADTH_REPAIR_KIND and "industry_code" not in payload:
        raise ValueError("SW2021 breadth requires an explicit industry_code or null for aggregate")
    # Some model transports omit JSON null. Preserve the observed arguments
    # for ingress verification and canonicalize only the requested scope.
    if kind == BREADTH_REPAIR_KIND and payload.get("industry_code") == "aggregate":
        payload = {**payload, "industry_code": None}
    scope, requirement = industry_conversation_scope(kind, payload)
    local = datetime.now(ZoneInfo("Asia/Shanghai"))
    if _index_publication_pending(requirement["end_date"], local):
        return {"request_id": None, "status": "not_published", "scope": scope}, False
    assessment = _market_research_read(lambda: market_readiness_store.assess(requirement, projection_scope=scope))
    state = assessment["state"]
    if state in {"ready", "no_sessions", "insufficient_sessions", "unsupported_scope"}:
        return {"request_id": None, "status": state, "scope": scope}, False
    return data_demand_store.submit_conversation_preparation(
        context=context, scope=scope, requirement=requirement, automation_store=market_automation_store,
        idempotency_key=idempotency_key, on_submit=on_submit,
    )


def _submit_conversation_fund_event_preparation(
    payload: dict[str, Any], context: dict[str, str], *, kind: str, idempotency_key: str, on_submit,
) -> tuple[dict[str, object], bool]:
    scope, requirement = fund_event_conversation_scope(kind, payload)
    assessment = _market_research_read(lambda: market_readiness_store.assess(requirement, projection_scope=scope))
    state = assessment["state"]
    if state in {"ready", "not_disclosed"}:
        return {"request_id": None, "status": state, "scope": scope}, False
    return data_demand_store.submit_conversation_preparation(
        context=context, scope=scope, requirement=requirement, automation_store=market_automation_store,
        idempotency_key=idempotency_key, on_submit=on_submit,
    )


def _record_fund_refusal(request, payload, source, observation_id, assessment):
    from .fund_demand_refusal import record_fund_demand_refusal

    depth = request.headers.get("x-byq-acp-depth")
    if depth != "0" or any(name not in request.headers for name in _ACP_RUN_HEADERS):
        raise HTTPException(status_code=403, detail="exact root ACP identity required")
    identity = {
        "root_run_id": source["root"], "runtime_boot_id": source["boot_id"],
        "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
        "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
        "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
        "origin": request.headers.get("x-byq-acp-origin"), "depth": 0,
    }
    from .agent_research import AgentConflict, AgentUnauthorized
    try:
        record_fund_demand_refusal(agent_store, payload=payload, assessment=assessment,
            trusted_scope=source, trusted_identity=identity, observation_id=observation_id)
    except (AgentConflict, AgentUnauthorized) as error:
        raise HTTPException(status_code=409, detail="fund preparation evidence unavailable") from error


def _submit_conversation_fund_preparation(
    payload: dict[str, Any], context: dict[str, str], *, kind: str, idempotency_key: str, on_submit, on_refusal=None,
) -> tuple[dict[str, object], bool]:
    requirement = fund_preparation_requirement({
        "scope_kind": kind, "start_date": payload.get("start_date"), "end_date": payload.get("end_date"),
    })
    symbol = FUND_RESEARCH_SYMBOLS[kind]
    if payload.get("symbols") != [symbol]:
        raise ValueError(f"fund preparation requires only {symbol}")
    scope = {
        "asset_type": "fund", "symbols": [symbol], "use_case": "research",
        "start_date": requirement["start_date"], "end_date": requirement["end_date"],
    }
    if kind == FUND_NAV_KIND:
        scope.update(as_of_date=requirement["end_date"], nav_basis="unit_nav")
    if requirement["end_date"] >= datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d"):
        return {"request_id": None, "status": "not_published", "scope": scope}, False
    assessment = market_readiness_store.assess(requirement)
    if assessment.get("state") == "fund_too_many_sessions" and on_refusal is not None:
        on_refusal(assessment)
    if assessment.get("state") in {
        "ready", "no_sessions", "insufficient_sessions", "not_published", "fund_too_many_sessions",
    }:
        status = assessment["state"]
        return {"request_id": None, "status": status, "scope": scope}, False
    return data_demand_store.submit_conversation_preparation(
        context=context, scope=scope, requirement=requirement, automation_store=market_automation_store,
        idempotency_key=idempotency_key, on_submit=on_submit,
    )


def _submit_conversation_research_preparation(
    payload: dict[str, Any], context: dict[str, str], *, idempotency_key: str | None = None, on_submit=None,
) -> tuple[dict[str, object], bool]:
    payload = dict(payload)
    for field in ("start_date", "end_date"):
        value = payload.get(field)
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            payload[field] = value.replace("-", "")
    evidence = _market_research_read(lambda: _assess_data_readiness(
        payload, max_calendar_days=MAX_PARTITION_CHUNK_DAYS, research_preparation=True,
        sort_symbols=True,
    ))
    scope, requirement, assessment = evidence["scope"], evidence["requirement"], evidence["assessment"]
    if _research_preparation_ready(assessment):
        return {"request_id": None, "status": "ready", "scope": scope}, False

    local = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = local.strftime("%Y%m%d")
    if scope["end_date"] >= today:
        config = _market_automation_call(market_automation_store.get_config)
        if scope["end_date"] > today or local.strftime("%H:%M") < max("18:30", config["schedule_time"]):
            return {
                "request_id": None, "status": "not_published", "scope": scope,
                "error": "指定范围仍含未到发布窗口的日期。可先研究已收盘且发布的数据。",
            }, False

    if assessment.get("missing_by_dataset", {}).get("security_lifecycle"):
        raise HTTPException(status_code=409, detail="所选证券缺少上市状态，请联系管理员同步证券目录。")
    if len(conversation_repair_bulk_dates(requirement, assessment, market_readiness_store)) > CONVERSATION_REPAIR_MAX_BULK_DATES:
        raise HTTPException(status_code=422, detail="该范围超过 5 个需整日补数的交易日。请缩短日期范围。")
    demand, created = data_demand_store.submit_conversation_preparation(
        context=context, scope=scope, requirement=requirement,
        automation_store=market_automation_store, idempotency_key=idempotency_key, on_submit=on_submit,
    )
    return demand, created


def _research_data_continuation_context(request: Request, payload: dict[str, Any], extra=()) -> dict[str, str]:
    _require_runtime_authority_bearer(request)
    fields = {"owner_principal", "workspace_id", "session_id", "trace_id"}
    if set(payload) != fields | set(extra) or any(
        not isinstance(value, str) or not value or len(value) > 256 for value in payload.values()
    ):
        raise HTTPException(status_code=422, detail="exact research data continuation scope required")
    return {key: payload[key] for key in fields}


@app.post("/internal/research-data-continuation/{conversation_id}/peek")
def peek_research_data_continuation(conversation_id: str, payload: dict[str, Any], request: Request):
    context = _research_data_continuation_context(request, payload)
    candidate = _data_demand_call(lambda: research_data_continuation_store.peek(
        conversation_id, context, market_readiness_store,
    ))
    if candidate is None:
        boot = research_data_continuation_store.live_observer_boot(conversation_id, context)
        if boot:
            return {"continuation": None, "observe_boot": boot}
    return {"continuation": candidate}


@app.post("/internal/research-data-continuation/{conversation_id}/claim")
def claim_research_data_continuation(conversation_id: str, payload: dict[str, Any], request: Request):
    context = _research_data_continuation_context(request, payload, ("continuation_id", "boot_id"))
    return _data_demand_call(lambda: {"continuation": research_data_continuation_store.claim(
        conversation_id, payload["continuation_id"], context, market_readiness_store,
        boot_id=payload["boot_id"],
    )})


@app.post("/internal/research-data-continuation/{conversation_id}/reject")
def reject_unbound_research_data_continuation(conversation_id: str, payload: dict[str, Any], request: Request):
    context = _research_data_continuation_context(request, payload, ("continuation_id", "boot_id"))
    return _data_demand_call(lambda: {"rejected": research_data_continuation_store.reject_unbound(
        conversation_id, payload["continuation_id"], context, boot_id=payload["boot_id"],
    )})


@app.post("/internal/research-data-continuation/{continuation_id}/bind")
def bind_research_data_continuation(continuation_id: str, payload: dict[str, Any], request: Request):
    _research_data_continuation_context(request, payload, ("root_run_id", "boot_id", "content_sha256"))
    return _data_demand_call(lambda: research_data_continuation_store.bind(
        continuation_id, payload, readiness_store=market_readiness_store))


@app.post("/v1/data-center/conversations/{conversation_id}/research-preparations")
def create_conversation_research_preparation(conversation_id: str, payload: dict[str, Any], request: Request):
    context = _required_agent_context(request, include_workspace=True)
    def operation():
        scoped = data_demand_store.conversation_context(context, conversation_id)
        result, _created = _submit_conversation_research_preparation(payload, scoped)
        if "demand_id" not in result:
            return result
        return _conversation_research_preparation_receipt(str(result["demand_id"]), scoped)

    return _data_demand_call(operation)


@app.get("/v1/data-center/conversations/{conversation_id}/research-preparations")
def list_conversation_research_preparations(conversation_id: str, request: Request):
    context = _required_agent_context(request, include_workspace=True)

    def operation():
        scoped = data_demand_store.conversation_context(context, conversation_id)
        return {"preparations": [
            _conversation_research_preparation_receipt(str(item["demand_id"]), scoped)
            for item in data_demand_store.list_conversation_preparations(scoped)
        ]}

    return _data_demand_call(operation)


@app.get("/v1/data-center/conversations/{conversation_id}/research-preparations/{request_id}")
def get_conversation_research_preparation(conversation_id: str, request_id: str, request: Request):
    context = _required_agent_context(request, include_workspace=True)
    return _data_demand_call(lambda: _conversation_research_preparation_receipt(
        request_id, data_demand_store.conversation_context(context, conversation_id),
    ))


@app.post("/v1/data-center/conversations/{conversation_id}/research-preparations/{request_id}/control")
def control_research_preparation(conversation_id: str, request_id: str, payload: dict[str, Any], request: Request):
    from .research_progress import control
    context = _required_agent_context(request, include_workspace=True)

    def operation():
        if set(payload) != {"action", "revision"}:
            raise ValueError("exact research control required")
        scoped = data_demand_store.conversation_context(context, conversation_id)
        control(data_demand_store, request_id, scoped, payload["action"], payload["revision"])
        return _conversation_research_preparation_receipt(request_id, scoped)

    return _data_demand_call(operation)


@app.post("/v1/data-center/conversations/{conversation_id}/research-preparations/{request_id}/stop-continuation")
def stop_conversation_research_continuation(conversation_id: str, request_id: str, request: Request):
    context = _required_agent_context(request, include_workspace=True)

    def operation():
        scoped = data_demand_store.conversation_context(context, conversation_id)
        data_demand_store.preparation_repair(request_id, scoped)
        research_data_continuation_store.cancel(conversation_id, scoped, demand_id=request_id)
        return _conversation_research_preparation_receipt(request_id, scoped)

    return _data_demand_call(operation)


@app.post("/v1/data-center/conversations/{conversation_id}/research-preparations/{request_id}/retry")
def retry_conversation_research_preparation(
    conversation_id: str, request_id: str, payload: dict[str, Any], request: Request,
):
    context = _required_agent_context(request, include_workspace=True)
    token = payload.get("retry_token")
    if set(payload) != {"retry_token"} or not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise HTTPException(status_code=422, detail="需要原准备记录的重试凭证。")

    def operation():
        scoped = data_demand_store.conversation_context(context, conversation_id)
        receipt = _conversation_research_preparation_receipt(request_id, scoped)
        if receipt["status"] == "completed":
            return receipt
        if receipt["scope"].get("asset_type") in {"index", "fund", "industry", "macro", "series"}:
            raise DataDemandConflict("该研究范围的补数由后台任务管理。")
        _market_automation_call(lambda: data_demand_store.retry_conversation_preparation(
            request_id, context=scoped, terminal_revision=token, automation_store=market_automation_store,
        ))
        return _conversation_research_preparation_receipt(request_id, scoped)

    return _data_demand_call(operation)


@app.post("/v1/data-center/research-preparations")
def create_research_preparation(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Queue one admin-confirmed, bounded research data requirement idempotently."""

    actor, _role = _require_data_admin(request)
    scope_kind = payload.get("scope_kind")
    if scope_kind in (*INDUSTRY_REPAIR_KINDS, *FUND_RESEARCH_KINDS, *FUND_EVENT_KINDS):
        if scope_kind in FUND_EVENT_KINDS:
            builder = fund_event_preparation_requirement
        elif scope_kind in FUND_RESEARCH_KINDS:
            builder = fund_preparation_requirement
        else:
            builder = industry_preparation_requirement
        requirement = _market_research_read(lambda: builder(payload))
        record = _market_automation_call(lambda: market_automation_store.request_data_repair(
            requirement=requirement, requested_by=f"research-preparation:{actor}", retry_terminal=False,
        ))
        return _research_preparation_receipt(record)
    evidence = _market_research_read(lambda: _assess_data_readiness(
        payload, max_calendar_days=MAX_PARTITION_CHUNK_DAYS, research_preparation=True,
    ))
    assessment = evidence["assessment"]
    if isinstance(assessment, dict) and _research_preparation_ready(assessment):
        return {"request_id": None, "status": "ready"}

    requirement = evidence["requirement"]
    if not isinstance(requirement, dict):
        raise HTTPException(status_code=503, detail="market data requirement is unavailable")
    existing = _market_automation_call(lambda: market_automation_store.get_data_repair_by_requirement(
        str(requirement["requirement_sha256"]),
    ))
    if isinstance(existing, dict):
        return _research_preparation_receipt(existing)
    if assessment.get("missing_by_dataset", {}).get("security_lifecycle", 0):
        raise HTTPException(
            status_code=409,
            detail="证券目录缺少所选标的的上市状态。请管理员在数据中心的证券目录同步目录，完成后重新确认并提交同一范围。",
        )

    try:
        _resolved_tushare_provider()
    except ProviderCredentialsMissing as error:
        # A concurrent submit may have created the unique requirement while
        # this request was resolving credentials. Preserve its receipt.
        existing = _market_automation_call(lambda: market_automation_store.get_data_repair_by_requirement(
            str(requirement["requirement_sha256"]),
        ))
        if isinstance(existing, dict):
            return _research_preparation_receipt(existing)
        raise HTTPException(
            status_code=409,
            detail=("当前无法解析唯一有效的 Tushare 数据源（可能未配置、配置不唯一或配置存储不可用）。"
                    "请管理员在数据中心检查并保存一个有效的数据源后重试。"),
        ) from error

    record = _market_automation_call(lambda: market_automation_store.request_data_repair(
        requirement=requirement,
        requested_by=f"research-preparation:{actor}",
        retry_terminal=False,
    ))
    return _research_preparation_receipt(record)


def _research_preparation_receipt(record: dict[str, object]) -> dict[str, object]:
    request_id = record.get("request_id")
    status = record.get("status")
    if not isinstance(request_id, str) or not isinstance(status, str):
        raise HTTPException(status_code=503, detail="market data preparation receipt is unavailable")
    result: dict[str, object] = {"request_id": request_id, "status": status}
    requested_by = str(record.get("requested_by") or "")
    terminal_revision = data_repair_terminal_revision(record)
    if terminal_revision is not None and requested_by.startswith("research-preparation:"):
        result["retry_token"] = terminal_revision
    error = record.get("error_message")
    if error is not None:
        failure_messages = {
            "sw2021_not_published": "指定日期尚未到数据发布窗口。",
            "sw2021_calendar_incomplete": "交易日历覆盖不足，无法验证行业数据。",
            "sw2021_no_sessions": "指定区间没有经核验的开市日。",
            "sw2021_breadth_requires_two_sessions": "行业广度至少需要两个已核验的开市日。",
            "sw2021_too_many_sessions": "行业分段未能完成，请核对研究区间。",
            "sw2021_coverage_incomplete": "行业数据仍有缺行、缺字段或分类不一致。",
            "sw2021_benchmark_incomplete": "宽基指数数据仍有缺行。",
            "fund_not_historical": "基金研究仅准备已完成的历史日期。",
            "fund_calendar_incomplete": "交易日历覆盖不足，无法验证基金行情。",
            "fund_no_sessions": "指定区间没有经核验的开市日。",
            "fund_requires_two_sessions": "基金比较至少需要两个已核验的开市日。",
            "fund_too_many_sessions": "基金研究窗口最多包含 40 个交易日。",
            "series_empty": "指定范围没有返回记录，不能推断数值为零。",
            "fund_coverage_incomplete": "基金观测仍有缺行或日期无法核验。",
            "fund_event_not_historical": "基金事件准备仅接受已完成的历史日期。",
            "fund_event_calendar_incomplete": "基金事件交易日历覆盖不足。",
            "fund_event_no_sessions": "基金事件窗口没有已核验交易日。",
            "fund_event_coverage_incomplete": "基金事件缺少来源证据或与已核验公告不一致。",
            "session_repair_failed": "目标交易日数据同步失败；检查数据中心同步任务后，可确认范围并重试。",
            "readiness_not_satisfied": "任务结束后该范围仍有缺项；请复查缺项，再确认是否重新准备。",
            "readiness_assessment_failed": "数据就绪检查暂时失败；请检查数据服务状态后再重试。",
        }
        known = str(error) if str(error) in failure_messages else "preparation_failed"
        result["failure_reason"] = known
        result["failure_message"] = failure_messages.get(
            known, "数据准备任务未完成；请管理员检查数据中心任务详情后再确认重试。",
        )
    return result


@app.get("/v1/data-center/research-preparations/{request_id}")
def get_research_preparation(request_id: str, request: Request) -> dict[str, object]:
    _require_data_admin(request)
    record = _market_automation_call(lambda: market_automation_store.get_data_repair(request_id))
    if not str(record.get("requested_by") or "").startswith("research-preparation:"):
        raise HTTPException(status_code=404, detail="research preparation receipt not found")
    return _research_preparation_receipt(record)


@app.post("/v1/data-center/research-preparations/{request_id}/retry")
def retry_research_preparation(
    request_id: str, payload: dict[str, Any], request: Request,
) -> dict[str, object]:
    _require_data_admin(request)
    if not isinstance(payload, dict) or set(payload) != {"retry_token"}:
        raise HTTPException(status_code=422, detail="retry request must contain only retry_token")
    retry_token = payload.get("retry_token")
    if not isinstance(retry_token, str) or not re.fullmatch(r"[0-9a-f]{64}", retry_token):
        raise HTTPException(status_code=422, detail="retry_token is invalid")

    record = _market_automation_call(lambda: market_automation_store.get_data_repair(request_id))
    if not str(record.get("requested_by") or "").startswith("research-preparation:"):
        raise HTTPException(status_code=404, detail="research preparation receipt not found")
    current_revision = data_repair_terminal_revision(record)
    if current_revision is None or not secrets.compare_digest(current_revision, retry_token):
        raise HTTPException(status_code=409, detail="准备任务状态已变化，请刷新当前状态后再操作。")
    requirement = record.get("requirement_json")
    if not isinstance(requirement, dict):
        raise HTTPException(status_code=503, detail="market data requirement is unavailable")
    if requirement.get("kind") not in (*INDUSTRY_REPAIR_KINDS, *FUND_RESEARCH_KINDS, *FUND_EVENT_KINDS):
        try:
            assessment = market_readiness_store.assess(requirement)
        except ValueError as error:
            raise HTTPException(status_code=409, detail="该任务范围无法复核，请重新检查范围后再准备。") from error
        except MarketReadinessPersistenceError as error:
            raise HTTPException(status_code=503, detail="market research data is unavailable") from error
        if _research_preparation_ready(assessment):
            return {"request_id": None, "status": "ready"}

    try:
        _resolved_tushare_provider()
    except ProviderCredentialsMissing as error:
        raise HTTPException(
            status_code=409,
            detail=("当前无法解析唯一有效的 Tushare 数据源（可能未配置、配置不唯一或配置存储不可用）。"
                    "请管理员在数据中心检查并保存一个有效的数据源后再重试。"),
        ) from error

    retried = _market_automation_call(lambda: market_automation_store.retry_data_repair_if_terminal(
        request_id, terminal_revision=retry_token,
    ))
    return _research_preparation_receipt(retried)


@app.post("/v1/data-sync/security-master/jobs", status_code=201)
def create_security_master_sync_job(
    payload: dict[str, Any],
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    actor, _role = _require_data_admin(request)

    def operation() -> dict[str, object]:
        job, created = security_master_store.create_sync_job(payload, actor=actor)
        if created or job["status"] == "queued":
            background_tasks.add_task(
                security_master_store.run_sync_job,
                job["job_id"],
                provider_factory=lambda: _resolved_tushare_provider()[0],
            )
        return {"job": job, "created": created}

    return _security_master_call(operation)


@app.get("/v1/data-sync/security-master/jobs/{job_id}")
def get_security_master_sync_job(job_id: str, request: Request) -> dict[str, object]:
    _require_data_admin(request)
    return _security_master_call(lambda: {"job": security_master_store.get_sync_job(job_id)})


@app.get("/v1/data-center/securities")
def list_security_master(
    request: Request,
    query: str = "",
    statuses: str = "",
    exchanges: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    if not request.headers.get("x-byq-actor-principal", "").strip():
        raise HTTPException(status_code=401, detail="actor principal is required")
    return _security_master_call(lambda: security_master_store.list_securities(
        query=query,
        statuses=tuple(item for item in statuses.split(",") if item),
        exchanges=tuple(item for item in exchanges.split(",") if item),
        limit=limit,
        offset=offset,
    ))


def _research_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ProductApprovalConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ProductApprovalNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (MLValidationError, FactorValidationError, OptimizationValidationError) as error:
        raise HTTPException(status_code=422, detail=error.public_problem()) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ResearchNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (IdempotencyConflict, InvalidTransition) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ResearchPersistenceError as error:
        raise HTTPException(status_code=503, detail="research storage is unavailable") from error
    except (CredentialUnavailable, CredentialPersistenceError) as error:
        raise HTTPException(status_code=503, detail="selected model route is unavailable") from error


def _optimization_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except OptimizationValidationError as error:
        raise HTTPException(status_code=422, detail=error.public_problem()) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ResearchNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except OptimizationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="optimization job storage is unavailable") from error


def _backtest_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ResearchNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except BacktestNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except BacktestConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ResearchPersistenceError as error:
        raise HTTPException(status_code=503, detail="research storage is unavailable") from error
    except BacktestStorageError as error:
        raise HTTPException(status_code=503, detail="backtest storage is unavailable") from error


def _signal_producer_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (ResearchNotFound, PaperTradingNotFound, SignalProducerNotFound) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (SignalProducerConflict, PaperTradingConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (SignalProducerPersistenceError, PaperTradingPersistenceError, ResearchPersistenceError) as error:
        raise HTTPException(status_code=503, detail="signal producer storage is unavailable") from error


def _backtest_task_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except AgentUnauthorized as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except AgentForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except AgentConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except AgentNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (ResearchNotFound, PaperTradingNotFound, SignalProducerNotFound, BacktestNotFound, MLPredictionNotFound) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (SignalProducerConflict, BacktestConflict, MLPredictionConflict, PaperTradingConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (SignalProducerPersistenceError, BacktestStorageError, MLPredictionPersistenceError, PaperTradingPersistenceError, ResearchPersistenceError) as error:
        raise HTTPException(status_code=503, detail="backtest task storage is unavailable") from error


def _agent_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except AgentUnauthorized as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except AgentForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except AgentNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except AgentConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except AgentPersistenceError as error:
        raise HTTPException(status_code=503, detail="agent research storage is unavailable") from error


def _learning_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except LearningUnauthorized as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except LearningForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except LearningNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except LearningConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ResearchNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except LearningPersistenceError as error:
        raise HTTPException(status_code=503, detail="learning storage is unavailable") from error


def _engineering_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except EngineeringUnauthorized as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except EngineeringForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except EngineeringNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except EngineeringConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except EngineeringPersistenceError as error:
        raise HTTPException(status_code=503, detail="engineering storage is unavailable") from error


def _paper_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except PaperTradingForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except PaperTradingNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PaperTradingConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except PaperTradingPersistenceError as error:
        raise HTTPException(status_code=503, detail="paper trading storage is unavailable") from error


def _stock_pool_producer_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except StockPoolProducerForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except StockPoolProducerNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except StockPoolProducerConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except StockPoolProducerPersistenceError as error:
        raise HTTPException(status_code=503, detail="stock-pool producer storage is unavailable") from error


def _user_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except UserRateLimited as error:
        raise HTTPException(status_code=429, detail="password change rate limit reached; try again later") from error
    except UserForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except UserNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UserConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except UserAuthPersistenceError as error:
        raise HTTPException(status_code=503, detail="user storage is unavailable") from error


def _authenticated_user_payload(user: dict[str, object], *, session_id: object | None = None) -> dict[str, object]:
    workspace = workspace_tenancy_store.public_workspace(str(user["user_id"]))
    result: dict[str, object] = {"user": user, "workspace": workspace}
    if session_id is not None:
        result["session_id"] = session_id
    return result


def _login_user(username: object, password: object) -> dict[str, object]:
    result = user_store.login(username, password)
    return _authenticated_user_payload(result["user"], session_id=result["session_id"])


def _agent_context(request: Request, payload: dict[str, Any]) -> dict[str, str | None]:
    """Resolve trusted runtime context without forwarding credentials."""

    header_values = {
        "workspace_id": request.headers.get("x-byq-workspace-id"),
        "owner_principal": request.headers.get("x-byq-owner-principal"),
        "actor_principal": request.headers.get("x-byq-actor-principal"),
        "trace_id": request.headers.get("x-byq-trace-id"),
        "session_id": request.headers.get("x-byq-session-id"),
        "dsh_run_id": request.headers.get("x-byq-dsh-run-id"),
    }
    body_actor = payload.get("actor_principal")
    if body_actor is not None and header_values["actor_principal"] is None:
        raise HTTPException(status_code=401, detail="actor principal must come from trusted runtime headers")
    if body_actor is not None and body_actor != header_values["actor_principal"]:
        raise HTTPException(status_code=401, detail="actor principal does not match trusted runtime context")
    for field, header_value in header_values.items():
        body_value = payload.get(field)
        if header_value and body_value not in {None, header_value}:
            raise HTTPException(status_code=401, detail=f"{field} does not match trusted runtime context")
    return {
        field: header_value or (str(payload[field]) if payload.get(field) is not None else None)
        for field, header_value in header_values.items()
    }


def _required_agent_context(
    request: Request, payload: dict[str, Any] | None = None, *, include_workspace: bool = False,
) -> dict[str, str]:
    context = _agent_context(request, payload or {})
    missing = sorted(field for field, value in context.items() if value is None)
    if missing:
        raise HTTPException(status_code=401, detail="trusted agent context is required")
    complete = {field: value for field, value in context.items() if value is not None}
    try:
        workspace_tenancy_store.resolve_context(complete["owner_principal"], complete["workspace_id"])
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="trusted workspace context is invalid") from exc
    # workspace_id is an authorization-boundary value, not a domain command
    # field. Persistence stamps it from the validated owner via database
    # triggers, keeping existing framework-neutral domain contracts stable.
    return complete if include_workspace else {field: value for field, value in complete.items() if field != "workspace_id"}


_ACP_RUN_HEADERS = (
    "x-byq-acp-native-agent-session-id", "x-byq-acp-native-root-session-id",
    "x-byq-acp-native-parent-session-id", "x-byq-acp-origin", "x-byq-acp-depth",
)
_ACP_SCOPE_HEADERS = (
    "x-byq-owner-principal", "x-byq-workspace-id", "x-byq-actor-principal",
    "x-byq-trace-id", "x-byq-session-id", "x-byq-dsh-run-id",
    "x-byq-runtime-boot-id", "x-byq-root-run-id",
)


def _require_mcp_backend_proof_bearer(request: Request) -> None:
    if not MCP_BACKEND_PROOF_TOKEN:
        raise HTTPException(status_code=401, detail="MCP Backend proof credential required")
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {MCP_BACKEND_PROOF_TOKEN}"
    if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="MCP Backend proof credential required")


def _acp_private_scope(request: Request, *, root_run_id: object | None = None,
                       runtime_boot_id: object | None = None,
                       judgment: bool = False) -> dict[str, str]:
    if judgment:
        if not MCP_ACP_JUDGMENT_PROOF_TOKEN:
            raise HTTPException(status_code=401, detail="judgment MCP Backend proof credential required")
        expected = f"Bearer {MCP_ACP_JUDGMENT_PROOF_TOKEN}"
        supplied = request.headers.get("authorization", "")
        if not secrets.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="judgment MCP Backend proof credential required")
    else:
        _require_mcp_backend_proof_bearer(request)
    if any(not request.headers.get(name) for name in _ACP_SCOPE_HEADERS):
        raise HTTPException(status_code=401, detail="exact trusted ACP runtime scope headers are required")
    context = _required_agent_context(request, include_workspace=True)
    root_header = request.headers.get("x-byq-root-run-id")
    boot_header = request.headers.get("x-byq-runtime-boot-id")
    if (not isinstance(root_header, str) or re.fullmatch(r"[0-9a-f]{32}", root_header) is None
            or not isinstance(boot_header, str) or re.fullmatch(r"[0-9a-f]{32}", boot_header) is None):
        raise HTTPException(status_code=422, detail="invalid exact ACP root or boot identity")
    if root_run_id is not None and root_run_id != root_header:
        raise HTTPException(status_code=409, detail="ACP root body does not match trusted runtime context")
    if runtime_boot_id is not None and runtime_boot_id != boot_header:
        raise HTTPException(status_code=409, detail="ACP boot body does not match trusted runtime context")
    if context["actor_principal"] != "byq-product-agent-" + context["session_id"]:
        raise HTTPException(status_code=401, detail="trusted Product Agent actor is required")
    scope = {"owner": context["owner_principal"], "workspace": context["workspace_id"],
            "actor": context["actor_principal"], "trace": context["trace_id"],
            "session": context["session_id"], "generation": context["dsh_run_id"],
            "boot_id": boot_header, "root": root_header}
    if judgment:
        task_id = request.headers.get("x-byq-judgment-task-id")
        call_identity = request.headers.get("x-byq-judgment-call-identity")
        if (not isinstance(task_id, str) or re.fullmatch(r"task_[0-9a-f]{32}", task_id) is None
                or not isinstance(call_identity, str)
                or re.fullmatch(r"byq-judgment-[0-9a-f]{32}", call_identity) is None):
            raise HTTPException(status_code=422, detail="exact judgment task and call headers required")
        scope["judgment_task_id"] = task_id
        scope["judgment_call_identity"] = call_identity
    return scope


def _acp_market_read_identity(request: Request) -> tuple[dict[str, str], dict[str, object], str] | None:
    """Return trusted Product ACP identity for an observed market metadata read."""
    has_acp_identity = (any(name in request.headers for name in _ACP_RUN_HEADERS)
        or "x-byq-acp-observation-id" in request.headers
        or (MCP_BACKEND_PROOF_TOKEN is not None
            and secrets.compare_digest(request.headers.get("authorization", "").encode("utf-8"),
                f"Bearer {MCP_BACKEND_PROOF_TOKEN}".encode("utf-8"))))
    if not has_acp_identity:
        return None
    scope = _acp_private_scope(request)
    if any(name not in request.headers for name in _ACP_RUN_HEADERS):
        raise HTTPException(status_code=401, detail="exact trusted ACP native Agent headers are required")
    depth_value = request.headers.get("x-byq-acp-depth")
    observation_id = request.headers.get("x-byq-acp-observation-id")
    if depth_value not in {"0", "1"}:
        raise HTTPException(status_code=422, detail="invalid exact ACP Agent depth")
    if not isinstance(observation_id, str) or re.fullmatch(r"[0-9a-f]{32}", observation_id) is None:
        raise HTTPException(status_code=422, detail="exact ACP market read ingress is required")
    identity = {"root_run_id": scope["root"], "runtime_boot_id": scope["boot_id"],
        "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
        "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
        "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
        "origin": request.headers.get("x-byq-acp-origin"), "depth": int(depth_value)}
    return scope, identity, observation_id


def _approved_agent_domain_request(
    approval_id: object, *, expected_action: str, expected_resource_type: str,
    expected_resource_id: str, context: dict[str, str],
) -> dict[str, object]:
    """Bind an Agent-origin domain approval to one exact owner/workspace resource."""
    approval = agent_store.get_approval(
        approval_id, trusted_owner=context["owner_principal"],
    )
    if (
        approval.get("status") != "approved"
        or approval.get("execution_outcome") != "authorized"
        or approval.get("action") != expected_action
        or approval.get("resource_type") != expected_resource_type
        or approval.get("resource_id") != expected_resource_id
        or approval.get("actor_principal") != context["actor_principal"]
        or approval.get("source_session_id") != context["session_id"]
        or (
            context.get("workspace_id") is not None
            and approval.get("run_workspace") != context["workspace_id"]
        )
        or not isinstance(approval.get("decision_by"), str)
    ):
        raise ValueError("agent approval does not authorize this exact domain action")
    return approval


def _require_agent_cancellation_approval(
    payload: object, *, expected_action: str, expected_resource_type: str,
    expected_resource_id: str, context: dict[str, str],
) -> dict[str, object]:
    """Require one durable grant before an Agent cancellation can mutate state."""
    if not isinstance(payload, dict) or set(payload) != {"agent_approval_id"}:
        raise HTTPException(status_code=422, detail="cancellation requires exactly agent_approval_id")
    try:
        return _approved_agent_domain_request(
            payload["agent_approval_id"],
            expected_action=expected_action,
            expected_resource_type=expected_resource_type,
            expected_resource_id=expected_resource_id,
            context=context,
        )
    except AgentPersistenceError as exc:
        raise HTTPException(status_code=503, detail="agent approval storage is unavailable") from exc
    except (AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized, ValueError) as exc:
        raise HTTPException(
            status_code=403,
            detail="agent approval does not authorize this exact cancellation",
        ) from exc


def _transition_args(payload: dict[str, Any]) -> tuple[object, object]:
    if set(payload) != {"target_status", "idempotency_key"}:
        raise ValueError("transition request has invalid fields")
    return payload["target_status"], payload["idempotency_key"]


def _owned_research_entity(entity_type: str, entity_id: object, context: dict[str, str]) -> dict[str, object]:
    reader = {"research_task": research_store.get_task, "experiment": research_store.get_experiment,
              "artifact": research_store.get_artifact}[entity_type]
    entity = reader(entity_id)
    if (entity.get("owner_principal") != context["owner_principal"]
            or entity.get("workspace_id") != context["workspace_id"]):
        raise ResearchNotFound("research entity not found")
    return entity


def _research_transition(
    entity_type: str,
    entity_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        entity = _owned_research_entity(entity_type, entity_id, context)
        if entity_type == "artifact" and entity.get("kind") in PRODUCER_OWNED_ARTIFACT_KINDS:
            raise HTTPException(status_code=403, detail="artifact lifecycle requires its typed domain producer")
        transition_payload = {key: value for key, value in payload.items() if key != "progress"}
        return research_store.transition(
            entity_type, entity_id, *_transition_args(transition_payload),
            progress=payload.get("progress"), require_completion_evidence=True,
        )
    return _research_call(operation)


@app.get("/v1/research/submissions/reconcile")
def reconcile_research_submission(
    request: Request, entity_type: str, idempotency_key: str, task_id: str | None = None,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.reconcile_submission(
        entity_type, idempotency_key, task_id=task_id,
        trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.post('/v1/research/submission-watches', status_code=201)
def register_research_submission_watch(payload: dict[str, Any], request: Request):
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.register_submission_watch(payload, trusted_context=context))


@app.get('/v1/research/submission-watches/{watch_id}')
def get_research_submission_watch(watch_id: str, request: Request):
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.get_submission_watch(watch_id, trusted_context=context))


@app.get('/v1/product/research/submission-watches/{conversation_id}')
def list_research_submission_watches(conversation_id: str, request: Request):
    context = _continuation_consumer_context(request)
    return _research_call(lambda: research_store.list_submission_watches(conversation_id, trusted_context=context))


@app.post('/internal/research-receipts/{conversation_id}/reconcile')
def consume_research_submission_watches(conversation_id: str, payload: dict[str, Any], request: Request):
    context = _continuation_consumer_context(request)
    if set(payload) == {"session_id", "trace_id", "training_approval_id"}:
        _require_gateway_service_bearer(request)
        if not all(isinstance(value, str) and value for value in payload.values()):
            raise HTTPException(status_code=422, detail="invalid approval delivery identity")
        return _research_call(lambda: {"training_receipts": agent_store.pending_training_receipts(
            conversation_id, trusted_context={**context, **payload}, approval_id=payload["training_approval_id"])})
    if set(payload) != {'session_id','trace_id'} or any(not isinstance(v,str) or not v for v in payload.values()):
        raise HTTPException(status_code=422, detail='exact receipt conversation identity required')
    scoped = {**context, **payload}

    def reconcile():
        checked = research_store.consume_submission_watches(conversation_id, trusted_context=scoped)
        pending = research_store.has_pending_submission_watches(conversation_id, trusted_context=scoped)
        training = agent_store.pending_training_receipts(conversation_id, trusted_context=scoped)
        return {'checked': checked, 'pending': pending, 'training_receipts': training}

    return _research_call(reconcile)


@app.post("/v1/research/tasks", status_code=201)
def create_research_task(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        if payload.get("owner_principal") != context["owner_principal"]:
            raise ValueError("research task owner must match trusted context")
        return research_store.create_task(payload, trusted_context=context)

    return _research_call(operation)


@app.get("/v1/research/tasks/{task_id}")
def get_research_task(task_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        task = research_store.get_task(task_id)
        if task["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("research task not found")
        return {**task, "handoff": research_store.get_task_handoff(task_id, trusted_context=context)}

    return _research_call(operation)


@app.get("/v1/research/tasks/{task_id}/handoff")
def get_research_task_handoff(task_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.get_task_handoff(task_id, trusted_context=context))


@app.get("/v1/research/tasks/{task_id}/continuation-permission")
def get_research_continuation_permission(task_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.get_continuation_permission(task_id, trusted_context=context))


@app.post("/v1/research/tasks/{task_id}/continuation-permission", status_code=201)
def create_research_continuation_permission(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.create_continuation_permission(task_id, payload, trusted_context=context))


@app.post("/v1/research/tasks/{task_id}/continuation-permission/revoke")
def revoke_research_continuation_permission(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation():
        if set(payload) != {"grant_version"}:
            raise ValueError("exact continuation grant version required")
        return research_store.revoke_continuation_permission(task_id, grant_version=payload["grant_version"], trusted_context=context)
    return _research_call(operation)


def _product_approval_context(request: Request) -> dict[str, str]:
    context = _required_agent_context(request, include_workspace=True)
    if context["actor_principal"] != context["owner_principal"] or context["actor_principal"].startswith("byq-product-agent-"):
        raise HTTPException(status_code=403, detail="human Product owner approval is required")
    return context


def _product_approval_record(envelope: dict[str, object]) -> dict[str, object]:
    if (envelope.get("schema_version") != "byq-product-approval-request.v1"
            or not isinstance(envelope.get("request"), dict)):
        raise RuntimeError("Product approval store returned an invalid request envelope")
    return envelope["request"]


def _observe_product_approval_fact(record: dict[str, object], context: dict[str, str]) -> tuple[str, str | None, dict[str, object] | None, str | None]:
    """Read the exact domain fact without changing either domain or request state."""
    if record.get("request_type") == "continuation_consent":
        snapshot = research_store.get_continuation_permission_snapshot_readonly(
            str(record["task_id"]), trusted_context=context)
        ledger = snapshot["ledger"]
        permission = snapshot["view"]
        if not isinstance(ledger, dict):
            return "missing", "domain_fact_missing", None, None
        matches = (ledger.get("idempotency_key") == f"product-approval-{record['request_id']}"
            and ledger.get("execution_profile") == record.get("execution_profile")
            and ledger.get("request_limits") == record.get("request_limits")
            and ledger.get("confirmed_artifact_ids") == record.get("confirmed_artifact_ids")
            and ledger.get("confirmed_artifacts") == record.get("confirmed_artifacts")
            and ledger.get("max_turns") == record.get("max_turns")
            and ledger.get("valid_seconds") == record.get("valid_seconds")
            and ledger.get("turn_timeout_seconds") == record.get("turn_timeout_seconds")
            and ledger.get("conversation_id") == record.get("conversation_id")
            and ledger.get("owner_principal") == context["owner_principal"]
            and ledger.get("workspace_id") == context["workspace_id"])
        return ("confirmed", None, permission, None) if matches else ("mismatch", "domain_fact_mismatch", None, None)

    artifact = research_store.get_product_approval_domain_artifact(str(record["request_id"]),
        owner=context["owner_principal"], workspace=context["workspace_id"])
    if artifact is None:
        return "missing", "domain_fact_missing", None, None
    if artifact.get("status") != "validated":
        return "draft", "domain_fact_draft", None, None
    kind = "strategy_approval" if record["request_type"] == "strategy_version" else "ml_strategy_approval"
    target_field = "strategy_version_artifact_id" if kind == "strategy_approval" else "ml_strategy_artifact_id"
    content = artifact.get("content")
    source_version = research_store.get_artifact(str(record.get("resource_artifact_id")))
    expected_decision = record.get("decision")
    matches = (artifact.get("kind") == kind and isinstance(content, dict)
        and content.get("decision") == expected_decision
        and content.get("execution_authorized") is (expected_decision == "approved")
        and content.get(target_field) == record.get("resource_artifact_id")
        and content.get("reviewer_principal") == record.get("decision_by")
        and content.get("rationale") == record.get("rationale")
        and artifact.get("lineage") == [
            {"kind": "research_task", "id": record.get("task_id")},
            {"kind": "artifact", "id": record.get("resource_artifact_id")},
        ]
        and source_version is not None and source_version.get("status") == "validated"
        and source_version.get("owner_principal") == context["owner_principal"]
        and source_version.get("workspace_id") == context["workspace_id"]
        and source_version.get("content_sha256") == record.get("content_sha256"))
    return ("confirmed", None, None, str(artifact["artifact_id"])) if matches else ("mismatch", "domain_fact_mismatch", None, None)


def _observe_product_approval_response(envelope: dict[str, object], context: dict[str, str]) -> dict[str, object]:
    record = _product_approval_record(envelope)
    if (record.get("status") not in {"decision_recorded", "outcome_unknown", "needs_attention"}
            or (record.get("decision") == "rejected" and record.get("request_type") == "continuation_consent")):
        return envelope
    try:
        state, _code, _permission, _artifact = _observe_product_approval_fact(record, context)
    except (ValueError, ResearchNotFound):
        state = "unavailable"
    return {**envelope, "request": {**record, "observed_state": state}}


def _settle_product_approval_reconciliation(envelope: dict[str, object], context: dict[str, str]) -> dict[str, object]:
    record = _product_approval_record(envelope)
    if record.get("status") not in {"decision_recorded", "outcome_unknown", "needs_attention"}:
        return envelope
    if record.get("decision") == "rejected" and record.get("request_type") == "continuation_consent":
        return research_store.finish_product_approval_decision(str(record["request_id"]), owner=context["owner_principal"],
            workspace=context["workspace_id"], status="rejected")
    if record.get("decision") not in {"approved", "rejected"}:
        return envelope
    try:
        state, code, permission, artifact_id = _observe_product_approval_fact(record, context)
    except (ValueError, ResearchNotFound):
        state, code, permission, artifact_id = "unavailable", "domain_scope_unavailable", None, None
    if state == "confirmed":
        result = research_store.finish_product_approval_decision(str(record["request_id"]), owner=context["owner_principal"],
            workspace=context["workspace_id"], status=str(record["decision"]), domain_artifact_id=artifact_id,
            permission=permission)
    else:
        result = research_store.finish_product_approval_decision(str(record["request_id"]), owner=context["owner_principal"],
            workspace=context["workspace_id"], status="needs_attention", materialization_error_code=code or "domain_fact_mismatch")
    return {**result, "request": {**_product_approval_record(result), "observed_state": state}}


@app.post("/v1/product/research/approval-requests", status_code=201)
def create_product_approval_request(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _product_approval_context(request)
    return _research_call(lambda: research_store.create_product_approval_request(
        validate_product_approval_request(payload), owner=context["owner_principal"], workspace=context["workspace_id"]))


@app.get("/v1/product/research/approval-requests")
def list_product_approval_requests(request: Request, status: str = "pending", limit: int = 50, offset: int = 0) -> dict[str, object]:
    context = _product_approval_context(request)
    return _research_call(lambda: research_store.list_product_approval_requests(
        owner=context["owner_principal"], workspace=context["workspace_id"], status=status, limit=limit, offset=offset))


@app.get("/v1/product/research/approval-requests/by-key/{request_key}")
def get_product_approval_request_by_key(request_key: str, request: Request) -> dict[str, object]:
    context = _product_approval_context(request)
    envelope = _research_call(lambda: research_store.get_product_approval_request_by_key(
        request_key, owner=context["owner_principal"], workspace=context["workspace_id"]))
    return _observe_product_approval_response(envelope, context)


@app.get("/v1/product/research/approval-requests/{request_id}")
def get_product_approval_request(request_id: str, request: Request) -> dict[str, object]:
    context = _product_approval_context(request)
    envelope = _research_call(lambda: research_store.get_product_approval_request(
        request_id, owner=context["owner_principal"], workspace=context["workspace_id"]))
    return _observe_product_approval_response(envelope, context)


@app.post("/v1/product/research/approval-requests/{request_id}/reconcile")
def reconcile_product_approval_request(request_id: str, request: Request) -> dict[str, object]:
    context = _product_approval_context(request)
    envelope = _research_call(lambda: research_store.get_product_approval_request(
        request_id, owner=context["owner_principal"], workspace=context["workspace_id"]))
    return _settle_product_approval_reconciliation(envelope, context)


@app.post("/v1/product/research/approval-requests/{request_id}/decision")
def decide_product_approval_request(request_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _product_approval_context(request)
    try:
        decision = validate_product_approval_decision(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        envelope, claimed = research_store.claim_product_approval_decision(request_id,
            owner=context["owner_principal"], workspace=context["workspace_id"], decision=decision["decision"],
            decision_key=decision["decision_key"], rationale=decision["rationale"], actor=context["actor_principal"])
    except ProductApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProductApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    record = _product_approval_record(envelope)
    if decision["decision"] == "rejected" and record["request_type"] == "continuation_consent":
        return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
            workspace=context["workspace_id"], status="rejected")
    if not claimed:
        return envelope
    body = record
    domain_key = f"product-approval-{request_id}"
    try:
        if record["request_type"] == "continuation_consent":
            research_store.create_continuation_permission(record["task_id"], {
                "idempotency_key": domain_key,
                "execution_profile_id": body["execution_profile_id"],
                "confirmed_artifact_ids": body["confirmed_artifact_ids"],
            }, trusted_context=context, expected_frozen_request={
                "idempotency_key": domain_key, "task_id": record["task_id"],
                "owner_principal": record["owner_principal"], "workspace_id": record["workspace_id"],
                "conversation_id": record["conversation_id"],
                "execution_profile": body["execution_profile"], "request_limits": body["request_limits"],
                "confirmed_artifact_ids": body["confirmed_artifact_ids"],
                "confirmed_artifacts": body["confirmed_artifacts"], "max_turns": body["max_turns"],
                "valid_seconds": body["valid_seconds"], "turn_timeout_seconds": body["turn_timeout_seconds"],
            })
        elif record["request_type"] == "strategy_version":
            create_strategy_approval({"task_id": record["task_id"], "strategy_version_artifact_id": record["resource_artifact_id"],
                "decision": decision["decision"], "reviewer_principal": context["actor_principal"],
                "rationale": decision["rationale"], "trace_id": context["trace_id"],
                "idempotency_key": domain_key}, request)
        else:
            create_ml_strategy_approval({"task_id": record["task_id"], "ml_strategy_artifact_id": record["resource_artifact_id"],
                "decision": decision["decision"], "rationale": decision["rationale"], "trace_id": context["trace_id"],
                "idempotency_key": domain_key}, request)
    except HTTPException as exc:
        if 400 <= exc.status_code < 500:
            code = {409: "domain_conflict", 422: "domain_validation_failed"}.get(
                exc.status_code, "domain_request_rejected")
            return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
                workspace=context["workspace_id"], status="needs_attention", materialization_error_code=code)
        return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
            workspace=context["workspace_id"], status="outcome_unknown")
    except ValueError:
        return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
            workspace=context["workspace_id"], status="needs_attention",
            materialization_error_code="domain_validation_failed")
    except ResearchNotFound:
        return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
            workspace=context["workspace_id"], status="needs_attention",
            materialization_error_code="domain_scope_unavailable")
    except (ResearchPersistenceError, SQLAlchemyError):
        return research_store.finish_product_approval_decision(request_id, owner=context["owner_principal"],
            workspace=context["workspace_id"], status="outcome_unknown")
    return _settle_product_approval_reconciliation(envelope, context)


@app.get("/v1/research/tasks/{task_id}/execution-plan")
def get_research_execution_plan(task_id: str, request: Request) -> dict[str, object]:
    # Read-only plan projection. ADR-0108 adds exactly one foreground write
    # surface (POST, below) that reuses the closed store seam with owner/workspace
    # from the trusted context. Plan ADVANCE remains an internal reducer seam, so
    # a model still cannot choose workflow next_state.
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.get_execution_plan(task_id, trusted_context=context))


@app.post("/v1/research/tasks/{task_id}/execution-plan", status_code=201)
def create_research_execution_plan(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    # ADR-0108 foreground Product plan creation (maintainer-accepted). Owner and
    # workspace are derived from the trusted context (never caller-supplied); the
    # caller supplies only the closed create request (idempotency key + explicit
    # domain references). `create_execution_plan` rejects a continuation grant,
    # foreign references, a caller-forged conversation and idempotency conflicts;
    # the plan result transaction remains the unique advance.
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.create_execution_plan(
        task_id, payload, trusted_context=context))


@app.get("/v1/research/tasks/{task_id}/stage-input")
def get_research_stage_input(task_id: str, request: Request) -> dict[str, object]:
    # ADR-0085 P3 exposes ONLY a bounded, read-only research-judgment stage
    # input. The proposal is committed through the named server-side seam, never
    # through a generic plan/proposal write route, so a model cannot choose the
    # workflow next action.
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.get_research_stage_input(task_id, trusted_context=context))


@app.get("/v1/research/tasks")
def list_research_tasks(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _research_call(lambda: research_store.list_tasks(owner_principal=context["owner_principal"]))


@app.post("/v1/research/tasks/{task_id}/transitions")
def transition_research_task(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _research_transition("research_task", task_id, payload, request)


@app.post("/v1/research/experiments", status_code=201)
def create_experiment(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        _owned_research_entity("research_task", payload.get("task_id"), context)
        return research_store.create_experiment(payload)
    return _research_call(operation)


@app.get("/v1/research/experiments/{experiment_id}")
def get_experiment(experiment_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        experiment = research_store.get_experiment(experiment_id)
        if experiment["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("experiment not found")
        return experiment

    return _research_call(operation)


@app.get("/v1/research/experiments")
def list_experiments(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _research_call(lambda: research_store.list_experiments(owner_principal=context["owner_principal"]))


@app.post("/v1/research/experiments/{experiment_id}/transitions")
def transition_experiment(experiment_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _research_transition("experiment", experiment_id, payload, request)


@app.post("/v1/research/artifacts", status_code=201)
def create_artifact(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        _owned_research_entity("research_task", payload.get("task_id"), context)
        if isinstance(payload.get("kind"), str) and payload["kind"].strip() in PRODUCER_OWNED_ARTIFACT_KINDS:
            raise HTTPException(status_code=403, detail="artifact kind requires its typed domain producer")
        return research_store.create_artifact(
            payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        )
    return _research_call(operation)


@app.post("/v1/research/web-evidence", status_code=201)
def create_web_research_evidence(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Promote bounded search evidence through the trusted BYQ domain boundary."""

    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        allowed = {"task_id", "experiment_id", "content", "lineage", "idempotency_key"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(unknown)}")
        task = research_store.get_task(payload.get("task_id"))
        if task["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("research task not found")
        artifact_payload = {
            **payload,
            "kind": "web_research_evidence",
            "trace_id": context["trace_id"],
        }
        return research_store.create_artifact(artifact_payload)

    return _research_call(operation)


@app.post("/v1/research/web-evidence-records", status_code=201)
def create_web_research_evidence_record(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Atomically create a ResearchTask and its bounded web-evidence Artifact."""

    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        return research_store.create_web_evidence_record(
            {
                **payload,
                "owner_principal": context["owner_principal"],
                "trace_id": context["trace_id"],
            }, trusted_context=context,
        )

    return _research_call(operation)


@app.get("/v1/research/artifacts/{artifact_id}")
def get_artifact(artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        artifact = research_store.get_artifact(artifact_id)
        if (
            artifact["owner_principal"] != context["owner_principal"]
            or artifact["workspace_id"] != context["workspace_id"]
        ):
            raise ResearchNotFound("artifact not found")
        return artifact

    return _research_call(operation)


@app.get("/v1/research/artifacts/{artifact_id}/reference")
def get_artifact_reference(artifact_id: str, request: Request) -> dict[str, object]:
    """Return an owner/workspace-bound Artifact identity without stored content."""
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        artifact = research_store.get_artifact(artifact_id)
        if (
            artifact["owner_principal"] != context["owner_principal"]
            or artifact["workspace_id"] != context["workspace_id"]
        ):
            raise ResearchNotFound("artifact not found")
        return project_artifact(artifact)

    return _research_call(operation)


@app.get("/v1/research/artifacts")
def list_artifacts(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: research_store.list_artifacts(
        owner_principal=context["owner_principal"], workspace_id=context["workspace_id"],
    ))


@app.post("/v1/research/factors/compute", status_code=201)
def compute_research_factor(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation(data, connection) -> dict[str, object]:
        try:
            job = factor_job_store.create(
                data, trusted_owner=context["owner_principal"],
                trusted_workspace=context["workspace_id"], _connection=connection,
            )
            return {"job": job}
        except FactorValidationError as error:
            if connection is not None:
                raise DomainValidationRejected("factor validation failed", validation_error=error) from error
            raise

    return _research_call(lambda: _domain_validation_operation(request, payload, context,
        "byq_factor_compute", operation))


@app.get("/v1/research/factor-jobs/{job_id}")
def get_research_factor_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        job = factor_job_store.get(
            job_id=job_id, trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("factor job not found")
        return {"job": job}
    return _research_call(operation)


@app.get("/v1/research/factor-jobs")
def find_research_factor_job(task_id: str, idempotency_key: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        job = factor_job_store.get(
            task_id=task_id, idempotency_key=idempotency_key,
            trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("factor job not found")
        return {"job": job}
    return _research_call(operation)


@app.post("/v1/research/factor-jobs/{job_id}/cancel")
def cancel_research_factor_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = factor_job_store.cancel(
            job_id, trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("factor job not found")
        return {"job": job}

    return _research_call(operation)


@app.post("/v1/research/optimization-jobs", status_code=202)
def create_research_optimization_job(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Queue a comparison of completed backtests with explicit parameter records."""
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        supplied_trace = payload.get("trace_id")
        if supplied_trace is not None and supplied_trace != context["trace_id"]:
            raise HTTPException(status_code=401, detail="trace_id does not match trusted runtime context")
        normalized = {**payload, "trace_id": context["trace_id"]}
        job = optimization_job_store.create(
            normalized, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        )
        return {"job": job, "business_job": project_business_job("OPTIMIZATION", job)}

    return _optimization_call(operation)


@app.get("/v1/research/optimization-jobs/{job_id}")
def get_research_optimization_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = optimization_job_store.get(
            job_id=job_id, trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("optimization job not found")
        return {"job": job, "business_job": project_business_job("OPTIMIZATION", job)}

    return _optimization_call(operation)


@app.get("/v1/research/optimization-jobs")
def find_research_optimization_job(
    request: Request, task_id: str, idempotency_key: str,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = optimization_job_store.get(
            task_id=task_id, idempotency_key=idempotency_key,
            trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("optimization job not found")
        return {"job": job, "business_job": project_business_job("OPTIMIZATION", job)}

    return _optimization_call(operation)


@app.post("/v1/research/optimization-jobs/{job_id}/cancel")
def cancel_research_optimization_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = optimization_job_store.cancel(
            job_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        )
        if job is None:
            raise ResearchNotFound("optimization job not found")
        return {"job": job, "business_job": project_business_job("OPTIMIZATION", job)}

    return _optimization_call(operation)


def _domain_validation_operation(request, payload, context, action, operation):
    if context["actor_principal"] == context["owner_principal"]:
        # Existing human Product path: no invented AgentRun or correction debit.
        return operation(payload, None)
    if context["actor_principal"] != "byq-product-agent-" + context["session_id"]:
        raise HTTPException(status_code=403, detail="registered Product agent required")
    claim = _agent_call(lambda: agent_store.claim_domain_call(action, payload,
        trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        trusted_session_id=context["session_id"], trusted_trace_id=context["trace_id"],
        trusted_generation=context["dsh_run_id"], trusted_root=request.headers.get("x-byq-root-run-id"),
        trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"),
        trusted_acp_observation_id=request.headers.get("x-byq-acp-observation-id")))
    data = {key: value for key, value in payload.items() if key != "agent_run_id"}
    data["trace_id"] = context["trace_id"]
    result = _agent_call(lambda: agent_store.execute_domain_call(claim, lambda connection: operation(data, connection)))
    if result["state"] == "succeeded":
        return result["result"]
    pending = result.get("reason") == "call_evidence_pending"
    raise HTTPException(status_code=425 if pending else 422 if result["state"] == "correctable_failure" else 409,
        detail={"schema_version": "domain-call-admission.v1", **result})


@app.post("/internal/domain-validation/schema-rejection")
def record_domain_schema_rejection(payload: dict[str, Any], request: Request):
    context = _required_agent_context(request, include_workspace=True)
    if (set(payload) != {"action", "arguments"} or context["actor_principal"] == context["owner_principal"]):
        raise HTTPException(status_code=422, detail="private agent schema rejection required")
    def rejected(data, connection):
        raise DomainValidationRejected("official MCP schema rejected this request")
    return _domain_validation_operation(request, payload["arguments"], context, payload["action"], rejected)


@app.post("/v1/research/strategies/validate", status_code=201)
def validate_strategy_draft(payload: dict[str, Any], http_request: Request) -> dict[str, object]:
    context = _required_agent_context(http_request, include_workspace=True)

    def operation(data, connection) -> dict[str, object]:
        strategy_request = _strategy_payload(
            data,
            {"task_id", "experiment_id", "strategy", "trace_id", "idempotency_key"},
        )
        task = research_store.get_task(strategy_request.get("task_id"))
        if task["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("research task not found")
        try:
            prepared = prepare_strategy(strategy_request.get("strategy"))
        except ValueError as error:
            if connection is not None:
                raise DomainValidationRejected("strategy validation failed", validation_error=error) from error
            raise
        artifact = research_store.create_artifact(
            {
                "task_id": strategy_request.get("task_id"),
                "experiment_id": strategy_request.get("experiment_id"),
                "kind": "strategy_draft",
                "content": strategy_draft_content(prepared),
                "lineage": [],
                "trace_id": strategy_request.get("trace_id"),
                "idempotency_key": strategy_request.get("idempotency_key"),
            }, _connection=connection,
        )
        if artifact["status"] == "draft":
            artifact = research_store.transition(
                "artifact",
                artifact["artifact_id"],
                "validated",
                f"strategy-draft-validate-{prepared['version_id']}",
                _connection=connection,
            )
        return {"strategy": prepared["snapshot"], "validation": prepared["validation"], "artifact": artifact}

    return _research_call(lambda: _domain_validation_operation(http_request, payload, context,
        "byq_strategy_validate", operation))


@app.post("/v1/research/strategies/versions", status_code=201)
def create_strategy_version(payload: dict[str, Any], http_request: Request) -> dict[str, object]:
    context = _required_agent_context(http_request, include_workspace=True)

    def operation(data, connection) -> dict[str, object]:
        strategy_request = _strategy_payload(
            data,
            {"task_id", "experiment_id", "draft_artifact_id", "trace_id", "idempotency_key"},
        )
        draft = research_store.get_artifact(strategy_request.get("draft_artifact_id"))
        if draft["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("strategy draft not found")
        if draft["kind"] != "strategy_draft":
            raise ValueError("draft_artifact_id must reference a strategy_draft artifact")
        if draft["task_id"] != strategy_request.get("task_id"):
            raise ValueError("draft artifact does not belong to task_id")
        draft_content = draft["content"]
        if not isinstance(draft_content, dict):
            raise ValueError("strategy draft content is invalid")
        prepared = prepare_strategy(draft_content.get("snapshot"))
        if draft_content.get("validation") != prepared["validation"]:
            raise ValueError("strategy draft validation evidence does not match its snapshot")
        version_content = strategy_version_content(prepared)
        artifact = research_store.create_content_addressed_artifact({
            "task_id": strategy_request.get("task_id"),
            "experiment_id": strategy_request.get("experiment_id"),
            "kind": "strategy_version", "content": version_content,
            "lineage": [{"kind": "artifact", "id": draft["artifact_id"]}],
            "trace_id": strategy_request.get("trace_id"),
            "idempotency_key": strategy_request.get("idempotency_key"),
        }, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"], _connection=connection)
        if artifact["status"] == "draft":
            artifact = research_store.transition(
                "artifact",
                artifact["artifact_id"],
                "validated",
                f"strategy-version-validate-{prepared['version_id']}",
                _connection=connection,
            )
        return {
            "strategy_version": version_content,
            "artifact": artifact,
            "source_draft_artifact_id": draft["artifact_id"],
        }

    return _research_call(lambda: _domain_validation_operation(http_request, payload, context,
        "byq_strategy_version_create", operation))


@app.post("/v1/research/strategies/approvals", status_code=201)
def create_strategy_approval(payload: dict[str, Any], http_request: Request) -> dict[str, object]:
    context = _required_agent_context(http_request, include_workspace=True)

    def operation() -> dict[str, object]:
        request = _strategy_payload(
            payload,
            {
                "task_id", "experiment_id", "strategy_version_artifact_id", "reviewer_principal",
                "decision", "rationale", "trace_id", "idempotency_key", "agent_approval_id",
            },
        )
        version_artifact = research_store.get_artifact(request.get("strategy_version_artifact_id"))
        if (
            version_artifact["owner_principal"] != context["owner_principal"]
            or version_artifact.get("workspace_id") != context["workspace_id"]
        ):
            raise ResearchNotFound("strategy version not found")
        if version_artifact["kind"] != "strategy_version":
            raise ValueError("strategy_version_artifact_id must reference a strategy_version artifact")
        if version_artifact["task_id"] != request.get("task_id"):
            raise ValueError("strategy version artifact does not belong to task_id")
        if version_artifact["status"] != "validated":
            raise ValueError("strategy version must be validated before approval")
        version_content = validate_version_content(version_artifact["content"])
        agent_approval_id = request.get("agent_approval_id")
        reviewer = request.get("reviewer_principal")
        is_product_agent = context["actor_principal"].startswith("byq-product-agent-")
        if is_product_agent and agent_approval_id is None:
            raise HTTPException(
                status_code=403,
                detail="Agent strategy approval requires an exact approved agent_approval_id",
            )
        if agent_approval_id is not None:
            try:
                linked = _approved_agent_domain_request(
                    agent_approval_id,
                    expected_action="byq_strategy_approve",
                    expected_resource_type="strategy_version",
                    expected_resource_id=str(version_artifact["artifact_id"]),
                    context=context,
                )
            except AgentPersistenceError as exc:
                raise HTTPException(status_code=503, detail="agent approval storage is unavailable") from exc
            except (AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized, ValueError) as exc:
                raise HTTPException(
                    status_code=403,
                    detail="agent approval does not authorize this exact strategy approval",
                ) from exc
            reviewer = linked["decision_by"]
        elif reviewer != context["actor_principal"]:
            raise ValueError("reviewer_principal must match the trusted product actor")
        if not isinstance(reviewer, str) or not reviewer.strip() or len(reviewer.strip()) > 128:
            raise ValueError("reviewer_principal must be a non-empty string")
        decision = request.get("decision")
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be approved or rejected")
        if agent_approval_id is not None and decision != "approved":
            raise ValueError("approved Agent request cannot materialize a rejected strategy decision")
        rationale = request.get("rationale", "")
        if not isinstance(rationale, str) or len(rationale) > 4000:
            raise ValueError("rationale must be a string of at most 4000 characters")
        approval_content = {
            "schema_version": "strategy-approval-v1",
            "strategy_version_id": version_content["version_id"],
            "strategy_version_artifact_id": version_artifact["artifact_id"],
            "decision": decision,
            "reviewer_principal": reviewer.strip(),
            "rationale": rationale,
            "execution_authorized": decision == "approved",
            "execution_outcome": "not_started",
        }
        approval = research_store.create_artifact(
            {
                "task_id": request.get("task_id"),
                "experiment_id": request.get("experiment_id"),
                "kind": "strategy_approval",
                "content": approval_content,
                "lineage": [{"kind": "artifact", "id": version_artifact["artifact_id"]}],
                "trace_id": request.get("trace_id"),
                "idempotency_key": request.get("idempotency_key"),
            }
        )
        if approval["status"] == "draft":
            approval = research_store.transition(
                "artifact",
                approval["artifact_id"],
                "validated",
                f"strategy-approval-validate-{request.get('idempotency_key')}",
            )
        return {"approval": approval_content, "artifact": approval}

    return _research_call(operation)


@app.get("/v1/research/strategies/versions/{artifact_id}/export")
def export_strategy_version_artifact(artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        artifact = research_store.get_artifact(artifact_id)
        if artifact["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("strategy version not found")
        if artifact["kind"] != "strategy_version":
            raise ValueError("artifact is not a strategy_version")
        exported = export_strategy_version(artifact["content"])
        return {
            "strategy_version_id": exported["version_id"],
            "content_sha256": artifact["content_sha256"],
            "export": exported,
        }

    return _research_call(operation)


def _ml_agent_artifact_projection(artifact: dict[str, Any]) -> dict[str, object] | None:
    kind = artifact.get("kind")
    allowed = {
        "ml_strategy_version": {
            "schema_version", "version_id", "name", "learner", "feature_set", "target",
            "split", "learner_parameters", "signal_policy", "validation_plan", "portfolio_policy",
            "development_window", "prediction_window", "capability_lock", "runtime_lock",
            "regime", "routing_policy", "experts",
        },
        "ml_strategy_approval": {
            "schema_version", "ml_strategy_version_id", "ml_strategy_artifact_id",
            "decision", "rationale", "execution_authorized", "execution_outcome",
        },
        "ml_model": {
            "schema_version", "training_run_id", "strategy_version_artifact_id",
            "feature_snapshot_artifact_id", "stock_pool_snapshot_id", "split",
            "feature_order", "best_iteration", "metrics", "counts", "runtime_lock",
            "runtime_identity", "content_sha256", "learner_profile", "validation_plan", "folds",
            "selection_rule", "capability_lock", "development_window", "prediction_window",
            "expert_key", "training_regimes", "coverage",
        },
        "ml_model_bundle": {
            "schema_version", "strategy_version_artifact_id", "feature_snapshot_artifact_id",
            "regime_snapshot_artifact_id", "stock_pool_snapshot_id", "training_run_id",
            "routing_policy", "experts", "prediction_window", "content_sha256",
        },
        "ml_regime_snapshot": {
            "schema_version", "definition", "benchmark_symbol", "lookback_sessions", "counts",
            "content_sha256",
        },
        "ml_prediction_snapshot": {
            "schema_version", "model_artifact_id", "stock_pool_snapshot_id",
            "prediction_split", "runtime_lock", "runtime_identity", "counts",
            "content_sha256", "mode", "model_bundle_artifact_id",
            "regime_snapshot_artifact_id", "prediction_window",
        },
        "signal_snapshot": {
            "schema_version", "strategy_version_id", "strategy_version_artifact_id",
            "execution", "source", "content_sha256",
        },
    }
    if kind not in allowed:
        return None
    content = artifact.get("content")
    safe_content = (
        {key: value for key, value in content.items() if key in allowed[str(kind)]}
        if isinstance(content, dict) else {}
    )
    return {
        "artifact_id": artifact.get("artifact_id"),
        "task_id": artifact.get("task_id"),
        "kind": kind,
        "status": artifact.get("status"),
        "content_sha256": artifact.get("content_sha256"),
        "created_at": artifact.get("created_at"),
        "content": safe_content,
    }


def _approved_ml_strategy_artifact(
    *, owner_principal: str, workspace_id: str, strategy_artifact_id: str
) -> str | None:
    artifact = research_store.get_ml_strategy_approval(
        owner_principal=owner_principal,
        workspace_id=workspace_id,
        ml_strategy_artifact_id=strategy_artifact_id,
    )
    return None if artifact is None else str(artifact["artifact_id"])


@app.get("/v1/research/ml/capabilities")
def get_ml_capabilities(request: Request) -> dict[str, object]:
    _required_agent_context(request, include_workspace=True)
    return ml_capability_catalog()


def _ml_workspace_options(context: dict[str, str]) -> dict[str, object]:
    tasks = [
        task for task in research_store.list_tasks(owner_principal=context["owner_principal"])["tasks"]
        if task.get("workspace_id") == context["workspace_id"]
    ]
    raw_pools = paper_store.list_pools(
        trusted_owner=context["owner_principal"], limit=100, offset=0
    )["pools"]
    raw_pools = [pool for pool in raw_pools if pool.get("workspace_id") == context["workspace_id"]]
    return {
        "tasks": [
            {key: task.get(key) for key in ("task_id", "title", "status", "created_at")}
            for task in tasks[:100]
        ],
        "pools": [
            {key: pool.get(key) for key in (
                "pool_id", "name", "pool_type", "status", "current_snapshot_id", "member_count",
            )}
            for pool in raw_pools
        ],
    }


def _unavailable_ml_recommendation(
    *, horizon_sessions: int, reason: str, window_start: str | None = None,
    window_end: str | None = None, continuous_history_verified: bool = False,
    mode: str = "compatible",
) -> dict[str, object]:
    return {
        "recommendation": {
            "state": "unavailable", "reason": reason, "mode": mode,
            "horizon_sessions": horizon_sessions, "counts": None,
            "window_start": window_start, "window_end": window_end,
            "continuous_history_verified": continuous_history_verified,
            "minimum_samples_verified": False, "training_quality_verified": False,
        },
        "recommended_dates": None,
    }


def _recommend_ml_pool_dates(
    *, pool: dict[str, object], snapshot: dict[str, object], reference: dict[str, object],
    horizon_sessions: int, mode: str = "compatible",
    validation_parameters: dict[str, object] | None = None,
) -> dict[str, object]:
    if mode == "regime":
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="unsupported_mode", mode=mode,
        )
    if reference.get("state") != "observed_bounds":
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="no_common_history", mode=mode,
        )
    members = snapshot.get("members")
    if not isinstance(members, list):
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="no_common_history", mode=mode,
        )
    symbols = sorted(str(item.get("symbol", "")).strip().upper()
                     for item in members if isinstance(item, dict))
    symbols = [symbol for symbol in symbols if symbol]
    if (
        not symbols or len(symbols) != len(members)
        or len(symbols) != int(reference.get("member_count") or 0)
    ):
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="no_common_history", mode=mode,
        )
    max_sessions = MAX_REQUIRED_CELLS // len(symbols)
    minimum_sessions = (
        20 + horizon_sessions + (20 + len(symbols) - 1) // len(symbols)
        + horizon_sessions + (5 + len(symbols) - 1) // len(symbols) + 1
    )
    if max_sessions < minimum_sessions:
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="inspection_limit", mode=mode,
        )

    try:
        first_observed = datetime.strptime(str(reference["observed_start_date"]), "%Y%m%d")
        last_observed = datetime.strptime(str(reference["observed_end_date"]), "%Y%m%d")
        if (last_observed - first_observed).days > 400:
            if mode != "walk_forward":
                return _unavailable_ml_recommendation(
                    horizon_sessions=horizon_sessions, reason="inspection_limit", mode=mode,
                    window_start=first_observed.strftime("%Y%m%d"),
                    window_end=last_observed.strftime("%Y%m%d"),
                )
            # Bound rolling recommendation work to the latest 401 calendar
            # days while retaining the full-history reference above. Readiness
            # still verifies every open session and member bar in this suffix.
            first_observed = last_observed - timedelta(days=400)
        available_sessions = market_data_store.list_open_trading_sessions(
            first_observed.strftime("%Y%m%d"), last_observed.strftime("%Y%m%d"),
        )
    except (KeyError, TypeError, ValueError):
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="calendar_incomplete", mode=mode,
        )
    if not available_sessions:
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="calendar_incomplete", mode=mode,
        )
    window_start = first_observed.strftime("%Y%m%d")
    window_end = last_observed.strftime("%Y%m%d")
    if len(available_sessions) > max_sessions or len(symbols) * len(available_sessions) > MAX_REQUIRED_CELLS:
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="inspection_limit", mode=mode,
            window_start=window_start, window_end=window_end,
        )

    master = security_master_store.latest_snapshot()
    if master is None:
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="data_not_ready",
            window_start=window_start, window_end=window_end, mode=mode,
        )
    try:
        declared, _membership_mode = _ml_pool_market_scope(pool, snapshot)
        requirement = market_readiness_store.requirement(
            symbols=symbols, start_date=window_start, end_date=window_end,
            membership_fingerprint=str(snapshot["membership_fingerprint"]),
            security_master_snapshot_id=str(master["snapshot_id"]),
            data_requirements=declared,
        )
        readiness = market_readiness_store.assess(requirement)
    except ValueError as error:
        reason = "inspection_limit" if "50000 symbol-session cells" in str(error) else "data_not_ready"
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason=reason,
            window_start=window_start, window_end=window_end, mode=mode,
        )
    if readiness.get("calendar_complete") is not True:
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="calendar_incomplete", mode=mode,
            window_start=window_start, window_end=window_end,
        )
    if readiness.get("state") != "ready":
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason="data_not_ready", mode=mode,
            window_start=window_start, window_end=window_end,
        )
    try:
        ready_input = market_readiness_store.build_ready_input(requirement)
    except ValueError as error:
        reason = "inspection_limit" if "bounded row limit" in str(error) else "data_not_ready"
        return _unavailable_ml_recommendation(
            horizon_sessions=horizon_sessions, reason=reason,
            window_start=window_start, window_end=window_end, mode=mode,
        )
    if mode == "walk_forward":
        return recommend_walk_forward_training_dates(
            sessions=available_sessions, symbols=symbols, ready_input=ready_input,
            readiness=readiness, horizon_sessions=horizon_sessions,
            validation_parameters=validation_parameters or {},
        )
    return recommend_compatible_training_dates(
        sessions=available_sessions, symbols=symbols, ready_input=ready_input,
        readiness=readiness, horizon_sessions=horizon_sessions,
    )


def _ml_pool_date_reference(
    pool_id: str, context: dict[str, str], *, horizon_sessions: int = 5,
    mode: str = "compatible", validation_parameters: dict[str, object] | None = None,
) -> dict[str, object]:
    pool = paper_store.get_pool(pool_id, trusted_owner=context["owner_principal"], include_members=False)
    if pool.get("status") == "deleted" or pool.get("workspace_id") != context["workspace_id"]:
        raise PaperTradingNotFound("stock pool not found")
    snapshot_id = pool.get("current_snapshot_id")
    if pool.get("status") != "active" or not snapshot_id:
        return {
            "pool_id": pool["pool_id"], "stock_pool_snapshot_id": snapshot_id,
            "state": "inactive_pool" if pool.get("status") != "active" else "no_snapshot",
            "member_count": 0, "members_with_data": 0, "minimum_rows_per_member": 0,
            "observed_start_date": None, "observed_end_date": None,
            "reference_only": True, "continuous_history_verified": False,
            "training_readiness_verified": False, "recommended_dates": None,
        }
    snapshot = paper_store.get_pool_snapshot(
        snapshot_id, trusted_owner=context["owner_principal"], include_members=True,
    )
    if snapshot.get("pool_id") != pool["pool_id"]:
        raise PaperTradingConflict("stock-pool current snapshot is inconsistent")
    reference = {
        "pool_id": pool["pool_id"],
        **market_data_store.pool_daily_date_reference(
            str(snapshot_id), trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        ),
    }
    recommendation = _recommend_ml_pool_dates(
        pool=pool, snapshot=snapshot, reference=reference,
        horizon_sessions=horizon_sessions, mode=mode,
        validation_parameters=validation_parameters,
    )
    current = paper_store.get_pool(
        pool_id, trusted_owner=context["owner_principal"], include_members=False,
    )
    if (
        current.get("status") != "active"
        or current.get("workspace_id") != context["workspace_id"]
        or current.get("current_snapshot_id") != snapshot_id
    ):
        raise PaperTradingConflict("stock-pool current snapshot changed during recommendation")
    reference.update(recommendation)
    return reference


@app.get("/v1/research/ml/options")
def get_ml_options(
    request: Request, pool_id: str | None = None,
    horizon_sessions: int = Query(default=5, ge=1, le=20),
    mode: str = Query(default="compatible", pattern="^(compatible|walk_forward|regime)$"),
    train_sessions: int = Query(default=60, ge=60, le=1500),
    validation_sessions: int = Query(default=10, ge=10, le=250),
    step_sessions: int = Query(default=10, ge=10, le=250),
    folds: int = Query(default=2, ge=2, le=12),
    validation_mode: str = Query(default="expanding", pattern="^(expanding|rolling)$"),
    purge_sessions: int = Query(default=5, ge=1, le=20),
    embargo_sessions: int = Query(default=0, ge=0, le=20),
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    result = {"schema_version": "ml-options.v1", **_ml_workspace_options(context)}
    if pool_id is not None:
        try:
            result["selected_pool_data_reference"] = _paper_call(
                lambda: _ml_pool_date_reference(
                    pool_id, context, horizon_sessions=horizon_sessions, mode=mode,
                    validation_parameters={
                        "mode": validation_mode, "train_sessions": train_sessions,
                        "validation_sessions": validation_sessions, "step_sessions": step_sessions,
                        "folds": folds, "purge_sessions": purge_sessions,
                        "embargo_sessions": embargo_sessions,
                    },
                )
            )
        except (MarketDataPersistenceError, MarketReadinessPersistenceError,
                SecurityMasterPersistenceError):
            raise HTTPException(status_code=503, detail="market research data is unavailable")
    return result


@app.get("/v1/research/ml/studies")
def list_ml_studies(
    request: Request, query: str = "", status: str = "all", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: {
        "schema_version": "ml-study-catalog.v1",
        **research_store.list_ml_strategy_catalog(
            owner_principal=context["owner_principal"], workspace_id=context["workspace_id"],
            query=query, status=status, limit=limit, offset=offset,
        ),
    })


@app.get("/v1/research/ml/studies/{strategy_artifact_id}")
def get_ml_study(strategy_artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        strategy = research_store.get_ml_artifact_metadata(
            strategy_artifact_id, owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
        )
        if strategy.get("kind") != "ml_strategy_version" or strategy.get("status") == "superseded":
            raise ResearchNotFound("ML study not found")
        training_page = ml_training_store.list_runs(
            trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
            strategy_artifact_id=strategy_artifact_id, limit=20, offset=0,
        )
        prediction_page = ml_prediction_store.list_runs(
            trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
            strategy_artifact_id=strategy_artifact_id, limit=20, offset=0,
        )
        backtest_page = backtest_store.list_backtest_summaries(
            owner_principal=context["owner_principal"], strategy_artifact_id=strategy_artifact_id,
            workspace_id=context["workspace_id"], limit=20, offset=0,
        )
        approval = research_store.get_ml_strategy_approval(
            owner_principal=context["owner_principal"], workspace_id=context["workspace_id"],
            ml_strategy_artifact_id=strategy_artifact_id,
        )
        artifact_ids: set[str] = {strategy_artifact_id}
        if approval is not None:
            artifact_ids.add(str(approval["artifact_id"]))
        for run in training_page["runs"]:
            for key in ("model_artifact_id",):
                if isinstance(run.get(key), str):
                    artifact_ids.add(str(run[key]))
        for run in prediction_page["runs"]:
            for key in ("model_artifact_id", "prediction_artifact_id", "signal_artifact_id"):
                if isinstance(run.get(key), str):
                    artifact_ids.add(str(run[key]))
        artifacts: list[dict[str, object]] = []
        pending = list(sorted(artifact_ids))
        loaded: set[str] = set()
        while pending and len(loaded) < 20:
            identity = pending.pop(0)
            if identity in loaded:
                continue
            artifact = research_store.get_ml_artifact_metadata(
                identity, owner_principal=context["owner_principal"],
                workspace_id=context["workspace_id"],
            )
            loaded.add(identity)
            projected = _ml_agent_artifact_projection(artifact)
            if projected is not None:
                artifacts.append(projected)
            content = artifact.get("content")
            if artifact.get("kind") == "ml_model_bundle" and isinstance(content, dict):
                regime_id = content.get("regime_snapshot_artifact_id")
                if isinstance(regime_id, str):
                    pending.append(regime_id)
                experts = content.get("experts")
                if isinstance(experts, list):
                    pending.extend(
                        str(item["model_artifact_id"])
                        for item in experts
                        if isinstance(item, dict) and isinstance(item.get("model_artifact_id"), str)
                    )
        return {
            "schema_version": "ml-study-detail.v1",
            "study": _ml_agent_artifact_projection(strategy),
            "management": research_store.get_ml_study_management(
                strategy_artifact_id,
                owner_principal=context["owner_principal"],
                workspace_id=context["workspace_id"],
            ),
            "approval_artifact_id": None if approval is None else approval["artifact_id"],
            "training_runs": training_page,
            "prediction_runs": prediction_page,
            "backtests": backtest_page,
            "artifacts": artifacts,
        }

    return _research_call(operation)


@app.post("/v1/research/ml/studies/{strategy_artifact_id}/lifecycle")
def update_ml_study_lifecycle(
    strategy_artifact_id: str, payload: dict[str, Any], request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _research_call(lambda: {
        "schema_version": "ml-study-lifecycle.v1",
        **research_store.set_ml_study_lifecycle(
            strategy_artifact_id,
            {"status": payload.get("status"), "idempotency_key": payload.get("idempotency_key")},
            owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
        ),
    })


@app.delete("/v1/research/ml/studies/{strategy_artifact_id}")
def delete_ml_study(strategy_artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _research_call(lambda: {
        "schema_version": "ml-study-delete.v1",
        **research_store.supersede_unexecuted_ml_study(
            strategy_artifact_id,
            owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
        ),
    })


@app.get("/v1/research/ml/workspace")
def get_ml_agent_workspace(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    options = _ml_workspace_options(context)
    artifacts = [
        projected
        for artifact in research_store.list_ml_workspace_artifacts(
            owner_principal=context["owner_principal"], workspace_id=context["workspace_id"]
        )
        for projected in [_ml_agent_artifact_projection(artifact)]
        if projected is not None
    ]
    training_runs = ml_training_store.list_runs(
        trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"]
    )["runs"]
    prediction_runs = ml_prediction_store.list_runs(
        trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"]
    )["runs"]
    return {
        "schema_version": "ml-agent-workspace.v1",
        "tasks": options["tasks"],
        "pools": options["pools"],
        "artifacts": artifacts,
        "training_runs": training_runs,
        "prediction_runs": prediction_runs,
        "prediction_available_via_agent": True,
    }


@app.post("/v1/research/ml/strategies/versions", status_code=201)
def create_ml_strategy_version(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation(payload, connection) -> dict[str, object]:
        data = _strategy_payload(
            payload, {"task_id", "experiment_id", "strategy", "trace_id", "idempotency_key"}
        )
        task = research_store.get_task(data.get("task_id"))
        if task["owner_principal"] != context["owner_principal"] or task.get("workspace_id") != context["workspace_id"]:
            raise ResearchNotFound("research task not found")
        try:
            normalized = normalize_ml_strategy(data.get("strategy"))
        except ValueError as error:
            if connection is not None:
                raise DomainValidationRejected("ML strategy validation failed", validation_error=error) from error
            raise
        artifact = research_store.create_content_addressed_artifact({
            "task_id": task["task_id"], "experiment_id": data.get("experiment_id"),
            "kind": "ml_strategy_version", "content": normalized, "lineage": [],
            "trace_id": data.get("trace_id"), "idempotency_key": data.get("idempotency_key"),
        }, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
            _connection=connection)
        if artifact["status"] == "draft":
            artifact = research_store.transition(
                "artifact", artifact["artifact_id"], "validated",
                f"ml-strategy-validate-{str(normalized['version_id'])[-24:]}",
                _connection=connection,
            )
        return {"ml_strategy_version": normalized, "artifact": artifact}

    return _research_call(lambda: _domain_validation_operation(request, payload, context,
        "byq_ml_strategy_create", operation))


@app.post("/v1/research/ml/strategies/approvals", status_code=201)
def create_ml_strategy_approval(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        data = _strategy_payload(
            payload,
            {"task_id", "experiment_id", "ml_strategy_artifact_id", "decision", "rationale",
             "trace_id", "idempotency_key", "agent_approval_id"},
        )
        task = research_store.get_task(data.get("task_id"))
        version = research_store.get_artifact(data.get("ml_strategy_artifact_id"))
        if (
            task["owner_principal"] != context["owner_principal"]
            or task.get("workspace_id") != context["workspace_id"]
            or version["owner_principal"] != context["owner_principal"]
            or version.get("workspace_id") != context["workspace_id"]
        ):
            raise ResearchNotFound("ML strategy version not found")
        if version["kind"] != "ml_strategy_version" or version["status"] != "validated":
            raise ValueError("ml_strategy_artifact_id must reference a validated ML strategy version")
        if version["task_id"] != task["task_id"]:
            raise ValueError("ML strategy version does not belong to task")
        normalized = validate_ml_strategy_version(version["content"])
        decision = data.get("decision")
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be approved or rejected")
        agent_approval_id = data.get("agent_approval_id")
        is_product_agent = context["actor_principal"].startswith("byq-product-agent-")
        if is_product_agent and agent_approval_id is None:
            raise HTTPException(
                status_code=403,
                detail="Agent ML strategy approval requires an exact approved agent_approval_id",
            )
        if agent_approval_id is not None and decision != "approved":
            raise ValueError("approved Agent request cannot materialize a rejected ML strategy decision")
        rationale = data.get("rationale", "")
        if not isinstance(rationale, str) or len(rationale) > 4000:
            raise ValueError("rationale must be a string of at most 4000 characters")
        reviewer = context["actor_principal"]
        if agent_approval_id is not None:
            try:
                linked = _approved_agent_domain_request(
                    agent_approval_id,
                    expected_action="byq_ml_strategy_approve",
                    expected_resource_type="ml_strategy_version",
                    expected_resource_id=str(version["artifact_id"]),
                    context=context,
                )
            except AgentPersistenceError as exc:
                raise HTTPException(status_code=503, detail="agent approval storage is unavailable") from exc
            except (AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized, ValueError) as exc:
                raise HTTPException(
                    status_code=403,
                    detail="agent approval does not authorize this exact ML strategy approval",
                ) from exc
            reviewer = str(linked["decision_by"])
        content = {
            "schema_version": "ml-strategy-approval.v1",
            "ml_strategy_version_id": normalized["version_id"],
            "ml_strategy_artifact_id": version["artifact_id"],
            "decision": decision,
            "reviewer_principal": reviewer,
            "rationale": rationale,
            "execution_authorized": decision == "approved",
            "execution_outcome": "not_started",
        }
        artifact = research_store.create_artifact({
            "task_id": task["task_id"], "experiment_id": data.get("experiment_id"),
            "kind": "ml_strategy_approval", "content": content,
            "lineage": [{"kind": "artifact", "id": version["artifact_id"]}],
            "trace_id": data.get("trace_id"), "idempotency_key": data.get("idempotency_key"),
        })
        if artifact["status"] == "draft":
            artifact = research_store.transition(
                "artifact", artifact["artifact_id"], "validated",
                f"ml-approval-validate-{str(artifact['artifact_id'])[-24:]}",
            )
        return {"approval": content, "artifact": artifact}

    return _research_call(operation)


@app.post("/v1/research/ml/training-runs", status_code=202)
def create_ml_training_run(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _create_ml_training_run(payload, context)


def _create_ml_training_run(payload: dict[str, Any], context: dict[str, str]) -> dict[str, object]:
    def operation() -> dict[str, object]:
        data = _strategy_payload(
            payload,
            {"task_id", "experiment_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id",
             "trace_id", "idempotency_key", "agent_approval_id"},
        )
        task = research_store.get_task(data.get("task_id"))
        version = research_store.get_artifact(data.get("ml_strategy_artifact_id"))
        if (
            task["owner_principal"] != context["owner_principal"]
            or task.get("workspace_id") != context["workspace_id"]
            or version["owner_principal"] != context["owner_principal"]
            or version.get("workspace_id") != context["workspace_id"]
        ):
            raise ResearchNotFound("ML strategy version not found")
        if version["kind"] != "ml_strategy_version" or version["status"] != "validated":
            raise ValueError("ml_strategy_artifact_id must reference a validated ML strategy version")
        if version["task_id"] != task["task_id"]:
            raise ValueError("ML strategy version does not belong to task")
        if _approved_ml_strategy_artifact(
            owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
            strategy_artifact_id=str(version["artifact_id"]),
        ) is None:
            raise ValueError("ML strategy requires explicit human approval before training")
        agent_approval_id = data.get("agent_approval_id")
        if context["actor_principal"].startswith("byq-product-agent-") and agent_approval_id is None:
            raise HTTPException(
                status_code=403,
                detail="Agent ML training requires an exact approved agent_approval_id",
            )
        if agent_approval_id is not None:
            watch = ml_training_store.matching_receipt_watch(
                data, trusted_workspace=context["workspace_id"],
                trusted_owner=context["owner_principal"],
            )
            try:
                _approved_agent_domain_request(
                    agent_approval_id,
                    expected_action="byq_ml_training_create",
                    expected_resource_type="ml_training_submission",
                    expected_resource_id=str(watch["watch_id"]),
                    context=context,
                )
            except AgentPersistenceError as exc:
                raise HTTPException(status_code=503, detail="agent approval storage is unavailable") from exc
            except (AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized, ValueError) as exc:
                raise HTTPException(
                    status_code=403,
                    detail="agent approval does not authorize this exact ML training action",
                ) from exc
        experiment_id = data.get("experiment_id")
        if experiment_id is not None:
            experiment = research_store.get_experiment(experiment_id)
            if experiment["task_id"] != task["task_id"]:
                raise ValueError("experiment does not belong to ML research task")
        strategy = validate_ml_strategy_version(version["content"])
        pool_snapshot = paper_store.get_pool_snapshot(
            data.get("stock_pool_snapshot_id"), trusted_owner=context["owner_principal"]
        )
        pool = paper_store.get_pool(pool_snapshot["pool_id"], trusted_owner=context["owner_principal"])
        if pool["status"] != "active":
            raise ValueError("stock pool must be active for ML training")
        symbols = sorted(str(member["symbol"]) for member in pool_snapshot.get("members", []))
        if not symbols or len(symbols) > 1000:
            raise ValueError("ML training stock pool must contain between 1 and 1000 symbols")
        declared, membership_mode = _ml_pool_market_scope(pool, pool_snapshot)
        regime = strategy.get("regime")
        if isinstance(regime, dict) and regime.get("enabled") is True:
            declared = {**declared, "benchmark": BENCHMARK_SYMBOL}
        master = security_master_store.latest_snapshot()
        if master is None:
            raise ValueError("security master must be synchronized before ML training")
        data_start, data_end = strategy_data_window(strategy)
        requirement_start = datetime.strptime(data_start.replace("-", ""), "%Y%m%d")
        if isinstance(regime, dict) and regime.get("enabled") is True:
            # Freeze enough pre-development calendar history for the 60-session
            # regime warmup. The feature/label windows remain those in strategy.
            requirement_start -= timedelta(days=120)
        requirements = partition_market_requirements(
            market_readiness_store, symbols=symbols,
            start=requirement_start,
            end=datetime.strptime(data_end.replace("-", ""), "%Y%m%d"),
            membership_fingerprint_value=str(pool_snapshot["membership_fingerprint"]),
            security_master_snapshot_id=str(master["snapshot_id"]), declared=declared,
        )
        # Pure, bounded requirement validation precedes acceptance. Coverage
        # scans and repair scheduling run in the existing trusted ML Worker.
        readiness = {"schema_version": "ml-data-preparation.v1", "state": "pending",
                     "reason": "assessment_pending", "partition_count": len(requirements)}
        preparation = {
            "receipt_version": "ml-training-submit.v2",
            "strategy": strategy,
            "requirements": requirements,
            "repair_request_ids": [],
            "universe": {
                "membership_mode": membership_mode,
                "stock_pool_id": pool_snapshot["pool_id"],
                "stock_pool_snapshot_id": pool_snapshot["snapshot_id"],
                "membership_fingerprint": pool_snapshot["membership_fingerprint"],
                "symbols": symbols,
                "index_symbol": declared.get("index_universe"),
            },
        }
        run = ml_training_store.create_waiting(
            workspace_id=context["workspace_id"], owner_principal=context["owner_principal"],
            task_id=task["task_id"], experiment_id=data.get("experiment_id"),
            ml_strategy_artifact_id=version["artifact_id"],
            stock_pool_snapshot_id=pool_snapshot["snapshot_id"], preparation=preparation,
            requirement=requirements[0], readiness=readiness, trace_id=data.get("trace_id"),
            idempotency_key=data.get("idempotency_key"),
        )
        return {"training_run": run, "business_job": project_business_job("TRAINING", run)}

    try:
        return _ml_call(operation)
    except HTTPException as error:
        key = payload.get("idempotency_key")
        if 400 <= error.status_code < 500 and isinstance(key, str) and 1 <= len(key) <= 128:
            ml_training_store.reject_receipt_watch(
                payload, trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
            )
        raise


@app.post("/internal/acp/approved-training/dispatch")
def dispatch_approved_training(payload: dict[str, Any], request: Request) -> dict[str, object]:
    _require_gateway_service_bearer(request)
    allowed = {"approval_id", "owner_principal", "conversation_id", "workspace_id", "session_id", "trace_id"}
    if set(payload) != allowed or any(not isinstance(v, str) or not v.strip() for v in payload.values()):
        raise HTTPException(status_code=422, detail="invalid approved training scope")
    try:
        return agent_store.dispatch_approved_training(payload, _create_ml_training_run, user_policy_store)
    except (AgentForbidden, AgentUnauthorized) as exc:
        raise HTTPException(status_code=403, detail="approved training scope unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid approved training scope") from exc
    except (AgentPersistenceError, MLTrainingPersistenceError) as exc:
        raise HTTPException(status_code=503, detail="approved training storage unavailable") from exc


@app.post("/v1/research/ml/training-submissions", status_code=202)
def register_ml_training_submission(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        data = _strategy_payload(payload, {
            "task_id", "experiment_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id",
            "trace_id", "idempotency_key", "prepare_only",
        })
        prepare_only = data.pop("prepare_only", False)
        if type(prepare_only) is not bool:
            raise ValueError("prepare_only must be a boolean")
        return {"receipt_watch": ml_training_store.register_receipt_watch(
            data, trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
            prepare_only=prepare_only,
        )}
    return _ml_call(operation)


@app.get("/v1/research/ml/training-submissions/reconcile")
def get_ml_training_submission(idempotency_key: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _ml_call(lambda: {"receipt_watch": ml_training_store.get_receipt_watch(
        idempotency_key, trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
    )})


@app.get("/v1/research/ml/training-runs")
def list_ml_training_runs(
    request: Request, strategy_artifact_id: str | None = None,
    limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _ml_call(lambda: ml_training_store.list_runs(
        trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
        strategy_artifact_id=strategy_artifact_id, limit=limit, offset=offset,
    ))


@app.get("/v1/research/ml/training-runs/reconcile")
def get_ml_training_run_by_idempotency(
    idempotency_key: str, request: Request,
) -> dict[str, object]:
    """Reconcile an outcome-unknown create without exposing cross-workspace state."""
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        run = ml_training_store.get_by_idempotency(
            idempotency_key, trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        return {"training_run": run, "business_job": project_business_job("TRAINING", run)}

    return _ml_call(operation)


@app.get("/v1/research/ml/training-runs/{training_run_id}")
def get_ml_training_run(training_run_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        run = ml_training_store.get(
            training_run_id, trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        return {"training_run": run, "business_job": project_business_job("TRAINING", run)}

    return _ml_call(operation)


@app.post("/v1/research/ml/training-runs/{training_run_id}/cancel")
def cancel_ml_training_run(
    training_run_id: str, request: Request, payload: dict[str, Any] | None = None,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        product_user_cancel = (
            context["actor_principal"] == context["owner_principal"]
            and context["dsh_run_id"] == "browser"
        )
        if product_user_cancel:
            if payload is not None:
                raise HTTPException(status_code=422, detail="Product user cancellation does not accept an approval payload")
        else:
            _require_agent_cancellation_approval(
                payload,
                expected_action="byq_ml_training_cancel",
                expected_resource_type="training_run",
                expected_resource_id=training_run_id,
                context=context,
            )
        run = ml_training_store.cancel(
            training_run_id, trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        return {"training_run": run, "business_job": project_business_job("TRAINING", run)}

    return _ml_call(operation)


@app.post("/v1/research/ml/prediction-runs", status_code=202)
def create_ml_prediction_run(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        data = _strategy_payload(
            payload,
            {"task_id", "experiment_id", "model_artifact_id", "approval_artifact_id",
             "execution", "trace_id", "idempotency_key"},
        )
        task = research_store.get_task(data.get("task_id"))
        model_artifact = research_store.get_artifact(data.get("model_artifact_id"))
        approval_artifact = research_store.get_artifact(data.get("approval_artifact_id"))
        for artifact in (model_artifact, approval_artifact):
            if (
                artifact["owner_principal"] != context["owner_principal"]
                or artifact.get("workspace_id") != context["workspace_id"]
                or artifact["task_id"] != task["task_id"]
            ):
                raise ResearchNotFound("ML prediction artifact not found")
        if task["owner_principal"] != context["owner_principal"] or task.get("workspace_id") != context["workspace_id"]:
            raise ResearchNotFound("ML research task not found")
        if model_artifact["kind"] not in {"ml_model", "ml_model_bundle"} or model_artifact["status"] != "validated":
            raise ValueError("model_artifact_id must reference a validated ML model or bundle")
        if approval_artifact["kind"] != "ml_strategy_approval" or approval_artifact["status"] != "validated":
            raise ValueError("approval_artifact_id must reference a validated ML strategy approval")
        model = model_artifact.get("content")
        approval = approval_artifact.get("content")
        if not isinstance(model, dict) or not isinstance(approval, dict):
            raise ValueError("ML model or approval content is invalid")
        strategy_artifact = research_store.get_artifact(model.get("strategy_version_artifact_id"))
        if (
            strategy_artifact["kind"] != "ml_strategy_version"
            or strategy_artifact["status"] != "validated"
            or strategy_artifact["owner_principal"] != context["owner_principal"]
            or strategy_artifact.get("workspace_id") != context["workspace_id"]
            or strategy_artifact["task_id"] != task["task_id"]
        ):
            raise ValueError("model strategy lineage is invalid")
        if (
            approval.get("ml_strategy_artifact_id") != strategy_artifact["artifact_id"]
            or approval.get("decision") != "approved"
            or approval.get("execution_authorized") is not True
        ):
            raise ValueError("ML strategy is not approved for signal production")
        strategy = validate_ml_strategy_version(strategy_artifact["content"])
        bundle = model if model_artifact["kind"] == "ml_model_bundle" else None
        expert_models: dict[str, dict[str, object]] = {}
        regime_content: dict[str, object] | None = None
        if bundle is not None:
            validate_model_bundle(bundle)
            if strategy.get("schema_version") != ML_V2_SCHEMA or not isinstance(strategy.get("regime"), dict):
                raise ValueError("ML model bundle requires an approved regime strategy")
            for expert in bundle["experts"]:
                expert_artifact = research_store.get_artifact(expert["model_artifact_id"])
                if (
                    expert_artifact["kind"] != "ml_model"
                    or expert_artifact["status"] != "validated"
                    or expert_artifact["owner_principal"] != context["owner_principal"]
                    or expert_artifact.get("workspace_id") != context["workspace_id"]
                    or expert_artifact["task_id"] != task["task_id"]
                    or not isinstance(expert_artifact.get("content"), dict)
                    or expert_artifact["content"].get("content_sha256") != expert["model_content_sha256"]
                ):
                    raise ValueError("model bundle expert lineage is invalid")
                expert_models[str(expert["key"])] = {
                    "artifact_id": expert_artifact["artifact_id"],
                    "content": expert_artifact["content"],
                }
            regime_artifact = research_store.get_artifact(bundle["regime_snapshot_artifact_id"])
            if (
                regime_artifact["kind"] != "ml_regime_snapshot"
                or regime_artifact["status"] != "validated"
                or regime_artifact["owner_principal"] != context["owner_principal"]
                or regime_artifact.get("workspace_id") != context["workspace_id"]
                or regime_artifact["task_id"] != task["task_id"]
                or not isinstance(regime_artifact.get("content"), dict)
                or regime_artifact["content"].get("content_sha256") != bundle["regime_snapshot_sha256"]
            ):
                raise ValueError("model bundle regime lineage is invalid")
            regime_content = regime_artifact["content"]
        feature_artifact = research_store.get_artifact(model.get("feature_snapshot_artifact_id"))
        if (
            feature_artifact["kind"] != "ml_feature_snapshot"
            or feature_artifact["status"] != "validated"
            or feature_artifact["owner_principal"] != context["owner_principal"]
            or feature_artifact.get("workspace_id") != context["workspace_id"]
            or feature_artifact["task_id"] != task["task_id"]
        ):
            raise ValueError("model feature lineage is invalid")
        material = ml_training_store.prediction_material(
            model.get("training_run_id"), trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        if material.get("model_artifact_id") != model_artifact["artifact_id"]:
            raise ValueError("completed training run does not authorize this model")
        requirement = material.get("requirement")
        preparation = material.get("preparation")
        frozen_readiness = material.get("readiness")
        if not isinstance(requirement, dict) or not isinstance(preparation, dict) or not isinstance(frozen_readiness, dict):
            raise ValueError("training data provenance is unavailable")
        raw_requirements = preparation.get("requirements", [requirement])
        if not isinstance(raw_requirements, list) or not raw_requirements or any(
            not isinstance(item, dict) for item in raw_requirements
        ):
            raise ValueError("training data partition provenance is unavailable")
        requirements = [dict(item) for item in raw_requirements]
        if (
            frozen_readiness.get("state") != "ready"
            or not isinstance(frozen_readiness.get("ready_input_sha256"), str)
        ):
            raise ValueError("completed training data identity is unavailable")
        feature_content = feature_artifact.get("content")
        if not isinstance(feature_content, dict):
            raise ValueError("frozen feature snapshot is unavailable")
        raw_execution = data.get("execution")
        if not isinstance(raw_execution, dict) or "initial_capital" not in raw_execution or "lot_size" not in raw_execution:
            raise ValueError("execution must explicitly freeze initial_capital and lot_size")
        execution = normalize_execution_profile(raw_execution)
        experiment_id = data.get("experiment_id")
        if experiment_id is not None and research_store.get_experiment(experiment_id)["task_id"] != task["task_id"]:
            raise ValueError("experiment does not belong to ML research task")
        run = ml_prediction_store.create(
            workspace_id=context["workspace_id"], owner_principal=context["owner_principal"],
            task_id=task["task_id"], experiment_id=experiment_id,
            ml_strategy_artifact_id=strategy_artifact["artifact_id"],
            approval_artifact_id=approval_artifact["artifact_id"],
            model_artifact_id=model_artifact["artifact_id"],
            feature_artifact_id=feature_artifact["artifact_id"],
            stock_pool_snapshot_id=model.get("stock_pool_snapshot_id"),
            input_document={"strategy": strategy, "model": model, "feature": feature_content,
                            **({"expert_models": expert_models, "regime_snapshot": regime_content} if bundle is not None else {}),
                            "requirements": requirements, "readiness": {
                                "requirement_sha256": content_sha256([
                                    item.get("requirement_sha256") for item in requirements
                                ]),
                                "ready_input_sha256": frozen_readiness.get("ready_input_sha256"),
                            }, "execution": execution},
            trace_id=data.get("trace_id"), idempotency_key=data.get("idempotency_key"),
        )
        paper_store.record_pool_reference(
            model.get("stock_pool_snapshot_id"), domain="ml_prediction",
            reference_id=run["prediction_run_id"], trusted_owner=context["owner_principal"],
        )
        return {
            "prediction_run": run,
            "backtest_task": _ml_backtest_task_view(
                run, owner_principal=context["owner_principal"]
            ),
        }

    return _ml_call(operation)


@app.get("/v1/research/ml/prediction-runs")
def list_ml_prediction_runs(
    request: Request, strategy_artifact_id: str | None = None,
    limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _ml_call(lambda: ml_prediction_store.list_runs(
        trusted_workspace=context["workspace_id"], trusted_owner=context["owner_principal"],
        strategy_artifact_id=strategy_artifact_id, limit=limit, offset=offset,
    ))


@app.get("/v1/research/ml/prediction-runs/{prediction_run_id}")
def get_ml_prediction_run(prediction_run_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        run = ml_prediction_store.get(
            prediction_run_id, trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        return {
            "prediction_run": run,
            "backtest_task": _ml_backtest_task_view(
                run, owner_principal=context["owner_principal"]
            ),
        }

    return _ml_call(operation)


@app.get("/v1/research/ml/prediction-runs/{prediction_run_id}/rows")
def get_ml_prediction_rows(
    prediction_run_id: str, request: Request, query: str = "", limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        if len(query) > 100:
            raise ValueError("query must not exceed 100 characters")
        run = ml_prediction_store.get(
            prediction_run_id, trusted_workspace=context["workspace_id"],
            trusted_owner=context["owner_principal"],
        )
        artifact_id = run.get("prediction_artifact_id")
        if not isinstance(artifact_id, str):
            raise MLPredictionNotFound("prediction rows are not available")
        result = research_store.list_ml_prediction_rows(
            artifact_id=artifact_id,
            owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
            query=query,
            limit=limit,
            offset=offset,
        )
        page = [
            {key: value for key, value in row.items() if value is not None}
            for row in result["rows"] if isinstance(row, dict)
        ]
        total = int(result["total"])
        return {
            "schema_version": "ml-prediction-rows.v1",
            "prediction_run_id": prediction_run_id,
            "prediction_artifact_id": artifact_id,
            "rows": page,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + limit < total,
        }

    return _ml_call(operation)


_STRATEGY_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,63}$")


@app.get("/v1/research/strategies")
def list_strategy_artifacts(
    request: Request, lifecycle: str = "active", limit: int = 50, offset: int = 0
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _research_call(
        lambda: research_store.list_strategy_artifacts(
            owner_principal=context["owner_principal"],
            lifecycle=lifecycle,
            limit=limit,
            offset=offset,
        )
    )


@app.get("/v1/research/strategies/versions/{artifact_id}/approval")
def get_strategy_version_approval(artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        version = research_store.get_artifact(artifact_id)
        if (
            version.get("owner_principal") != context["owner_principal"]
            or version.get("workspace_id") != context["workspace_id"]
            or version.get("kind") != "strategy_version"
        ):
            raise ResearchNotFound("strategy version not found")
        approval = research_store.get_strategy_approval(
            owner_principal=context["owner_principal"], workspace_id=context["workspace_id"],
            strategy_version_artifact_id=artifact_id
        )
        return {"approval": approval}

    return _research_call(operation)


@app.get("/v1/research/task-options")
def list_research_task_options(request: Request, limit: int = 50) -> dict[str, object]:
    context = _required_agent_context(request)
    return _research_call(lambda: {
        "tasks": research_store.list_task_options(
            owner_principal=context["owner_principal"], limit=limit
        )
    })


@app.post("/v1/research/strategies/drafts", status_code=201)
def save_strategy_draft(payload: dict[str, Any], http_request: Request) -> dict[str, object]:
    """Durably save a strategy draft (Phase 33).

    Persists the current editor content as an immutable strategy_draft
    artifact. Unlike validate, this tolerates intermediate edits that do not
    yet pass static validation (validation.success records the outcome);
    creating a version still requires a validated draft.
    """
    context = _required_agent_context(http_request)

    def operation() -> dict[str, object]:
        strategy_request = _strategy_payload(
            payload, {"task_id", "experiment_id", "strategy", "trace_id", "idempotency_key"}
        )
        task = research_store.get_task(strategy_request.get("task_id"))
        if task["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("research task not found")
        prepared = prepare_strategy_draft(strategy_request.get("strategy"))
        artifact = research_store.create_artifact(
            {
                "task_id": strategy_request.get("task_id"),
                "experiment_id": strategy_request.get("experiment_id"),
                "kind": "strategy_draft",
                "content": strategy_draft_content(prepared),
                "lineage": [],
                "trace_id": strategy_request.get("trace_id"),
                "idempotency_key": strategy_request.get("idempotency_key"),
            }
        )
        return {
            "strategy": prepared["snapshot"],
            "validation": prepared["validation"],
            "artifact": artifact,
        }

    return _research_call(operation)


@app.delete("/v1/research/strategies/drafts/{artifact_id}")
def delete_strategy_draft(artifact_id: str, request: Request) -> dict[str, object]:
    """Delete (soft-supersede) an owner-scoped strategy draft (Phase 33).

    Drafts are immutable audit artifacts, so deletion is recorded as a
    superseded status transition rather than a physical row removal.
    """
    def operation() -> dict[str, object]:
        context = _required_agent_context(request)
        artifact = research_store.get_artifact(artifact_id)
        if artifact["owner_principal"] != context["owner_principal"]:
            raise ResearchNotFound("strategy draft not found")
        if artifact["kind"] != "strategy_draft":
            raise ValueError("artifact is not a strategy draft")
        # The durable transition checks its original receipt before current status.
        transitioned = research_store.transition(
            "artifact", artifact_id, "superseded", f"strategy-draft-delete-{artifact_id[:16]}"
        )
        return {"artifact": transitioned}

    return _research_call(operation)


@app.get("/v1/research/strategies/{strategy_id}/versions")
def strategy_version_history(strategy_id: str, request: Request, limit: int = 1000, offset: int = 0) -> dict[str, object]:
    """Read a bounded page and exact total from the same database snapshot."""
    context = _required_agent_context(request)
    def operation() -> dict[str, object]:
        if _STRATEGY_ID_RE.fullmatch(strategy_id) is None:
            raise ValueError("strategy_id has invalid format")
        return {"strategy_id": strategy_id, **research_store.strategy_version_page(
            owner_principal=context["owner_principal"], strategy_id=strategy_id, limit=limit, offset=offset)}
    return _research_call(operation)


@app.get("/v1/research/strategies/{strategy_id}/backtest-count")
def strategy_backtest_count(strategy_id: str, request: Request, limit: int = 1000, offset: int = 0) -> dict[str, object]:
    """Exact whole-strategy totals plus bounded per-version counts."""
    context = _required_agent_context(request)
    def operation() -> dict[str, object]:
        if _STRATEGY_ID_RE.fullmatch(strategy_id) is None:
            raise ValueError("strategy_id has invalid format")
        return {"strategy_id": strategy_id, **backtest_store.strategy_counts(
            owner_principal=context["owner_principal"], strategy_id=strategy_id, limit=limit, offset=offset)}
    return _backtest_call(operation)


@app.post("/v1/research/artifacts/{artifact_id}/transitions")
def transition_artifact(artifact_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    return _research_transition("artifact", artifact_id, payload, request)


def _validated_backtest_request(payload: dict[str, Any]) -> dict[str, object]:
    return validated_backtest_request(payload, research_store=research_store, signal_job_store=signal_job_store)


@app.post("/v1/research/signal-snapshots", status_code=201)
def create_signal_snapshot(payload: dict[str, Any], http_request: Request) -> dict[str, object]:
    """Owner-only fixture/import path; keyless does not mean unauthenticated.

    ADR-0017 permits Product Agent reads, not raw signal imports. Production
    signal computation continues through the ADR-0023 isolated producer.
    """
    context = _required_agent_context(http_request, include_workspace=True)
    if context["actor_principal"] != context["owner_principal"]:
        raise HTTPException(status_code=403, detail="signal import requires its human owner")

    def operation() -> dict[str, object]:
        _owned_research_entity("research_task", payload.get("task_id"), context)
        request = _strategy_payload(
            payload,
            {
                "task_id", "experiment_id", "strategy_version_artifact_id", "universe",
                "bars", "signals", "execution", "corporate_actions", "source",
                "trace_id", "idempotency_key",
            },
        )
        version = _owned_research_entity("artifact", request.get("strategy_version_artifact_id"), context)
        if version["kind"] != "strategy_version":
            raise ValueError("strategy_version_artifact_id must reference a strategy_version artifact")
        if version["status"] != "validated":
            raise ValueError("strategy version must be validated before creating a signal snapshot")
        if version["task_id"] != request.get("task_id"):
            raise ValueError("strategy version artifact does not belong to task_id")
        validated_version = validate_version_content(version["content"])
        document = normalize_signal_snapshot(
            {
                "universe": request.get("universe"),
                "bars": request.get("bars"),
                "signals": request.get("signals"),
                "execution": request.get("execution"),
                "corporate_actions": request.get("corporate_actions"),
                "source": request.get("source"),
            },
            strategy_version_artifact_id=version["artifact_id"],
            strategy_version_id=validated_version.get("version_id"),
        )
        fingerprint = signal_snapshot_content_sha256(document)
        artifact = research_store.create_content_addressed_artifact({
            "task_id": request.get("task_id"), "experiment_id": request.get("experiment_id"),
            "kind": "signal_snapshot", "content": document,
            "lineage": [{"kind": "artifact", "id": version["artifact_id"]}],
            "trace_id": request.get("trace_id"), "idempotency_key": request.get("idempotency_key"),
        }, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"])
        if artifact["status"] == "draft":
            artifact = research_store.transition(
                "artifact",
                artifact["artifact_id"],
                "validated",
                f"signal-snapshot-validate-{fingerprint[:16]}",
            )
        return {
            "snapshot": document,
            "artifact": artifact,
            "source_strategy_version_artifact_id": version["artifact_id"],
        }

    return _backtest_call(operation)


@app.get("/v1/research/signal-snapshots/{artifact_id}")
def get_signal_snapshot(artifact_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        artifact = _owned_research_entity("artifact", artifact_id, context)
        if artifact["kind"] != "signal_snapshot":
            raise ResearchNotFound("signal snapshot not found")
        return {"snapshot": artifact}

    return _research_call(operation)


@app.get("/v1/research/signal-snapshots/{artifact_id}/summary")
def get_signal_snapshot_summary(artifact_id: str, request: Request) -> dict[str, object]:
    """ADR-0085 P0: bounded, safe Product-Agent projection (<= 64 KiB).

    The full immutable snapshot remains available to trusted Backend/Worker
    consumers through ``GET /v1/research/signal-snapshots/{artifact_id}``. This
    Product-facing projection never returns the raw execution panel, per-day
    benchmark rows, per-symbol indexes, complete signals or corporate-action
    rows.
    """
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        artifact = _owned_research_entity("artifact", artifact_id, context)
        if artifact["kind"] != "signal_snapshot":
            raise ResearchNotFound("signal snapshot not found")
        document = artifact.get("content")
        if not isinstance(document, dict):
            raise ResearchNotFound("signal snapshot content is unavailable")
        return {"summary": summarize_signal_snapshot(artifact, document)}

    return _research_call(operation)


@app.get("/v1/research/signal-snapshots")
def list_signal_snapshots(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    artifacts = research_store.list_artifacts(
        owner_principal=context["owner_principal"], workspace_id=context["workspace_id"],
    )
    snapshots = [item for item in artifacts["artifacts"] if item["kind"] == "signal_snapshot"]
    return {"snapshots": snapshots}


def _signal_date(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be YYYY-MM-DD")
    normalized = value.strip()
    try:
        parsed = datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError as error:
        raise ValueError(f"{field} must be YYYY-MM-DD") from error
    return parsed.strftime("%Y-%m-%d")


def _prepare_signal_producer(
    data: dict[str, Any], *, owner_principal: str, request_repair: bool, assess_readiness: bool = True
) -> dict[str, object]:
    """Shared BYQ preflight for signal jobs and the backtest task facade."""
    task = research_store.get_task(data.get("task_id"))
    if task["owner_principal"] != owner_principal:
        raise ResearchNotFound("research task not found")
    version = research_store.get_artifact(data.get("strategy_version_artifact_id"))
    if version["owner_principal"] != owner_principal:
        raise ResearchNotFound("strategy version not found")
    if version["kind"] != "strategy_version" or version["status"] != "validated":
        raise ValueError("strategy_version_artifact_id must reference a validated strategy version")
    if version["task_id"] != task["task_id"]:
        raise ValueError("strategy version does not belong to task_id")
    version_content = validate_version_content(version["content"])
    strategy_snapshot = version_content.get("snapshot")
    if not isinstance(strategy_snapshot, dict):
        raise ValueError("strategy version snapshot is invalid")
    script = strategy_snapshot.get("script")
    if not isinstance(script, str):
        raise ValueError("strategy source is unavailable")
    if strategy_output_method(script) != "generate_signals":
        raise ValueError("execution_profile_unsupported: generate_target_weights is not supported")

    pool_snapshot = paper_store.get_pool_snapshot(
        data.get("stock_pool_snapshot_id"), trusted_owner=owner_principal
    )
    pool = paper_store.get_pool(pool_snapshot["pool_id"], trusted_owner=owner_principal)
    if pool["status"] != "active":
        raise ValueError("stock pool must be active for signal production")
    symbols = sorted(
        str(item["symbol"])
        for item in pool_snapshot.get("members", [])
        if isinstance(item, dict) and isinstance(item.get("symbol"), str)
    )
    if not symbols:
        raise ValueError("stock pool snapshot has no members")
    start_date = _signal_date(data.get("start_date"), "start_date")
    end_date = _signal_date(data.get("end_date"), "end_date")
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    parameters = data.get("parameters", strategy_snapshot.get("parameters", {}))
    if not isinstance(parameters, dict):
        raise ValueError("parameters must be an object")
    execution = data.get("execution", {})
    if not isinstance(execution, dict):
        raise ValueError("execution must be an object")
    order_quantity = data.get("order_quantity", 100)
    if not isinstance(order_quantity, int) or isinstance(order_quantity, bool) or order_quantity < 1:
        raise ValueError("order_quantity must be a positive integer")
    lot_size = execution.get("lot_size", 100)
    if not isinstance(lot_size, int) or isinstance(lot_size, bool) or lot_size < 1:
        raise ValueError("execution.lot_size must be a positive integer")
    if order_quantity % lot_size:
        raise ValueError("order_quantity must be aligned to execution.lot_size")

    master_snapshot = security_master_store.latest_snapshot()
    if master_snapshot is None:
        raise ValueError("security master must be synchronized before backtest data preparation")
    fingerprint = membership_fingerprint(symbols)
    declared = (
        strategy_snapshot.get("data_requirements")
        if isinstance(strategy_snapshot.get("data_requirements"), dict) else {}
    )
    plan_start = datetime.strptime(start_date.replace("-", ""), "%Y%m%d")
    plan_end = datetime.strptime(end_date.replace("-", ""), "%Y%m%d")
    if (valuation := declared.get("index_valuation")) is not None:
        valuation_requirement = build_index_valuation_requirement(
            [valuation["index_symbol"]], start_date, end_date, valuation["fields"],
        )
        local = datetime.now(ZoneInfo("Asia/Shanghai"))
        _require_recent_index_valuation(valuation_requirement, local)
        if _index_publication_pending(str(valuation_requirement["end_date"]), local, allow_closed_session=True):
            raise ValueError("回测区间仍含未到发布窗口的指数估值。")
    requirements = partition_market_requirements(
        market_readiness_store,
        symbols=symbols, start=plan_start, end=plan_end,
        membership_fingerprint_value=fingerprint,
        security_master_snapshot_id=str(master_snapshot["snapshot_id"]),
        declared=declared,
    )
    # Backward-compatible aggregate requirement key: one partition when the
    # scope already fits, otherwise a full-window aggregate that is never
    # assessed directly (each partition is assessed independently).
    requirement = (
        requirements[0] if len(requirements) == 1
        else market_readiness_store.requirement(
            symbols=symbols, start_date=start_date, end_date=end_date,
            membership_fingerprint=fingerprint,
            security_master_snapshot_id=str(master_snapshot["snapshot_id"]),
            data_requirements=declared,
        )
    )
    requirement_plan = build_requirement_plan(requirements)
    members = security_master_store._execute(
        """SELECT symbol FROM security_master_snapshot_members
           WHERE snapshot_id=:snapshot AND symbol IN (SELECT jsonb_array_elements_text(:symbols))""",
        {"snapshot": master_snapshot["snapshot_id"], "symbols": symbols},
    )
    if {str(row["symbol"]) for row in members} != set(symbols):
        raise ValueError("stock pool contains symbols absent from the frozen security master")
    assessments: list[dict[str, object]] = []
    if assess_readiness:
        assessments = [market_readiness_store.assess(item) for item in requirements]
        readiness = (
            assessments[0] if len(assessments) == 1 else aggregate_market_readiness(assessments)
        )
    else:
        readiness = {"state": "unknown", "missing": []}
    if assess_readiness and readiness["state"] != "ready":
        if any(
            item.get("dataset") == "security_lifecycle"
            for assessment in assessments
            for item in assessment.get("missing", [])
            if isinstance(item, dict)
        ):
            raise ValueError("stock pool contains symbols absent from the frozen security master")
        if request_repair:
            for item, assessment in zip(requirements, assessments):
                if assessment.get("state") == "ready":
                    continue
                market_automation_store.request_data_repair(
                    requirement=item, requested_by=f"signal:{owner_principal}"
                )
    preparation = {
        "strategy_version_artifact_id": str(version["artifact_id"]),
        "strategy_version_id": str(version_content["version_id"]),
        "source_fingerprint": str(version_content["source_fingerprint"]),
        "script": script,
        "stock_pool_snapshot_id": str(pool_snapshot["snapshot_id"]),
        "stock_pool_id": str(pool_snapshot["pool_id"]),
        "membership_fingerprint": fingerprint,
        "symbols": symbols,
        "parameters": parameters,
        "execution": execution,
        "order_quantity": order_quantity,
    }
    return {
        "task": task,
        "version": version,
        "pool_snapshot": pool_snapshot,
        "preparation": preparation,
        "requirement": requirement,
        "requirement_plan": requirement_plan,
        "requirements": requirements,
        "readiness": readiness,
    }


def _authenticated_signal_submission_origin(
    request: Request, context: dict[str, str], task: dict[str, object],
) -> dict[str, str] | None:
    """Snapshot a verified human source without persisting its auth session."""
    session_id = request.headers.get("x-byq-session-id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        user = user_store.get_session_user(session_id)
    except (UserForbidden, ValueError):
        # Product-token/bootstrap callers remain able to submit their existing
        # business Job, but that Job has unknown origin and cannot auto-resume.
        return None
    except UserAuthPersistenceError as error:
        raise HTTPException(status_code=503, detail="user storage is unavailable") from error

    owner, workspace = context.get("owner_principal"), context.get("workspace_id")
    if (not isinstance(owner, str) or not isinstance(workspace, str)
            or user.get("username") != owner or context.get("actor_principal") != owner
            or task.get("owner_principal") != owner or task.get("workspace_id") != workspace
            or not isinstance(task.get("task_id"), str)
            or not isinstance(task.get("conversation_id"), str)):
        return None
    try:
        tenancy = workspace_tenancy_store.resolve_context(owner, workspace)
    except ValueError:
        return None
    if (tenancy.get("owner_user_id") != user.get("user_id")
            or tenancy.get("actor_principal") != owner
            or tenancy.get("workspace_id") != workspace):
        return None
    # No cookie, auth-session ID, or credentials cross this storage boundary.
    return {
        "schema_version": "signal-job-submission-origin.v1",
        "kind": "authenticated_human",
        "user_id": str(user["user_id"]),
        "owner_principal": owner,
        "workspace_id": workspace,
        "task_id": str(task["task_id"]),
        "conversation_id": str(task["conversation_id"]),
    }


def _submit_signal_component(
    data: dict[str, Any], context: dict[str, str], *, purpose: str, request: Request,
    agent_arguments: dict[str, Any] | None = None,
) -> dict[str, object]:
    task = _owned_research_entity("research_task", data.get("task_id"), context)
    acp_markers = (
        *_ACP_RUN_HEADERS, "x-byq-root-run-id", "x-byq-runtime-boot-id",
        "x-byq-acp-observation-id",
    )
    carries_acp_identity = (
        context.get("actor_principal") != context.get("owner_principal")
        or any(name in request.headers for name in acp_markers)
        or (MCP_BACKEND_PROOF_TOKEN is not None
            and request.headers.get("authorization") == f"Bearer {MCP_BACKEND_PROOF_TOKEN}")
    )
    explicit_execution = data.get("execute_after_approval") is True
    if explicit_execution and (purpose != "backtest_task" or not carries_acp_identity):
        raise HTTPException(status_code=403, detail="signed Agent execution intent is required")
    intent_authorization = {}
    agent_submission = purpose == "backtest_task" and carries_acp_identity
    submission_origin = None if agent_submission else _authenticated_signal_submission_origin(request, context, task)
    command = {key: value for key, value in data.items() if key not in {"trace_id", "idempotency_key"}}

    submission_origin_factory = None
    if agent_submission:
        if agent_arguments is None or not isinstance(agent_arguments, dict):
            raise AgentUnauthorized("exact raw ACP backtest arguments are required")
        scope = _acp_private_scope(request)
        if any(name not in request.headers for name in _ACP_RUN_HEADERS):
            raise HTTPException(status_code=401, detail="exact trusted ACP native Agent headers are required")
        depth_value = request.headers.get("x-byq-acp-depth")
        if depth_value not in {"0", "1"}:
            raise HTTPException(status_code=422, detail="invalid exact ACP Agent depth")
        trusted_identity = {
            "root_run_id": scope["root"],
            "runtime_boot_id": scope["boot_id"],
            "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
            "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
            "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
            "origin": request.headers.get("x-byq-acp-origin"),
            "depth": int(depth_value),
        }
        mcp_request_id = request.headers.get("x-byq-acp-observation-id")

        def submission_origin_factory(connection, _prepared, existing):
            admission = agent_store.authorize_acp_backtest_task_submission(
                connection,
                mcp_request_id=mcp_request_id,
                arguments=agent_arguments,
                task_id=data.get("task_id"),
                trusted_scope=scope,
                trusted_identity=trusted_identity,
                existing_job=existing,
            )
            effective, policy_sha256 = user_policy_store.evaluate_authorization_in_transaction(
                connection, context["owner_principal"], admission["authorization"]
            )
            if effective.get("authorized") is not True or effective.get("decision") != "allowed":
                raise AgentForbidden("current owner policy does not allow this backtest task admission")
            if explicit_execution:
                execution, _, denied = agent_store._authorize_agent_action_in_transaction(
                    connection, {"run_id": admission["authorization"]["run_id"],
                        "action": "byq_backtest_task_execute", "resource_type": "research_task",
                        "resource_id": data["task_id"]},
                    trusted_owner=scope["owner"], trusted_actor=scope["actor"],
                    trusted_session_id=scope["session"], trusted_dsh_run_id=scope["generation"],
                    trusted_boot_id=trusted_identity["runtime_boot_id"])
                if denied or execution.get("authorized") is not True:
                    raise AgentForbidden("ACP Agent cannot execute this backtest")
                execution, _ = user_policy_store.evaluate_authorization_in_transaction(
                    connection, context["owner_principal"], execution)
                if execution.get("authorized") is not True or execution.get("decision") != "allowed":
                    raise AgentForbidden("current owner policy does not allow backtest execution")
                intent_authorization.update(create=admission["authorization"], execute=execution)
            if admission["kind"] == "existing":
                # Preserve the original immutable admission snapshot on replay.
                return admission["origin"]
            return {**admission["origin"], "policy_snapshot_sha256": policy_sha256}

    def prepare() -> dict[str, object]:
        prepared = _prepare_signal_producer(
            data, owner_principal=context["owner_principal"], request_repair=False, assess_readiness=False,
        )
        requires_approval = purpose == "backtest_task" or "index_valuation" in prepared["requirement"].get("declared", {})
        if requires_approval and not explicit_execution:
            if _approved_strategy_artifact(
                context["owner_principal"], str(prepared["version"]["artifact_id"])
            ) is None:
                raise ValueError("strategy version must be approved before task creation")
        if data.get("experiment_id") is not None:
            experiment = _owned_research_entity("experiment", data["experiment_id"], context)
            if experiment["task_id"] != prepared["task"]["task_id"]:
                raise ValueError("experiment does not belong to task_id")
        return prepared

    return signal_job_store.submit_waiting(
        command=command, purpose=purpose, trusted_owner=context["owner_principal"],
        trusted_workspace=context["workspace_id"], trace_id=str(data.get("trace_id") or context["trace_id"]),
        idempotency_key=data.get("idempotency_key"), prepare=prepare,
        record_reference=paper_store.record_pool_reference_in_transaction,
        submission_origin=submission_origin,
        submission_origin_factory=submission_origin_factory,
        auto_execution_authorization=(lambda: intent_authorization) if explicit_execution else None,
    )


@app.post("/v1/research/signal-producer/jobs", status_code=202)
def create_signal_producer_job(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Freeze owner-scoped BYQ inputs before isolated strategy execution."""
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        data = _strategy_payload(
            payload,
            {
                "task_id", "experiment_id", "strategy_version_artifact_id",
                "stock_pool_snapshot_id", "start_date", "end_date", "parameters",
                "execution", "order_quantity", "trace_id", "idempotency_key",
            },
        )
        job = _submit_signal_component(data, context, purpose="signal_producer", request=request)
        return {"job": job}

    return _signal_producer_call(operation)


@app.get("/v1/research/signal-producer/jobs")
def list_signal_producer_jobs(request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    context = _required_agent_context(request)
    return _signal_producer_call(
        lambda: signal_job_store.list_jobs(
            trusted_owner=context["owner_principal"], limit=limit, offset=offset
        )
    )


@app.get("/v1/research/signal-producer/jobs/{job_id}")
def get_signal_producer_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _signal_producer_call(
        lambda: {"job": signal_job_store.get(job_id, trusted_owner=context["owner_principal"])}
    )


def _approved_strategy_artifact(owner_principal: str, version_artifact_id: str) -> str | None:
    for artifact in research_store.list_strategy_approvals(owner_principal=owner_principal):
        content = artifact.get("content")
        if (
            artifact.get("kind") == "strategy_approval"
            and artifact.get("status") == "validated"
            and isinstance(content, dict)
            and content.get("strategy_version_artifact_id") == version_artifact_id
            and content.get("decision") == "approved"
            and content.get("execution_authorized") is True
        ):
            return str(artifact["artifact_id"])
    return None


def _backtest_task_view(signal_job: dict[str, Any], *, owner_principal: str) -> dict[str, object]:
    approval_id = _approved_strategy_artifact(
        owner_principal, str(signal_job["strategy_version_artifact_id"])
    )
    snapshot_id = signal_job.get("result_artifact_id")
    backtest_job = None
    if isinstance(snapshot_id, str):
        backtest_job = backtest_store.find_by_signal_snapshot(
            owner_principal=owner_principal, signal_snapshot_artifact_id=snapshot_id
        )
    readiness = signal_job.get("readiness")
    return project_backtest_task(
        research_task_id=str(signal_job["task_id"]),
        strategy_version_artifact_id=str(signal_job["strategy_version_artifact_id"]),
        approval_artifact_id=approval_id,
        stock_pool_snapshot_id=str(signal_job["stock_pool_snapshot_id"]),
        readiness=readiness if isinstance(readiness, dict) else None,
        signal_job=signal_job,
        backtest_job=backtest_job,
    )


def _ml_backtest_task_view(
    prediction_run: dict[str, Any], *, owner_principal: str
) -> dict[str, object]:
    snapshot_id = prediction_run.get("signal_artifact_id")
    backtest_job = None
    if isinstance(snapshot_id, str):
        backtest_job = backtest_store.find_by_signal_snapshot(
            owner_principal=owner_principal, signal_snapshot_artifact_id=snapshot_id
        )
    signal_projection = {
        "job_id": prediction_run["prediction_run_id"],
        "status": prediction_run["status"],
        "attempt_count": prediction_run.get("attempt_count"),
        "result_artifact_id": snapshot_id,
        "error_code": prediction_run.get("error_code"),
        "error_detail": prediction_run.get("error_detail"),
    }
    return project_backtest_task(
        research_task_id=str(prediction_run["task_id"]),
        strategy_version_artifact_id=str(prediction_run["ml_strategy_artifact_id"]),
        approval_artifact_id=str(prediction_run["approval_artifact_id"]),
        stock_pool_snapshot_id=str(prediction_run["stock_pool_snapshot_id"]),
        readiness={"state": "ready", "source": "frozen_ml_prediction"},
        signal_job=signal_projection,
        backtest_job=backtest_job,
        backtest_task_id=task_id_from_ml_prediction(prediction_run["prediction_run_id"]),
        signal_cancellable=False,
    )


def _backtest_task_input(payload: object, *, include_idempotency: bool) -> dict[str, Any]:
    allowed = {
        "task_id", "experiment_id", "strategy_version_artifact_id",
        "stock_pool_snapshot_id", "start_date", "end_date", "parameters",
        "execution", "order_quantity",
    }
    if include_idempotency:
        allowed.update({"idempotency_key", "execute_after_approval"})
    data = _strategy_payload(payload, allowed)
    if "execute_after_approval" in data and type(data["execute_after_approval"]) is not bool:
        raise ValueError("execute_after_approval must be a boolean")
    return data


@app.post("/v1/research/backtest-tasks/prepare")
def prepare_backtest_task(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Read-only preflight; no AgentRun, repair request, signal job, or backtest job."""
    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        data = _backtest_task_input(payload, include_idempotency=False)
        prepared = _prepare_signal_producer(
            data, owner_principal=context["owner_principal"], request_repair=False
        )
        version = prepared["version"]
        approval_id = _approved_strategy_artifact(
            context["owner_principal"], str(version["artifact_id"])
        )
        return {"task": project_backtest_task(
            research_task_id=str(prepared["task"]["task_id"]),
            strategy_version_artifact_id=str(version["artifact_id"]),
            approval_artifact_id=approval_id,
            stock_pool_snapshot_id=str(prepared["pool_snapshot"]["snapshot_id"]),
            readiness=prepared["readiness"],
        )}

    return _backtest_task_call(operation)


@app.post("/v1/research/backtest-tasks", status_code=202)
def create_backtest_task(payload: dict[str, Any], request: Request) -> dict[str, object]:
    """Create the existing signal-preparation component and return its derived facade."""
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        data = _backtest_task_input(payload, include_idempotency=True)
        job = _submit_signal_component(data, context, purpose="backtest_task", request=request,
                                       agent_arguments=payload)
        return {"task": _backtest_task_view(job, owner_principal=context["owner_principal"])}

    return _backtest_task_call(operation)


@app.get("/v1/research/backtest-tasks/reconcile")
def reconcile_backtest_task_submission(request: Request, task_id: str, idempotency_key: str) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        _owned_research_entity("research_task", task_id, context)
        job = signal_job_store.find_submission(
            task_id, idempotency_key, trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        )
        result: dict[str, object] = {
            "schema_version": "backtest-task-submission-reconciliation.v1",
            "task_id": task_id.strip(), "idempotency_key": idempotency_key.strip(),
            "status": "confirmed" if job is not None else "outcome_unknown",
        }
        if job is not None:
            result["receipt"] = {"backtest_task_id": task_id_from_signal_job(job["job_id"]),
                "signal_producer_job_id": job["job_id"], "signal_status": job["status"]}
        return result

    return _backtest_task_call(operation)


@app.get("/v1/research/backtest-tasks/{backtest_task_id}")
def get_backtest_task(backtest_task_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        if is_ml_backtest_task(backtest_task_id):
            ml_context = _required_agent_context(request, include_workspace=True)
            prediction_run = ml_prediction_store.get(
                ml_prediction_id_from_task(backtest_task_id),
                trusted_workspace=ml_context["workspace_id"],
                trusted_owner=ml_context["owner_principal"],
            )
            return {"task": _ml_backtest_task_view(
                prediction_run, owner_principal=ml_context["owner_principal"]
            )}
        signal_job = signal_job_store.get(
            signal_job_id_from_task(backtest_task_id),
            trusted_owner=context["owner_principal"],
        )
        return {"task": _backtest_task_view(signal_job, owner_principal=context["owner_principal"])}

    return _backtest_task_call(operation)


@app.post("/v1/research/backtest-tasks/{backtest_task_id}/execute")
def execute_backtest_task(backtest_task_id: str, request: Request) -> dict[str, object]:
    """Materialize and run only after the trusted worker produced a frozen snapshot."""
    context = _required_agent_context(request)

    def operation() -> dict[str, object]:
        if is_ml_backtest_task(backtest_task_id):
            ml_context = _required_agent_context(request, include_workspace=True)
            prediction_run = ml_prediction_store.get(
                ml_prediction_id_from_task(backtest_task_id),
                trusted_workspace=ml_context["workspace_id"],
                trusted_owner=ml_context["owner_principal"],
            )
            current = _ml_backtest_task_view(
                prediction_run, owner_principal=ml_context["owner_principal"]
            )
            if current["phase"] not in {"ready_to_execute", "queued"}:
                return {"task": current}
            references = current["references"]
            backtest_job_id = references.get("backtest_job_id")
            if backtest_job_id is None:
                created = create_backtest_job(
                    {
                        "task_id": prediction_run["task_id"],
                        "experiment_id": prediction_run.get("experiment_id"),
                        "strategy_version_artifact_id": prediction_run["ml_strategy_artifact_id"],
                        "approval_artifact_id": prediction_run["approval_artifact_id"],
                        "signal_snapshot_artifact_id": prediction_run["signal_artifact_id"],
                        "stock_pool_snapshot_id": prediction_run["stock_pool_snapshot_id"],
                        "trace_id": ml_context["trace_id"],
                        "idempotency_key": f"backtest-task-{backtest_task_id.removeprefix('backtesttask_ml_')}",
                    },
                    request,
                )
                backtest_job_id = created["job"]["job_id"]
            job = backtest_store.get(backtest_job_id)
            if job["status"] == "queued":
                run_backtest_job(str(backtest_job_id), request)
            refreshed = ml_prediction_store.get(
                prediction_run["prediction_run_id"],
                trusted_workspace=ml_context["workspace_id"],
                trusted_owner=ml_context["owner_principal"],
            )
            return {"task": _ml_backtest_task_view(
                refreshed, owner_principal=ml_context["owner_principal"]
            )}
        signal_job = signal_job_store.get(
            signal_job_id_from_task(backtest_task_id),
            trusted_owner=context["owner_principal"],
        )
        current = _backtest_task_view(signal_job, owner_principal=context["owner_principal"])
        if current["phase"] not in {"ready_to_execute", "queued"}:
            return {"task": current}
        references = current["references"]
        backtest_job_id = references.get("backtest_job_id")
        if backtest_job_id is None:
            created = create_backtest_job(
                {
                    "task_id": signal_job["task_id"],
                    "experiment_id": signal_job.get("experiment_id"),
                    "strategy_version_artifact_id": signal_job["strategy_version_artifact_id"],
                    "approval_artifact_id": references["approval_artifact_id"],
                    "signal_snapshot_artifact_id": signal_job["result_artifact_id"],
                    "stock_pool_snapshot_id": signal_job["stock_pool_snapshot_id"],
                    "trace_id": context["trace_id"],
                    "idempotency_key": f"backtest-task-{backtest_task_id.removeprefix('backtesttask_')}",
                },
                request,
            )
            backtest_job_id = created["job"]["job_id"]
        job = backtest_store.get(backtest_job_id)
        if job["status"] == "queued":
            run_backtest_job(str(backtest_job_id), request)
        refreshed = signal_job_store.get(
            signal_job_id_from_task(backtest_task_id),
            trusted_owner=context["owner_principal"],
        )
        return {"task": _backtest_task_view(refreshed, owner_principal=context["owner_principal"])}

    return _backtest_task_call(operation)


@app.post("/v1/research/backtest-tasks/{backtest_task_id}/cancel")
def cancel_backtest_task(
    backtest_task_id: str, payload: dict[str, Any], request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        _require_agent_cancellation_approval(
            payload,
            expected_action="byq_backtest_task_cancel",
            expected_resource_type="backtest_task",
            expected_resource_id=backtest_task_id,
            context=context,
        )
        if is_ml_backtest_task(backtest_task_id):
            ml_context = context
            prediction_run = ml_prediction_store.get(
                ml_prediction_id_from_task(backtest_task_id),
                trusted_workspace=ml_context["workspace_id"],
                trusted_owner=ml_context["owner_principal"],
            )
            current = _ml_backtest_task_view(
                prediction_run, owner_principal=ml_context["owner_principal"]
            )
            backtest_job_id = current["references"].get("backtest_job_id")
            if isinstance(backtest_job_id, str):
                cancel_backtest_job(backtest_job_id, request)
            refreshed = ml_prediction_store.get(
                prediction_run["prediction_run_id"],
                trusted_workspace=ml_context["workspace_id"],
                trusted_owner=ml_context["owner_principal"],
            )
            return {"task": _ml_backtest_task_view(
                refreshed, owner_principal=ml_context["owner_principal"]
            )}
        signal_job = signal_job_store.get(
            signal_job_id_from_task(backtest_task_id),
            trusted_owner=context["owner_principal"],
        )
        current = _backtest_task_view(signal_job, owner_principal=context["owner_principal"])
        backtest_job_id = current["references"].get("backtest_job_id")
        if isinstance(backtest_job_id, str):
            cancel_backtest_job(backtest_job_id, request)
        else:
            signal_job_store.cancel(
                signal_job["job_id"], trusted_owner=context["owner_principal"]
            )
        refreshed = signal_job_store.get(
            signal_job["job_id"], trusted_owner=context["owner_principal"]
        )
        return {"task": _backtest_task_view(refreshed, owner_principal=context["owner_principal"])}

    return _backtest_task_call(operation)


@app.post("/v1/research/backtests", status_code=202)
def create_backtest_job(
    payload: dict[str, Any], request: Request, projection: str = "full",
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        validation_payload = dict(payload)
        stock_pool_snapshot_id = validation_payload.pop("stock_pool_snapshot_id", None)
        backtest_request = _validated_backtest_request(validation_payload)
        task = research_store.get_task(backtest_request["task_id"])
        if task["owner_principal"] != context["owner_principal"] or task["workspace_id"] != context["workspace_id"]:
            raise ResearchNotFound("research task not found")
        if stock_pool_snapshot_id is not None:
            snapshot = paper_store.get_pool_snapshot(
                stock_pool_snapshot_id, trusted_owner=context["owner_principal"]
            )
            pool = paper_store.get_pool(snapshot["pool_id"], trusted_owner=context["owner_principal"])
            if pool["status"] != "active":
                raise ValueError("stock pool must be active for a new backtest reference")
            manifest = backtest_request["manifest"]
            universe = manifest.get("universe") if isinstance(manifest, dict) else None
            if not isinstance(universe, dict) or not isinstance(universe.get("symbols"), list):
                raise ValueError("backtest manifest universe is invalid")
            pool_symbols = {item["symbol"] for item in snapshot.get("members", [])}
            requested = {str(item) for item in universe["symbols"]}
            if not requested.issubset(pool_symbols):
                raise ValueError("backtest universe escapes the stock pool snapshot")
            frozen_universe = dict(universe)
            frozen_universe["universe_id"] = snapshot["pool_id"]
            frozen_universe["version_id"] = snapshot["snapshot_id"]
            frozen_universe["membership_fingerprint"] = membership_fingerprint(requested)
            frozen_universe["stock_pool_snapshot_id"] = snapshot["snapshot_id"]
            source = manifest.get("source", {})
            rebuilt, manifest_id = build_manifest(
                strategy_version_artifact_id=backtest_request["strategy_version_artifact_id"],
                approval_artifact_id=backtest_request["approval_artifact_id"],
                universe=frozen_universe,
                bars=manifest["bars"], signals=manifest["signals"],
                corporate_actions=manifest["corporate_actions"],
                benchmark=manifest.get("benchmark", []), execution=manifest["execution"],
                index_valuation_proof=source.get("index_valuation_proof") if isinstance(source, dict) else None,
            )
            backtest_request["manifest"] = rebuilt
            backtest_request["input_manifest_id"] = manifest_id
            backtest_request["stock_pool_snapshot_id"] = snapshot["snapshot_id"]
        job = backtest_store.create(backtest_request, owner_principal=context["owner_principal"])
        if stock_pool_snapshot_id is not None:
            paper_store.record_pool_reference(
                stock_pool_snapshot_id,
                domain="backtest",
                reference_id=job["job_id"],
                trusted_owner=context["owner_principal"],
            )
        return {"job": project_backtest_summary(job) if projection == "summary" else job}

    return _backtest_call(operation)


@app.get("/v1/research/backtests/options")
def backtest_options(request: Request) -> dict[str, object]:
    """Return runnable backtest options for the wizard (Phase 32, ADR-0017).

    Aggregates validated strategy versions that have an approved
    strategy_approval for the caller, with the task/approval identities the
    wizard needs to submit a backtest referencing a signal_snapshot.
    """
    context = _required_agent_context(request, include_workspace=True)
    versions_list = research_store.list_validated_strategy_versions(
        owner_principal=context["owner_principal"]
    )
    artifacts = versions_list + research_store.list_strategy_approvals(
        owner_principal=context["owner_principal"]
    )
    artifacts = [item for item in artifacts if item.get("workspace_id") == context["workspace_id"]]
    versions = {
        item["artifact_id"]: item
        for item in artifacts
        if item["kind"] == "strategy_version" and item["status"] == "validated"
    }
    approved_by_version: dict[str, str] = {}
    for item in artifacts:
        if item["kind"] != "strategy_approval" or item["status"] != "validated":
            continue
        content = item["content"]
        if not isinstance(content, dict):
            continue
        if content.get("decision") != "approved" or content.get("execution_authorized") is not True:
            continue
        version_id = content.get("strategy_version_artifact_id")
        if isinstance(version_id, str) and version_id in versions and version_id not in approved_by_version:
            approved_by_version[version_id] = item["artifact_id"]
    options: list[dict[str, object]] = []
    for version_id, item in versions.items():
        if version_id not in approved_by_version:
            continue
        content = item["content"]
        if not isinstance(content, dict):
            continue
        snapshot = content.get("snapshot")
        data_requirements = (
            snapshot.get("data_requirements")
            if isinstance(snapshot, dict) and isinstance(snapshot.get("data_requirements"), dict)
            else {}
        )
        benchmark_symbol = data_requirements.get("benchmark")
        options.append(
            {
                "strategy_version_artifact_id": version_id,
                "task_id": item["task_id"],
                "approval_artifact_id": approved_by_version[version_id],
                "strategy_id": content.get("strategy_id"),
                "strategy_version_id": content.get("version_id"),
                "benchmark_symbol": benchmark_symbol if isinstance(benchmark_symbol, str) else None,
            }
        )
    return {"options": options}


@app.get("/v1/research/backtests/catalog")
def list_backtest_catalog(
    request: Request, query: str = "", status: str = "", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _backtest_call(lambda: backtest_store.list_backtest_summaries(
        owner_principal=context["owner_principal"], query=query, status=status,
        workspace_id=context["workspace_id"], limit=limit, offset=offset,
    ))


@app.get("/v1/research/backtests/reconcile")
def reconcile_backtest_submission(request: Request, task_id: str, idempotency_key: str) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        _owned_research_entity("research_task", task_id, context)
        return backtest_store.reconcile_submission(
            task_id, idempotency_key, trusted_owner=context["owner_principal"],
            trusted_workspace=context["workspace_id"],
        )

    return _backtest_call(operation)


@app.get("/v1/research/backtests/{job_id}")
def get_backtest_job(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.get(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        return {"job": job, "business_job": project_business_job("BACKTEST", job)}

    return _backtest_call(operation)


@app.get("/v1/research/backtests/{job_id}/summary")
def get_backtest_job_summary(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.get_backtest_summary(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        return {"job": job}

    return _backtest_call(operation)


@app.get("/v1/research/backtests/{job_id}/manifest")
def get_backtest_job_manifest(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.get_backtest_summary(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        return {"job_id": job_id, "input_manifest": backtest_store.get_input_manifest(job_id)}

    return _backtest_call(operation)


@app.get("/v1/research/backtests/{job_id}/result")
def get_backtest_result(job_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    job = _backtest_call(lambda: backtest_store.get(job_id))
    if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
        raise HTTPException(status_code=404, detail="backtest result not found")
    reference = job.get("result_reference")
    if not isinstance(reference, dict):
        raise HTTPException(status_code=409, detail="backtest job has no result yet")
    try:
        result = load_result(backtest_objects, reference)
    except ObjectIntegrityError as error:
        raise HTTPException(status_code=503, detail="backtest result object is unavailable") from error
    return {"job_id": job_id, "result": result}


def _backtest_feature_diagnostics(
    *, owner_principal: str, workspace_id: str, signal_snapshot_artifact_id: object,
) -> dict[str, object] | None:
    if not isinstance(signal_snapshot_artifact_id, str):
        return None
    try:
        snapshot = research_store.get_artifact(signal_snapshot_artifact_id)
    except ResearchNotFound:
        return None
    if (snapshot.get("owner_principal") != owner_principal
            or snapshot.get("workspace_id") != workspace_id
            or snapshot.get("kind") != "signal_snapshot"):
        return None
    content = snapshot.get("content")
    source = content.get("source") if isinstance(content, dict) else None
    lineage = source.get("ml_lineage") if isinstance(source, dict) else None
    feature_id = lineage.get("feature_snapshot_artifact_id") if isinstance(lineage, dict) else None
    if not isinstance(feature_id, str):
        return None
    try:
        feature = research_store.get_artifact(feature_id)
    except ResearchNotFound:
        return None
    if (feature.get("owner_principal") != owner_principal
            or feature.get("workspace_id") != workspace_id
            or feature.get("kind") != "ml_feature_snapshot"):
        return None
    feature_content = feature.get("content")
    if not isinstance(feature_content, dict):
        return None
    coverage = feature_content.get("coverage")
    excluded = feature_content.get("excluded")
    return {
        "coverage": coverage if isinstance(coverage, dict) else {},
        "excluded": excluded if isinstance(excluded, dict) else {},
        "reason_definitions": {
            "warmup_or_missing": "required rolling history is unavailable within the point-in-time universe",
            "label_outside_split": "future label would cross the declared split boundary",
            "non_finite": "feature or label is not finite",
        },
    }


@app.get("/v1/research/backtests/{job_id}/analysis")
def get_backtest_analysis(
    job_id: str, request: Request, section: str = "summary", limit: int = 50,
    offset: int = 0, query: str = "",
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.analysis_context(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest analysis not found")
        reference = job.get("result_reference_json")
        if not isinstance(reference, dict):
            raise BacktestConflict("backtest job has no result yet")
        try:
            result = load_result(backtest_objects, reference)
        except ObjectIntegrityError as error:
            raise BacktestStorageError("backtest result object is unavailable") from error
        diagnostics = _backtest_feature_diagnostics(
            owner_principal=context["owner_principal"],
            workspace_id=context["workspace_id"],
            signal_snapshot_artifact_id=job.get("signal_snapshot_artifact_id"),
        )
        analysis = build_backtest_analysis(
            result, section=section, limit=limit, offset=offset, query=query,
            execution=job.get("execution") if isinstance(job.get("execution"), dict) else {},
            feature_diagnostics=diagnostics,
        )
        return {"job_id": job_id, "analysis": analysis}

    return _backtest_call(operation)


@app.get("/v1/research/backtests")
def list_backtest_jobs(request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _backtest_call(lambda: backtest_store.list_backtests(
        owner_principal=context["owner_principal"], workspace_id=context["workspace_id"]
    ))


@app.post("/v1/research/backtests/{job_id}/run")
def run_backtest_job(
    job_id: str, request: Request, projection: str = "full",
) -> dict[str, object]:
    """Acknowledge a queued Job; the independent worker owns computation."""
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.get(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        return {"job": project_backtest_summary(job) if projection == "summary" else job}

    return _backtest_call(operation)


@app.post("/v1/research/backtests/{job_id}/cancel")
def cancel_backtest_job(
    job_id: str, request: Request, projection: str = "full",
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)

    def operation() -> dict[str, object]:
        job = backtest_store.get(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        updated = backtest_store.cancel(job_id)
        return {"job": project_backtest_summary(updated) if projection == "summary" else updated}

    return _backtest_call(operation)

@app.delete("/v1/research/backtests/{job_id}")
def delete_backtest_job(
    job_id: str, request: Request, projection: str = "full",
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def operation() -> dict[str, object]:
        job = backtest_store.get(job_id)
        if job["owner_principal"] != context["owner_principal"] or job["workspace_id"] != context["workspace_id"]:
            raise BacktestNotFound("backtest job not found")
        deleted = backtest_store.delete(job_id, owner_principal=context["owner_principal"])
        _gc_deleted_backtest_objects(deleted, owner_principal=context["owner_principal"])
        return {"job": project_backtest_summary(deleted) if projection == "summary" else deleted}

    return _backtest_call(operation)


def _gc_deleted_backtest_objects(deleted_job: dict[str, object], *, owner_principal: str) -> None:
    """Best-effort garbage collection of a deleted job's result object.

    Result objects are content-addressed and may be shared across jobs, so the
    object is removed only when no other stored job still references it. GC is
    a pure side effect; the DELETE response contract is unchanged.
    """
    reference = deleted_job.get("result_reference")
    if not isinstance(reference, dict):
        return
    try:
        live_references = backtest_store.all_result_references()
        backtest_objects.delete_if_unreferenced(
            reference,
            live_references=live_references,
            actor_scope=owner_principal,
            owner_scope=deleted_job.get("owner_principal", owner_principal),
        )
    except (BacktestError, OSError):
        return


@app.get("/v1/agents/roles")
def get_agent_roles() -> dict[str, object]:
    """Return the versioned BYQ role catalogue, not DSH implementation state."""

    return {"roles": role_catalog()}


@app.post("/v1/agents/runs", status_code=201)
def start_agent_run(payload: dict[str, Any], request: Request) -> dict[str, object]:
    acp_headers_present = any(name in request.headers for name in _ACP_RUN_HEADERS)
    proof_auth = f"Bearer {MCP_BACKEND_PROOF_TOKEN}" if MCP_BACKEND_PROOF_TOKEN else ""
    proof_bearer_supplied = bool(proof_auth) and secrets.compare_digest(
        request.headers.get("authorization", "").encode("utf-8"), proof_auth.encode("utf-8"))
    if acp_headers_present:
        _require_mcp_backend_proof_bearer(request)
        if any(name not in request.headers for name in _ACP_RUN_HEADERS):
            raise HTTPException(status_code=422, detail="exact ACP native Agent registration headers required")
        acp_scope = _acp_private_scope(request)
        context = _required_agent_context(request, payload, include_workspace=True)
        native_depth = request.headers.get("x-byq-acp-depth")
        if native_depth not in {"0", "1"}:
            raise HTTPException(status_code=422, detail="ACP Product delegate depth must be 0 or 1")
        parent_session = request.headers.get("x-byq-acp-native-parent-session-id")
        acp_registration = {
            "root_run_id": request.headers.get("x-byq-root-run-id"),
            "runtime_boot_id": request.headers.get("x-byq-runtime-boot-id"),
            "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
            "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
            "native_parent_session_id": parent_session or None,
            "origin": request.headers.get("x-byq-acp-origin"),
            "depth": int(native_depth),
        }
    else:
        if proof_bearer_supplied:
            raise HTTPException(status_code=401, detail="ACP native Agent registration headers are required")
        context = _required_agent_context(request, payload)
        acp_registration = None
    request_payload = dict(payload)
    for field, value in context.items():
        # workspace_id is an authorization-boundary value supplied through the
        # trusted header and passed separately as trusted_workspace; it is not
        # a start_run payload field and would otherwise be rejected as unknown.
        if value is not None and field != "workspace_id":
            request_payload[field] = value
    return _agent_call(lambda: {"run": agent_store.start_run(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
        trusted_workspace=request.headers.get("x-byq-workspace-id"),
        trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"),
        trusted_root_run_id=acp_scope["root"] if acp_registration is not None else None,
        trusted_acp_registration=acp_registration,
        require_runtime_binding=context["actor_principal"] == f"byq-product-agent-{context['session_id']}",
    )})


@app.get("/v1/agents/runs/registration-receipt")
def get_agent_registration_receipt(request: Request, idempotency_key: str) -> dict:
    context = _required_agent_context(request, include_workspace=True)
    return _agent_call(lambda: {"run": agent_store.registration_receipt(idempotency_key, **context)})


@app.post("/v1/agents/authorize")
def authorize_agent_action(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    clean_payload = {
        key: value for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }

    def operation() -> dict[str, object]:
        base = agent_store.authorize(
            clean_payload,
            trusted_owner=context["owner_principal"],
            trusted_actor=context["actor_principal"],
            trusted_session_id=context["session_id"],
            trusted_dsh_run_id=context["dsh_run_id"],
            trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"),
        )
        effective = user_policy_store.evaluate_authorization(context["owner_principal"], base)
        if effective.get("decision") == "policy_denied":
            agent_store.record_audit(
                {
                    "run_id": clean_payload.get("run_id"),
                    "action": "policy.enforce",
                    "outcome": "denied",
                    "resource_type": clean_payload.get("resource_type"),
                    "resource_id": clean_payload.get("resource_id"),
                    "detail": {
                        "domain_action": clean_payload.get("action"),
                        "policy_rule_id": effective.get("policy_rule_id"),
                    },
                },
                trusted_owner=context["owner_principal"],
                trusted_actor=context["actor_principal"],
            )
        return {"authorization": effective}

    return _agent_call(operation)


@app.post("/v1/agents/audit", response_model=None)
def record_agent_audit(payload: dict[str, Any], request: Request) -> Any:
    observation_header_present = "x-byq-acp-observation-id" in request.headers
    acp_identity_headers_present = any(name in request.headers for name in _ACP_RUN_HEADERS)
    supplied_backend_proof = bool(MCP_BACKEND_PROOF_TOKEN) and secrets.compare_digest(
        request.headers.get("authorization", "").encode("utf-8"),
        f"Bearer {MCP_BACKEND_PROOF_TOKEN}".encode("utf-8"),
    )
    if (observation_header_present or acp_identity_headers_present
            or supplied_backend_proof):
        if not observation_header_present:
            raise HTTPException(status_code=422, detail="ACP audit identity requires its exact ingress observation")
        if any(name not in request.headers for name in _ACP_RUN_HEADERS):
            raise HTTPException(status_code=401, detail="exact trusted ACP native Agent headers are required")
        observation_id = request.headers.get("x-byq-acp-observation-id")
        if not isinstance(observation_id, str) or re.fullmatch(r"[0-9a-f]{32}", observation_id) is None:
            raise HTTPException(status_code=422, detail="invalid exact ACP audit observation id")
        depth_value = request.headers.get("x-byq-acp-depth")
        if depth_value not in {"0", "1"}:
            raise HTTPException(status_code=422, detail="invalid exact ACP Agent depth")
        scope = _acp_private_scope(request)
        trusted_identity = {
            "root_run_id": scope["root"],
            "runtime_boot_id": scope["boot_id"],
            "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
            "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
            "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
            "origin": request.headers.get("x-byq-acp-origin"),
            "depth": int(depth_value),
        }
        result = _agent_call(lambda: agent_store.record_acp_agent_audit(
            payload, trusted_scope=scope, trusted_identity=trusted_identity,
            mcp_request_id=observation_id))
        if result.get("status") == "validation_refused":
            return JSONResponse(status_code=422, content={"detail": result["refusal_receipt"]})
        return {"audit": result["audit"]}

    context = _required_agent_context(request, payload)
    return _agent_call(lambda: {"audit": agent_store.record_audit(
        {key: value for key, value in payload.items() if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}},
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.get("/v1/agents/runs/{run_id}/audit")
def get_agent_audit(run_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _agent_call(lambda: agent_store.list_audit(run_id, trusted_owner=context["owner_principal"]))


@app.post("/v1/agents/approvals", status_code=201)
def create_agent_approval(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _agent_call(lambda: {"approval": agent_store.create_approval(
        {key: value for key, value in payload.items() if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}},
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
        trusted_session_id=context["session_id"],
        trusted_dsh_run_id=context["dsh_run_id"],
        trusted_boot_id=request.headers.get("x-byq-runtime-boot-id"),
    )})


@app.get("/v1/agents/approvals/{approval_id}")
def get_agent_approval(approval_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _agent_call(lambda: {"approval": _agent_approval_with_preview(
        agent_store.get_approval(approval_id, trusted_owner=context["owner_principal"]),
        trusted_owner=context["owner_principal"],
    )})


def _agent_approval_with_preview(approval: dict[str, object], *, trusted_owner: str) -> dict[str, object]:
    if approval.get("action") != "byq_ml_training_create":
        return approval
    try:
        preview = ml_training_store.receipt_watch_preview(
            approval.get("resource_id"), trusted_workspace=str(approval.get("run_workspace")),
            trusted_owner=trusted_owner,
        )
    except (MLTrainingNotFound, ValueError):
        preview = None
    return {**approval, "resource_preview": preview}


@app.get("/v1/agents/approvals")
def list_agent_approvals(
    request: Request, status: str | None = None, limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request)
    def operation() -> dict[str, object]:
        result = agent_store.list_approvals(
            trusted_owner=context["owner_principal"], status=status, limit=limit, offset=offset,
        )
        return {**result, "approvals": [
            _agent_approval_with_preview(item, trusted_owner=context["owner_principal"])
            for item in result["approvals"]
        ]}
    return _agent_call(operation)


@app.post("/v1/agents/approvals/{approval_id}/decision")
def decide_agent_approval(approval_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    request_payload = dict(payload)
    request_payload["approval_id"] = approval_id
    result = _agent_call(lambda: {"approval": agent_store.decide_approval(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
        trusted_workspace=context["workspace_id"],
    )})
    # Approval and the exact pending ResearchTask action have already committed
    # atomically. This POST may reconcile only that action ID. A crash here
    # leaves a visible pending status on the read-only approval projection, and
    # an identical POST can safely retry the same reconciliation.
    approval = result["approval"]
    action = approval.get("business_action")
    if isinstance(action, dict) and action.get("status") == "pending":
        trusted_context = {
            "owner_principal": context["owner_principal"],
            "workspace_id": context["workspace_id"],
        }
        try:
            research_store.reconcile_research_task_action(
                action["task_id"], action["action_id"], trusted_context=trusted_context)
        except Exception:  # noqa: BLE001 - the durable pending action remains visible for exact replay
            logger.warning("ResearchTask action remains pending after approval decision",
                           extra={"approval_id": approval_id,
                                  "action_id": action.get("action_id"),
                                  "task_id": action.get("task_id")})
        result["approval"] = _agent_call(lambda: agent_store.get_approval(
            approval_id, trusted_owner=context["owner_principal"]))
    return result


@app.post("/v1/agents/approvals/{approval_id}/continuation")
def update_agent_approval_continuation(
    approval_id: str, payload: dict[str, Any], request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    if "continuation_root_id" in payload:
        _require_gateway_service_bearer(request)
    if set(payload) - {
        "status", "expected_attempt", "continuation_root_id", "owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id",
    }:
        raise HTTPException(status_code=422, detail="continuation request has invalid fields")
    return _agent_call(lambda: {"approval": agent_store.set_continuation_status(
        approval_id, payload.get("status"), trusted_owner=context["owner_principal"],
        expected_attempt=payload.get("expected_attempt"), continuation_root_id=payload.get("continuation_root_id"),
    )})


@app.get("/v1/learning/receipts")
def get_learning_receipt(request: Request, kind: str, idempotency_key: str, task_id: str | None = None, run_id: str | None = None):
    context = _required_agent_context(request, include_workspace=True)
    return _learning_call(lambda: learning_store.reconcile_submission(kind, idempotency_key,
        task_id=task_id, run_id=run_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"]))


@app.post("/v1/learning/runs", status_code=201)
def start_learning_run(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["trace_id"] = context["trace_id"]
    return _learning_call(lambda: {"run": learning_store.start_run(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.get("/v1/learning/runs/{run_id}")
def get_learning_run(run_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _learning_call(lambda: {"run": learning_store.get_run(
        run_id,
        trusted_owner=context["owner_principal"],
    )})


@app.post("/v1/learning/runs/{run_id}/iterations", status_code=201)
def record_learning_iteration(run_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["run_id"] = run_id
    request_payload["trace_id"] = context["trace_id"]
    return _learning_call(lambda: learning_store.record_iteration(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    ))


@app.get("/v1/learning/runs/{run_id}/iterations")
def list_learning_iterations(run_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _learning_call(lambda: learning_store.list_iterations(
        run_id,
        trusted_owner=context["owner_principal"],
    ))


@app.post("/v1/learning/runs/{run_id}/review")
def review_learning_run(run_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["run_id"] = run_id
    return _learning_call(lambda: {"run": learning_store.review_run(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.post("/v1/learning/signals", status_code=201)
def create_evaluation_signal(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["trace_id"] = context["trace_id"]
    return _learning_call(lambda: {"signal": learning_store.create_signal(
        request_payload,
        trusted_owner=context["owner_principal"],
    )})


@app.get("/v1/learning/signals/{signal_id}")
def get_evaluation_signal(signal_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _learning_call(lambda: {"signal": learning_store.get_signal(
        signal_id,
        trusted_owner=context["owner_principal"],
    )})


@app.post("/v1/learning/experiments/compare")
def compare_experiments(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    return _learning_call(lambda: learning_store.compare_experiments(
        request_payload,
        trusted_owner=context["owner_principal"],
    ))


@app.post("/v1/learning/lessons", status_code=201)
def propose_lesson(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["trace_id"] = context["trace_id"]
    return _learning_call(lambda: learning_store.propose_lesson(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    ))


@app.get("/v1/learning/lessons/{lesson_id}")
def get_lesson(lesson_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _learning_call(lambda: {"lesson": learning_store.get_lesson(
        lesson_id,
        trusted_owner=context["owner_principal"],
    )})


@app.post("/v1/learning/lessons/{lesson_id}/review")
def review_lesson(lesson_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["lesson_id"] = lesson_id
    return _learning_call(lambda: {"lesson": learning_store.review_lesson(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.post("/v1/engineering/tasks", status_code=201)
def create_engineering_task(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["trace_id"] = context["trace_id"]
    return _engineering_call(lambda: {"task": engineering_store.create_task(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.get("/v1/engineering/tasks")
def list_engineering_tasks(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _engineering_call(lambda: engineering_store.list_tasks(
        trusted_owner=context["owner_principal"],
    ))


@app.get("/v1/engineering/tasks/{task_id}")
def get_engineering_task(task_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _engineering_call(lambda: {"task": engineering_store.get_task(
        task_id,
        trusted_owner=context["owner_principal"],
    )})


@app.post("/v1/engineering/tasks/{task_id}/transitions", status_code=201)
def transition_engineering_task(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["task_id"] = task_id
    return _engineering_call(lambda: {"task": engineering_store.transition(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.post("/v1/engineering/tasks/{task_id}/evidence", status_code=200)
def report_engineering_evidence(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["task_id"] = task_id
    return _engineering_call(lambda: {"task": engineering_store.report_evidence(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.post("/v1/engineering/tasks/{task_id}/merge")
def record_human_engineering_merge(task_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    request_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}
    }
    request_payload["task_id"] = task_id
    return _engineering_call(lambda: {"task": engineering_store.record_human_merge(
        request_payload,
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.post("/v1/paper/accounts", status_code=201)
def create_paper_account(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    if not isinstance(payload.get("idempotency_key"), str) or not payload["idempotency_key"].strip():
        raise HTTPException(status_code=422, detail="paper account creation requires idempotency_key")
    return _paper_call(lambda: {"account": paper_store.create_account(
        {key: value for key, value in payload.items() if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}},
        trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.get("/v1/paper/receipts")
def get_paper_receipt(request: Request, operation: str, idempotency_key: str, account_id: str | None = None):
    context = _required_agent_context(request, include_workspace=True)
    return _paper_call(lambda: paper_store.reconcile_command(operation,idempotency_key,account_id=account_id,
        trusted_owner=context["owner_principal"],trusted_workspace=context["workspace_id"]))


@app.get("/v1/paper/accounts/{account_id}")
def get_paper_account(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"account": paper_store.get_account(
        account_id,
        trusted_owner=context["owner_principal"],
    )})


@app.get("/v1/paper/accounts")
def list_paper_accounts(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_accounts(trusted_owner=context["owner_principal"]))


@app.delete("/v1/paper/accounts/{account_id}")
def delete_paper_account(account_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: paper_store.delete_account(
        account_id,
        {key: value for key, value in payload.items() if key not in {
            "owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"
        }},
        trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    ))


@app.post("/v1/paper/pools", status_code=201)
def create_stock_pool(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    if not isinstance(payload.get("idempotency_key"), str) or not payload["idempotency_key"].strip():
        raise HTTPException(status_code=422, detail="stock pool creation requires idempotency_key")
    return _paper_call(lambda: {"pool": paper_store.create_pool(
        {key: value for key, value in payload.items() if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}},
        trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.get("/v1/paper/index-pools/catalog")
def list_index_pool_catalog(request: Request, limit: int = 50, offset: int = 0, requested_as_of: str | None = None) -> dict[str, object]:
    _required_agent_context(request)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.list_index_catalog(
        limit=limit, offset=offset, requested_as_of=requested_as_of))


@app.post("/v1/paper/index-pools", status_code=202)
def create_index_pool(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.create_index_pool(
        payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.get("/v1/paper/index-pools/reconcile")
def reconcile_index_pool_creation(request: Request, idempotency_key: str) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.reconcile_index_creation(
        idempotency_key, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.post("/v1/paper/dynamic-pools/preview")
def preview_dynamic_pool(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.preview_dynamic_pool(
        payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.post("/v1/paper/dynamic-pools", status_code=202)
def create_dynamic_pool(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.create_dynamic_pool(
        payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.post("/v1/paper/producer-imports", status_code=201)
def import_stock_pool_producer(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.import_inactive_definition(
        payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    ))


@app.get("/v1/paper/pools/reconcile")
def reconcile_pool_creation(request: Request, kind: str, idempotency_key: str):
    context = _required_agent_context(request, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.reconcile_creation(kind, idempotency_key,
        trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"]))


@app.get("/v1/paper/pools/{pool_id}/producer")
def get_stock_pool_producer(pool_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _stock_pool_producer_call(lambda: {"producer": stock_pool_producer_store.get_definition(
        pool_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.get("/v1/paper/pools/{pool_id}/materializations")
def list_stock_pool_materializations(
    pool_id: str, request: Request, limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _stock_pool_producer_call(lambda: stock_pool_producer_store.list_runs(
        pool_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
        limit=limit, offset=offset,
    ))


@app.put("/v1/paper/pools/{pool_id}/producer")
def update_stock_pool_producer(pool_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: {"producer": stock_pool_producer_store.update_dynamic_definition(
        pool_id, payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.post("/v1/paper/pools/{pool_id}/materializations", status_code=202)
def refresh_stock_pool_producer(pool_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    return _stock_pool_producer_call(lambda: {"run": stock_pool_producer_store.enqueue_pool_refresh(
        pool_id, payload, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.get("/v1/paper/pools/{pool_id}")
def get_stock_pool(pool_id: str, request: Request, include_members: bool = True) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"pool": paper_store.get_pool(
        pool_id,
        trusted_owner=context["owner_principal"],
        include_members=include_members,
    )})


@app.get("/v1/paper/pools/{pool_id}/members")
def list_stock_pool_members(
    pool_id: str, request: Request, query: str = "", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_pool_members(
        pool_id,
        trusted_owner=context["owner_principal"],
        query=query,
        limit=limit,
        offset=offset,
    ))


@app.get("/v1/paper/pools")
def list_stock_pools(request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    def catalog() -> dict[str, object]:
        result = paper_store.list_pools(trusted_owner=context["owner_principal"], limit=limit, offset=offset)
        for pool in result["pools"]:
            if pool.get("pool_type") == "custom":
                pool["readiness"] = {
                    "schema_version": "stock-pool-readiness.v1", "pool_id": pool["pool_id"],
                    "state": "current" if pool.get("current_snapshot_id") and pool.get("status") == "active" else "paused",
                    "current_snapshot_id": pool.get("current_snapshot_id"),
                }
            else:
                pool["readiness"] = stock_pool_producer_store.get_readiness(
                    pool["pool_id"], trusted_owner=context["owner_principal"],
                    trusted_workspace=context["workspace_id"],
                )
        return result
    return _paper_call(catalog)


@app.get("/v1/paper/pools/{pool_id}/readiness")
def get_stock_pool_readiness(pool_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    pool = paper_store.get_pool(pool_id, trusted_owner=context["owner_principal"])
    if pool["pool_type"] == "custom":
        return {"readiness": {
            "schema_version": "stock-pool-readiness.v1", "pool_id": pool_id,
            "state": "current" if pool.get("current_snapshot_id") and pool.get("status") == "active" else "paused",
            "current_snapshot_id": pool.get("current_snapshot_id"),
        }}
    return _stock_pool_producer_call(lambda: {"readiness": stock_pool_producer_store.get_readiness(
        pool_id, trusted_owner=context["owner_principal"], trusted_workspace=context["workspace_id"],
    )})


@app.patch("/v1/paper/pools/{pool_id}/metadata")
def update_stock_pool_metadata(pool_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"pool": paper_store.update_pool_metadata(
        pool_id, payload, trusted_owner=context["owner_principal"]
    )})


@app.put("/v1/paper/pools/{pool_id}/snapshot")
def replace_stock_pool_snapshot(pool_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"snapshot": paper_store.replace_pool_snapshot(
        pool_id, payload, trusted_owner=context["owner_principal"]
    )})


@app.get("/v1/paper/pools/{pool_id}/snapshots")
def list_stock_pool_snapshots(pool_id: str, request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_pool_snapshots(
        pool_id, trusted_owner=context["owner_principal"], limit=limit, offset=offset
    ))


@app.get("/v1/paper/pools/{pool_id}/snapshot-diff")
def diff_stock_pool_snapshots(
    pool_id: str, request: Request, from_snapshot_id: str, to_snapshot_id: str,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"diff": paper_store.diff_pool_snapshots(
        pool_id, from_snapshot_id, to_snapshot_id, trusted_owner=context["owner_principal"],
    )})


@app.get("/v1/paper/pools/{pool_id}/snapshots/{snapshot_id}")
def get_stock_pool_snapshot(pool_id: str, snapshot_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    def operation() -> dict[str, object]:
        snapshot = paper_store.get_pool_snapshot(snapshot_id, trusted_owner=context["owner_principal"])
        if snapshot["pool_id"] != pool_id:
            raise PaperTradingNotFound("stock pool snapshot not found")
        return {"snapshot": snapshot}
    return _paper_call(operation)


@app.get("/v1/paper/pools/{pool_id}/as-of/{trade_date}")
def get_stock_pool_as_of(pool_id: str, trade_date: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"snapshot": paper_store.get_pool_as_of(
        pool_id, trade_date, trusted_owner=context["owner_principal"]
    )})


@app.patch("/v1/paper/pools/{pool_id}/lifecycle")
def update_stock_pool_lifecycle(pool_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"pool": paper_store.set_pool_lifecycle(
        pool_id, payload, trusted_owner=context["owner_principal"], trusted_actor=context["actor_principal"]
    )})


@app.delete("/v1/paper/pools/{pool_id}")
def delete_stock_pool(pool_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    payload = {
        "status": "deleted",
        "reason": request.headers.get("x-byq-delete-reason") or "user requested deletion",
        "idempotency_key": request.headers.get("x-idempotency-key") or f"delete-{pool_id}",
    }
    return _paper_call(lambda: {"pool": paper_store.set_pool_lifecycle(
        pool_id, payload, trusted_owner=context["owner_principal"], trusted_actor=context["actor_principal"]
    )})


@app.get("/v1/paper/pools/{pool_id}/references")
def list_stock_pool_references(pool_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.pool_references(
        pool_id, trusted_owner=context["owner_principal"]
    ))


@app.post("/v1/paper/orders", status_code=201)
def submit_paper_order(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"order": paper_store.submit_order(
        {key: value for key, value in payload.items() if key not in {"owner_principal", "actor_principal", "trace_id", "session_id", "dsh_run_id"}},
        trusted_owner=context["owner_principal"],
    )})


@app.get("/v1/paper/accounts/{account_id}/orders")
def list_paper_orders(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_orders(
        account_id,
        trusted_owner=context["owner_principal"],
    ))


@app.get("/v1/paper/accounts/{account_id}/orders/{order_id}")
def get_paper_order(account_id: str, order_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"order": paper_store.get_order(
        account_id, order_id, trusted_owner=context["owner_principal"]
    )})


@app.get("/v1/paper/accounts/{account_id}/positions")
def list_paper_positions(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_positions(
        account_id,
        trusted_owner=context["owner_principal"],
    ))


@app.get("/v1/paper/accounts/{account_id}/fills")
def list_paper_fills(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_fills(
        account_id,
        trusted_owner=context["owner_principal"],
    ))


@app.get("/v1/paper/accounts/{account_id}/ledger")
def list_paper_ledger(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_ledger(
        account_id, trusted_owner=context["owner_principal"]
    ))


@app.get("/v1/paper/accounts/{account_id}/snapshots")
def list_paper_account_snapshots(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: paper_store.list_snapshots(
        account_id, trusted_owner=context["owner_principal"]
    ))


@app.post("/v1/paper/accounts/{account_id}/settlements", status_code=201)
def settle_paper_account(account_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"snapshot": paper_store.settle_account(
        account_id, payload, trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.get("/v1/paper/accounts/{account_id}/controls")
def get_paper_account_controls(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"controls": paper_store.get_controls(
        account_id, trusted_owner=context["owner_principal"]
    )})


@app.put("/v1/paper/accounts/{account_id}/controls")
def update_paper_account_controls(account_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"controls": paper_store.update_controls(
        account_id, payload, trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.put("/v1/paper/accounts/{account_id}/binding")
def rebind_paper_account(account_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload)
    return _paper_call(lambda: {"account": paper_store.rebind_account(
        account_id, payload, trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"],
    )})


@app.get("/v1/paper/accounts/{account_id}/export")
def export_paper_account(account_id: str, request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _paper_call(lambda: {"bundle": paper_store.export_bundle(
        account_id, trusted_owner=context["owner_principal"]
    )})


@app.post("/v1/paper/accounts/import", status_code=201)
def import_paper_account(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request, payload, include_workspace=True)
    bundle = payload.get("bundle", payload)
    return _paper_call(lambda: paper_store.import_bundle(
        bundle, trusted_owner=context["owner_principal"],
        trusted_actor=context["actor_principal"], trusted_workspace=context["workspace_id"],
        idempotency_key=payload.get("idempotency_key"),
    ))


@app.post("/v1/auth/login")
def login(payload: dict[str, Any]) -> dict[str, object]:
    return _user_call(lambda: _login_user(payload.get("username"), payload.get("password")))


@app.post("/v1/auth/logout")
def logout(payload: dict[str, Any]) -> dict[str, object]:
    def operation() -> dict[str, object]:
        user_store.logout(payload.get("session_id"))
        return {"status": "ok"}
    return _user_call(operation)


@app.post("/v1/auth/change-password")
def change_password(payload: dict[str, Any], request: Request) -> dict[str, object]:
    session_id = request.headers.get("x-byq-session-id")
    if not session_id:
        raise HTTPException(status_code=401, detail="session required")
    return _user_call(lambda: user_store.change_password(session_id, payload))


@app.get("/v1/auth/session")
def get_session(request: Request) -> dict[str, object]:
    session_id = request.headers.get("x-byq-session-id")
    if not session_id:
        raise HTTPException(status_code=401, detail="session required")
    return _user_call(lambda: _authenticated_user_payload(user_store.get_session_user(session_id)))


@app.post("/v1/users", status_code=201)
def create_user(payload: dict[str, Any], request: Request) -> dict[str, object]:
    actor_role = request.headers.get("x-byq-actor-role")
    return _user_call(lambda: {"user": user_store.create_user(payload, actor_role=actor_role)})


@app.get("/v1/users")
def list_users(request: Request) -> dict[str, object]:
    actor_role = request.headers.get("x-byq-actor-role")
    return _user_call(lambda: user_store.list_users(actor_role=actor_role))


@app.put("/v1/users/{user_id}/research-sync-groups")
def set_research_sync_user_groups(user_id: str, payload: dict[str, Any], request: Request):
    _require_gateway_service_bearer(request)
    actor_id = request.headers.get("x-byq-owner-user-id")
    if not actor_id:
        raise HTTPException(status_code=401, detail="authenticated administrator required")
    return _user_call(lambda: {"user": user_store.set_research_sync_groups(user_id, payload, actor_user_id=actor_id)})


@app.post("/v1/users/{user_id}/disable")
def disable_user(user_id: str, request: Request) -> dict[str, object]:
    actor_role = request.headers.get("x-byq-actor-role")
    return _user_call(lambda: {"user": user_store.disable_user(user_id, actor_role=actor_role)})


@app.put("/v1/users/{user_id}/profile")
def update_user_profile(user_id: str, payload: dict[str, Any], request: Request) -> dict[str, object]:
    owner_user_id = request.headers.get("x-byq-owner-user-id")
    if owner_user_id != user_id:
        raise HTTPException(status_code=403, detail="profile update is owner-scoped")
    return _user_call(lambda: {"user": user_store.update_profile(user_id, payload)})


@app.get("/v1/users/{user_id}/ui-preferences")
def get_user_ui_preferences(user_id: str, request: Request) -> dict[str, object]:
    owner_user_id = request.headers.get("x-byq-owner-user-id")
    if owner_user_id != user_id:
        raise HTTPException(status_code=403, detail="UI preferences read is owner-scoped")
    return _user_call(lambda: {"preferences": user_store.get_ui_preferences(user_id)})


def _agent_execution_options_user_id(request: Request) -> str:
    user_id = request.headers.get("x-byq-owner-user-id")
    if user_id:
        # Gateway resolves this id from the caller's durable session.
        _require_gateway_service_bearer(request)
        return user_id
    # Runtime supplies its existing trusted owner/Workspace pair. Verify that
    # binding before resolving the corresponding persistent user id.
    _require_runtime_authority_bearer(request)
    owner = request.headers.get("x-byq-owner-principal")
    workspace_id = request.headers.get("x-byq-workspace-id")
    if not owner or not workspace_id:
        raise HTTPException(status_code=401, detail="trusted user identity required")
    try:
        return workspace_tenancy_store.resolve_context(owner, workspace_id)["owner_user_id"]
    except ValueError as error:
        raise HTTPException(status_code=401, detail="trusted user identity required") from error


@app.get("/v1/users/agent-execution-options")
def get_user_agent_execution_options(request: Request) -> dict[str, object]:
    user_id = _agent_execution_options_user_id(request)
    return _user_call(lambda: user_store.get_agent_execution_options(user_id))


@app.put("/v1/users/agent-execution-options")
def put_user_agent_execution_options(
    payload: dict[str, Any], request: Request,
) -> dict[str, object]:
    _require_gateway_service_bearer(request)
    user_id = request.headers.get("x-byq-owner-user-id")
    if not user_id:
        raise HTTPException(status_code=401, detail="trusted user identity required")

    def update() -> dict[str, object]:
        user = user_store.get_user(user_id)
        if (request.headers.get("x-byq-product-human-actor") != "true"
                or request.headers.get("x-byq-actor-principal") != user["username"]):
            raise UserForbidden("agent execution options require the authenticated user")
        return user_store.update_agent_execution_options(user_id, payload)

    return _user_call(update)


@app.put("/v1/users/{user_id}/ui-preferences")
def update_user_ui_preferences(
    user_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    owner_user_id = request.headers.get("x-byq-owner-user-id")
    if owner_user_id != user_id:
        raise HTTPException(status_code=403, detail="UI preferences update is owner-scoped")
    return _user_call(lambda: {"preferences": user_store.update_ui_preferences(user_id, payload)})


def _policy_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except UserPolicyNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UserPolicyConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except UserPolicyPersistenceError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _credential_call(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except CredentialNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CredentialForbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except CredentialConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (CredentialUnavailable, CredentialPersistenceError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/v1/users/model-catalog")
def get_model_catalog(request: Request) -> dict[str, object]:
    _required_agent_context(request)
    return {"providers": [dict(item) for item in MODEL_PROVIDERS],
            "models": [
                {key: value for key, value in item.items() if key != "runtime_provider"}
                for item in MODEL_CATALOG
            ], "agents": [
        {"agent_id": "byq-product", "name": "小巴 Product Agent"},
    ]}


@app.get("/v1/users/model-credentials")
def list_model_credentials(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {
        "credentials": credential_store.list_credentials(context["owner_principal"]),
        "encryption": credential_store.encryption_status(),
    })


@app.get("/v1/users/model-credentials/{credential_id}/models")
def discover_model_credential_models(credential_id: str, request: Request) -> dict[str, object]:
    """Refresh the provider's live model list for one owner-active credential."""
    context = _required_agent_context(request)
    return _credential_call(lambda: credential_store.discover_models(
        credential_id, owner=context["owner_principal"]))


@app.get("/v1/users/model-credentials/receipts")
def reconcile_model_credential(
    request: Request,
    operation: str,
    request_id: str,
    credential_id: str | None = None,
    purpose: str = "model_api_key",
) -> dict[str, object]:
    context = _required_agent_context(request, include_workspace=True)
    return _credential_call(lambda: credential_store.reconcile_model_write(
        operation, request_id, owner=context["owner_principal"],
        credential_id=credential_id, purpose=purpose))


@app.post("/v1/users/model-credentials", status_code=201)
def create_model_credential(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    purpose = payload.get("purpose", "model_api_key")
    return _credential_call(lambda: {"credential": credential_store.create_credential(
        context["owner_principal"],
        {**payload, "purpose": purpose, "scope": "user"},
        actor=context["actor_principal"],
    )})


@app.put("/v1/users/model-credentials/{credential_id}")
def update_model_credential(
    credential_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"credential": credential_store.update_credential(
        credential_id,
        context["owner_principal"],
        payload,
        actor=context["actor_principal"],
    )})


@app.post("/v1/users/model-credentials/{credential_id}/revoke")
def revoke_model_credential(
    credential_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"credential": credential_store.revoke_credential(
        credential_id,
        context["owner_principal"],
        actor=context["actor_principal"],
        expected_version=payload.get("expected_version"),
        request_id=payload.get("request_id"),
    )})


@app.get("/v1/users/model-profiles")
def list_model_profiles(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"profiles": credential_store.list_profiles(
        context["owner_principal"],
    )})


@app.get("/v1/users/model-profiles/receipts")
def reconcile_model_profile(request: Request, key_name: str) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: credential_store.reconcile_profile_creation(context["owner_principal"], key_name))


@app.post("/v1/users/model-profiles", status_code=201)
def create_model_profile(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"profile": credential_store.create_profile(
        context["owner_principal"],
        payload,
    )})


@app.post("/v1/users/model-profiles/{profile_id}/delete")
def delete_model_profile(
    profile_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"profile": credential_store.delete_profile(
        profile_id,
        context["owner_principal"],
        expected_version=payload.get("expected_version"),
        actor=context["actor_principal"],
    )})


@app.post("/v1/users/model-profiles/{profile_id}/disable")
def disable_model_profile(
    profile_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"profile": credential_store.disable_profile(
        profile_id,
        context["owner_principal"],
        expected_version=payload.get("expected_version"),
        actor=context["actor_principal"],
    )})


@app.post("/v1/users/model-profiles/{profile_id}/enable")
def enable_model_profile(
    profile_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"profile": credential_store.enable_profile(
        profile_id,
        context["owner_principal"],
        expected_version=payload.get("expected_version"),
        actor=context["actor_principal"],
    )})


@app.get("/v1/users/model-commands/receipts")
def reconcile_model_command(request: Request, operation: str, resource_id: str, expected_version: int, profile_id: str | None = None) -> dict[str, object]:
    context=_required_agent_context(request)
    return _credential_call(lambda: credential_store.reconcile_model_command(context["owner_principal"],operation,resource_id,expected_version,profile_id))


@app.get("/v1/users/model-bindings")
def list_model_bindings(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"bindings": credential_store.list_bindings(
        context["owner_principal"],
    )})


@app.put("/v1/users/model-bindings/{agent_id}")
def put_model_binding(
    agent_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"binding": credential_store.bind(
        context["owner_principal"],
        agent_id,
        payload.get("profile_id"),
        expected_version=payload.get("expected_version"),
        actor=context["actor_principal"],
    )})


@app.get("/v1/users/model-credential-audit")
def list_model_credential_audit(request: Request, limit: int = 100) -> dict[str, object]:
    context = _required_agent_context(request)
    return _credential_call(lambda: {"events": credential_store.list_audit(
        context["owner_principal"],
        limit=limit,
    )})


@app.post("/internal/credentials/model-resolution")
def resolve_model_credential(payload: dict[str, Any], request: Request) -> dict[str, object]:
    try:
        authorize_resolver(
            request.headers.get("x-byq-credential-resolver-token"),
            CREDENTIAL_RESOLVER_TOKEN,
        )
        owner = payload.get("owner_principal")
        agent_id = payload.get("agent_id")
        # Validate correlation fields even though they are never persisted.
        _required = {
            "session_id": payload.get("session_id"),
            "trace_id": payload.get("trace_id"),
        }
        for field, value in _required.items():
            if not isinstance(value, str) or not value or len(value) > 128:
                raise ValueError(f"{field} is not valid")
        resolution = credential_store.resolve_model(owner, agent_id)
        if resolution is None:
            raise CredentialNotFound("personal model binding not found")
        return {"resolution": resolution}
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except CredentialNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except CredentialForbidden as error:
        raise HTTPException(status_code=403, detail="credential resolver denied") from error
    except CredentialUnavailable as error:
        raise HTTPException(status_code=409, detail="selected model binding is unavailable") from error
    except CredentialPersistenceError as error:
        raise HTTPException(status_code=503, detail="credential storage is unavailable") from error


@app.post("/internal/credentials/search-resolution")
def resolve_search_credential(payload: dict[str, Any], request: Request) -> dict[str, object]:
    try:
        authorize_resolver(
            request.headers.get("x-byq-credential-resolver-token"),
            CREDENTIAL_RESOLVER_TOKEN,
        )
        if set(payload) != {"owner_principal", "session_id", "trace_id"}:
            raise ValueError("search credential resolver request fields are invalid")
        owner = payload.get("owner_principal")
        session_id = payload.get("session_id")
        trace_id = payload.get("trace_id")
        for field, value in (("session_id", session_id), ("trace_id", trace_id)):
            if not isinstance(value, str) or not value or len(value) > 128:
                raise ValueError(f"{field} is not valid")
        resolution = credential_store.resolve_search(owner)
        if resolution is None:
            raise CredentialNotFound("search credential not found")
        # Echo validated runtime identity so the Adapter can reject a stale or
        # misrouted private resolution before placing its key in a child env.
        resolution["session_id"] = session_id
        resolution["trace_id"] = trace_id
        return {"resolution": resolution}
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except CredentialNotFound as error:
        raise HTTPException(
            status_code=404,
            detail={"code": "search_credential_not_configured"},
        ) from error
    except CredentialForbidden as error:
        raise HTTPException(status_code=403, detail="credential resolver denied") from error
    except CredentialUnavailable as error:
        raise HTTPException(status_code=409, detail="search credential is unavailable") from error
    except CredentialPersistenceError as error:
        raise HTTPException(status_code=503, detail="credential storage is unavailable") from error


def _policy_request(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    key=payload.get("request_id")
    if not isinstance(key,str) or not key.strip() or len(key)>128:
        raise HTTPException(status_code=422,detail="policy request_id is required")
    return {field:value for field,value in payload.items() if field!="request_id"},key.strip()


@app.get("/v1/users/agent-policy/receipts")
def reconcile_user_agent_policy(request: Request, operation: str, request_id: str, resource_id: str | None = None) -> dict[str, object]:
    context=_required_agent_context(request)
    return _policy_call(lambda:user_policy_store.reconcile_command(context["owner_principal"],operation,request_id,resource_id))


@app.get("/v1/users/agent-policy")
def get_user_agent_policy(request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    return _policy_call(lambda: {
        "policy": public_policy(user_policy_store.get(context["owner_principal"])),
        "rules": user_policy_store.list_rules(context["owner_principal"]),
        "presets": user_policy_store.list_presets(),
        "audit": user_policy_store.list_audit(context["owner_principal"]),
    })


@app.put("/v1/users/agent-policy")
def update_user_agent_policy(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    payload,key=_policy_request(payload)
    return _policy_call(lambda: {"policy": public_policy(user_policy_store.update(context["owner_principal"], payload,request_id=key,actor=context["actor_principal"]))})


@app.post("/v1/users/agent-policy/rules", status_code=201)
def create_user_agent_policy_rule(payload: dict[str, Any], request: Request) -> dict[str, object]:
    context = _required_agent_context(request)
    payload,key=_policy_request(payload)
    return _policy_call(lambda: {"rule": user_policy_store.create_rule(
        context["owner_principal"],
        payload,
        actor=context["actor_principal"],
        request_id=key,
    )})


@app.put("/v1/users/agent-policy/rules/{rule_id}")
def update_user_agent_policy_rule(
    rule_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    payload,key=_policy_request(payload)
    return _policy_call(lambda: {"rule": user_policy_store.update_rule(
        rule_id,
        context["owner_principal"],
        payload,
        actor=context["actor_principal"],
        request_id=key,
    )})


@app.post("/v1/users/agent-policy/rules/{rule_id}/delete")
def delete_user_agent_policy_rule(
    rule_id: str,
    payload: dict[str, Any],
    request: Request,
) -> dict[str, object]:
    context = _required_agent_context(request)
    payload,key=_policy_request(payload)
    return _policy_call(lambda: user_policy_store.delete_rule(
        rule_id,
        context["owner_principal"],
        actor=context["actor_principal"],
        request_id=key,
        expected_version=payload.get("expected_version"),
    ))


@app.post("/v1/users/agent-policy/presets/{preset_id}/apply")
def apply_user_agent_policy_preset(preset_id: str, request: Request, payload: dict[str, Any]) -> dict[str, object]:
    context = _required_agent_context(request)
    _,key=_policy_request(payload)
    return _policy_call(lambda: user_policy_store.apply_preset(
        context["owner_principal"],
        preset_id,
        actor=context["actor_principal"],
        request_id=key,
    ))


@app.post("/internal/acp/task-assignments/{run_id}")
def change_acp_assignment(run_id: str, payload: dict, request: Request):
    from .acp_task_access import change_assignment

    _require_gateway_service_bearer(request)
    return _agent_call(lambda: change_assignment(agent_store, run_id, payload, request.headers))


def _assigned_call(request, tool, arguments, operation):
    """Verify a pending signed request and serialize dispatch with withdrawal."""
    from .acp_task_access import require_task
    from .agent_research import AgentUnauthorized, AgentConflict
    from .domain_call_admission import _canonical_acp_arguments
    from .db import fetch_one

    scope = _acp_private_scope(request)
    creation = tool == "byq_research_task_create"
    if (any(name not in request.headers for name in _ACP_RUN_HEADERS)
            or request.headers.get("x-byq-acp-origin") != ("root" if creation else "subagent")
            or request.headers.get("x-byq-acp-depth") != ("0" if creation else "1")):
        raise HTTPException(401, detail="exact ACP native lineage required")
    expected = {"root_run_id": scope["root"], "runtime_boot_id": scope["boot_id"],
                "actor_principal": scope["actor"], "owner_principal": scope["owner"],
                "workspace_id": scope["workspace"], "trace_id": scope["trace"],
                "session_id": scope["session"], "dsh_run_id": scope["generation"],
                "native_agent_session_id": request.headers.get("x-byq-acp-native-agent-session-id"),
                "native_root_session_id": request.headers.get("x-byq-acp-native-root-session-id"),
                "native_parent_session_id": request.headers.get("x-byq-acp-native-parent-session-id") or None,
                "origin": "root" if creation else "subagent", "depth": 0 if creation else 1, "tool_name": tool,
                "status": "pending", "arguments_sha256": _canonical_acp_arguments(arguments)[0]}
    with agent_store._transaction() as conn:
        agent_store._lifecycle_lock(conn, "runtime-authority:current")
        row = fetch_one(conn, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id FOR SHARE""",
            {"id": request.headers.get("x-byq-acp-observation-id")})
        if not row or row["settlement_json"] is not None or any(row[k] != v for k, v in expected.items()):
            raise HTTPException(403)
        try:
            agent_store._require_current_acp_boot(conn, scope["boot_id"])
            run = agent_store._acp_tool_ingress_agent_run(conn, row, scope, row["tool_name"], bootstrap=False)
            if run != row["agent_run_id"]:
                raise HTTPException(403)
            if creation:
                return operation(conn, row["mcp_request_id"])
            require_task(conn, run, scope["boot_id"], row["tool_name"], arguments)
        except (AgentUnauthorized, AgentConflict):
            raise HTTPException(403) from None
        return operation()


ASSIGNED_PREFIX = "/internal/acp/assigned/v1"


@app.post(ASSIGNED_PREFIX + "/research/tasks", status_code=201)
def create_acp_task(payload: dict, request: Request):
    def create(connection, observation):
        context = _required_agent_context(request, include_workspace=True)
        data = {**payload, "owner_principal": context["owner_principal"], "trace_id": context["trace_id"]}
        return research_store.create_task(data, trusted_context=context,
                                          _acp_creation=(connection, observation))

    return _research_call(lambda: _assigned_call(request, "byq_research_task_create", payload, create))


@app.get(ASSIGNED_PREFIX + "/research/tasks/{task_id}")
def assigned_task(task_id: str, request: Request):
    return _assigned_call(request, "byq_research_get", {"entity_type": "research_task", "entity_id": task_id},
                           lambda: get_research_task(task_id, request))


@app.get(ASSIGNED_PREFIX + "/research/factor-jobs/{job_id}")
def assigned_factor(job_id: str, request: Request):
    return _assigned_call(request, "byq_factor_job_get", {"job_id": job_id},
                           lambda: get_research_factor_job(job_id, request))


@app.get(ASSIGNED_PREFIX + "/research/optimization-jobs/{job_id}")
def assigned_optimization(job_id: str, request: Request):
    return _assigned_call(request, "byq_optimization_get", {"job_id": job_id},
                           lambda: get_research_optimization_job(job_id, request))


@app.get(ASSIGNED_PREFIX + "/research/ml/training-runs/{training_run_id}")
def assigned_training(training_run_id: str, request: Request):
    return _assigned_call(request, "byq_ml_training_get", {"training_run_id": training_run_id},
                           lambda: get_ml_training_run(training_run_id, request))


@app.post(ASSIGNED_PREFIX + "/data/research/daily")
def assigned_daily(payload: dict, request: Request):
    return _assigned_call(request, "byq_market_daily", payload, lambda: research_daily(payload))
