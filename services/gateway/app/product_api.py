"""Phase 16 browser Product API/BFF.

This router is the only browser-facing product boundary. It never forwards
MCP tokens, provider credentials, DSH events, or raw Backend storage details.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from .auth import AuthenticationUnavailable, Principal, authenticate_bearer
from .pooled_http import pooled_http as httpx
from .user_session import SESSION_COOKIE, ProductAuthError, login as login_user, logout as logout_user, resolve_principal, resolve_user
from packages.contracts.agent_execution_options import validate_agent_execution_options
from packages.contracts.product_turn_request import PRODUCT_TURN_MODEL, PRODUCT_TURN_PROVIDER


SERVICE = "byq-gateway"
PRODUCT_TOKEN = os.environ.get("BYQ_PRODUCT_TOKEN")
PRODUCT_PRINCIPAL = os.environ.get("BYQ_PRODUCT_PRINCIPAL", "product-user")
BACKEND_URL = os.environ.get("BYQ_BACKEND_URL", "http://backend:8000")
RUNTIME_ADAPTER_URL = os.environ.get("BYQ_RUNTIME_ADAPTER_URL", "http://runtime-adapter:8400")
GATEWAY_SERVICE_TOKEN = os.environ.get("BYQ_GATEWAY_SERVICE_TOKEN")
_SECRET_KEY_FRAGMENTS = (
    "token",
    "password",
    "secret",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
    "authorization",
)
router = APIRouter(prefix="/api/product")
logger = logging.getLogger(__name__)


class ProductError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = uuid.uuid4().hex


def _authenticate(authorization: str | None) -> Principal:
    try:
        return authenticate_bearer(
            authorization,
            configured_token=PRODUCT_TOKEN,
            subject=PRODUCT_PRINCIPAL,
        )
    except AuthenticationUnavailable as exc:
        raise ProductError(503, "product_authentication_unavailable", "product authentication is unavailable") from exc
    except PermissionError as exc:
        raise ProductError(401, "product_authentication_required", "product authentication required") from exc


def _product_principal(request: Request) -> Principal:
    if SESSION_COOKIE in request.cookies:
        try:
            return resolve_principal(request)
        except ProductAuthError as exc:
            raise ProductError(exc.status_code, exc.code, exc.message) from exc
    return _authenticate(request.headers.get("authorization"))


def _trusted_agent_headers(request: Request) -> dict[str, str]:
    """Build backend-owned agent context headers for browser Product API calls."""
    if SESSION_COOKIE in request.cookies:
        user = resolve_user(request)
        principal = Principal(subject=str(user.get("username") or user.get("user_id")))
        workspace = user.get("_workspace")
        if not isinstance(workspace, dict) or not isinstance(workspace.get("workspace_id"), str):
            raise ProductError(401, "workspace_context_required", "personal workspace context required")
        workspace_id = workspace["workspace_id"]
    else:
        principal = _product_principal(request)
        # Product Token is bootstrap/internal compatibility only. Backend still
        # validates this deployment-provided value and fails closed.
        workspace_id = os.environ.get("BYQ_PRODUCT_WORKSPACE_ID", "workspace_bootstrap_unresolved")
    session_id = request.cookies.get(SESSION_COOKIE, "browser")
    return {
        "x-byq-workspace-id": workspace_id,
        "x-byq-owner-principal": principal.subject,
        "x-byq-actor-principal": principal.subject,
        "x-byq-trace-id": f"product-{uuid.uuid4().hex}",
        "x-byq-session-id": session_id,
        "x-byq-dsh-run-id": "browser",
    }


def _data_actor_headers(request: Request, *, require_admin: bool = False) -> dict[str, str]:
    if SESSION_COOKIE in request.cookies:
        user = resolve_user(request)
        actor = str(user.get("username") or user.get("user_id") or "")
        role = str(user.get("role") or "user")
    else:
        principal = _product_principal(request)
        actor = principal.subject
        role = "user"
    if require_admin and role != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    headers = {"x-byq-actor-principal": actor, "x-byq-actor-role": role}
    if SESSION_COOKIE in request.cookies:
        headers.update(_trusted_agent_headers(request))
        headers["x-byq-actor-role"] = role
    return headers


def _feedback_headers(request: Request) -> dict[str, str]:
    """Normalize coarse, non-identifying client context; never forward User-Agent."""
    headers = _trusted_agent_headers(request)
    user_agent = request.headers.get("user-agent", "").lower()
    if "edg/" in user_agent:
        browser = "edge"
    elif "chrome/" in user_agent or "crios/" in user_agent:
        browser = "chrome"
    elif "firefox/" in user_agent or "fxios/" in user_agent:
        browser = "firefox"
    elif "safari/" in user_agent:
        browser = "safari"
    else:
        browser = "other" if user_agent else "unavailable"
    if "android" in user_agent:
        operating_system = "android"
    elif "iphone" in user_agent or "ipad" in user_agent:
        operating_system = "ios"
    elif "windows" in user_agent:
        operating_system = "windows"
    elif "mac os" in user_agent or "macintosh" in user_agent:
        operating_system = "macos"
    elif "linux" in user_agent:
        operating_system = "linux"
    else:
        operating_system = "other" if user_agent else "unavailable"
    headers["x-byq-feedback-browser-family"] = browser
    headers["x-byq-feedback-os-family"] = operating_system
    return headers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _public_profile(user: dict[str, object]) -> dict[str, object]:
    return {
        "subject": str(user.get("username") or user.get("user_id")),
        "display_name": str(user.get("display_name") or ""),
        "preferences": user.get("preferences") or "",
        "default_prompt": user.get("default_prompt") or "",
        "role": str(user.get("role", "user")),
        "status": str(user.get("status", "active")),
    }


def _public_workspace(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid workspace")
    required = ("contract", "workspace_id", "kind", "display_name", "role")
    if any(not isinstance(value.get(field), str) for field in required):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid workspace")
    return {field: str(value[field]) for field in required}


def _session_workspace(request: Request) -> dict[str, str] | None:
    if SESSION_COOKIE not in request.cookies:
        return None
    return _public_workspace(resolve_user(request).get("_workspace"))


def _reject_secret_fields(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = "".join(character for character in str(key).lower() if character.isalnum())
            if any(fragment in normalized for fragment in _SECRET_KEY_FRAGMENTS):
                raise ProductError(422, "product_asset_bundle_invalid", "asset bundle must not contain credential fields")
            _reject_secret_fields(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secret_fields(nested)


def _owner_scoped_list(path: str, key: str, headers: dict[str, str]) -> list[object]:
    try:
        body = _backend_request("GET", path, headers=headers)
    except ProductError:
        return []
    items = body.get(key, [])
    return items if isinstance(items, list) else []


def _asset_lists(request: Request) -> tuple[list[object], list[object], list[object], list[object]]:
    headers = _trusted_agent_headers(request)
    artifacts = _owner_scoped_list("/v1/research/artifacts", "artifacts", headers)
    strategies = [
        artifact
        for artifact in artifacts
        if isinstance(artifact, dict) and artifact.get("kind") in {"strategy_version", "strategy_draft"}
    ]
    backtests = _owner_scoped_list("/v1/research/backtests", "backtests", headers)
    backtests.extend(
        artifact
        for artifact in artifacts
        if isinstance(artifact, dict) and artifact.get("kind") == "backtest_archive"
    )
    pool_summaries = _owner_scoped_list("/v1/paper/pools", "pools", headers)
    pools: list[object] = []
    for summary in pool_summaries:
        pool_id = summary.get("pool_id") if isinstance(summary, dict) else None
        if not isinstance(pool_id, str):
            pools.append(summary)
            continue
        try:
            body = _backend_request("GET", f"/v1/paper/pools/{pool_id}", headers=headers)
            detail = body.get("pool") if isinstance(body.get("pool"), dict) else summary
            if isinstance(detail, dict) and detail.get("pool_type") in {"index", "dynamic"}:
                producer_body = _backend_request("GET", f"/v1/paper/pools/{pool_id}/producer", headers=headers)
                producer = producer_body.get("producer")
                if isinstance(producer, dict):
                    detail = {**detail, "portable_producer": {
                        "producer_kind": producer.get("producer_kind"),
                        "definition": producer.get("definition"),
                    }}
            pools.append(detail)
        except ProductError:
            pools.append(summary)
    accounts = _owner_scoped_list("/v1/paper/accounts", "accounts", headers)
    return strategies, backtests, pools, accounts


def _clean_pool(pool: object) -> dict[str, object]:
    if not isinstance(pool, dict):
        raise ValueError("pool asset must be an object")
    result: dict[str, object] = {}
    for key in ("name", "pool_type", "description", "symbols", "weights", "provenance", "portable_producer"):
        if key in pool:
            result[key] = pool[key]
    return result


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _semantic_json_digest(value: object) -> str:
    """Hash JSON semantics without depending on a browser's number spelling.

    JSON.parse/stringify legitimately changes ``10.0`` to ``10``. Asset bundles
    cross that boundary, so their manifest must not depend on Python's lexical
    representation of an otherwise equal JSON number.
    """

    def project(item: object) -> object:
        if item is None:
            return ["null"]
        if isinstance(item, bool):
            return ["boolean", item]
        if isinstance(item, int):
            return ["number", str(item)]
        if isinstance(item, float):
            decimal = Decimal(str(item))
            if not decimal.is_finite():
                raise ValueError("asset bundle contains a non-finite number")
            normalized = decimal.normalize()
            rendered = "0" if normalized.is_zero() else format(normalized, "f")
            return ["number", rendered]
        if isinstance(item, str):
            return ["string", item]
        if isinstance(item, list):
            return ["array", [project(nested) for nested in item]]
        if isinstance(item, dict):
            return ["object", [
                [str(key), project(item[key])] for key in sorted(item, key=lambda key: str(key))
            ]]
        raise ValueError("asset bundle contains a non-JSON value")

    return _canonical_digest(project(value))


def _portable_strategy(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or value.get("kind") != "strategy_version":
        return None
    content = value.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("export"), dict):
        return None
    portable = {
        "kind": "strategy_version",
        "export": content["export"],
        "source_content_sha256": value.get("content_sha256"),
    }
    return {**portable, "digest_sha256": _canonical_digest(portable)}


def _portable_backtest(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "backtest_archive":
        content = value.get("content")
        if isinstance(content, dict):
            archive = content.get("archive")
            if isinstance(archive, dict):
                return archive
        return None
    portable = {
        "kind": "backtest_archive",
        "status": value.get("status"),
        "input_manifest": value.get("input_manifest"),
        "summary": value.get("summary"),
        "source": {
            "job_id": value.get("job_id"),
            "strategy_version_artifact_id": value.get("strategy_version_artifact_id"),
            "created_at": value.get("created_at"),
            "finished_at": value.get("finished_at"),
        },
    }
    return {**portable, "digest_sha256": _canonical_digest(portable)}


def _validated_portable(value: object, kind: str) -> dict[str, object]:
    if not isinstance(value, dict) or value.get("kind") != kind:
        raise ValueError(f"{kind} asset is invalid")
    digest = value.get("digest_sha256")
    unsigned = {key: nested for key, nested in value.items() if key != "digest_sha256"}
    if not isinstance(digest, str) or digest != _canonical_digest(unsigned):
        raise ValueError(f"{kind} asset digest does not match")
    return value


def _backend_get(path: str) -> dict[str, object]:
    try:
        response = httpx.get(f"{BACKEND_URL}{path}", timeout=3.0)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        try:
            error_body = exc.response.json()
        except ValueError:
            error_body = {}
        detail = error_body.get("detail") if isinstance(error_body, dict) else None
        message = detail if isinstance(detail, str) else "backend rejected the request"
        if status not in {400, 401, 403, 404, 409, 422, 429}:
            logger.warning(
                "backend request rejected method=%s path=%s status=%s",
                "GET", path, status,
            )
            raise ProductError(503, "backend_unavailable", "backend is unavailable") from exc
        raise ProductError(status, "product_domain_rejected", message) from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "backend request failed method=%s path=%s error_type=%s",
            "GET", path, type(exc).__name__,
        )
        raise ProductError(503, "backend_unavailable", "backend is unavailable") from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid response") from exc
    if not isinstance(body, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid response")
    return body


def _backend_request(
    method: str,
    path: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, object]:
    mutating = method.upper() not in {"GET", "HEAD", "OPTIONS"}
    def unknown() -> ProductError:
        return ProductError(503, "operation_outcome_unknown",
                            "操作结果尚未确认，请核对原任务；不要重新创建任务。")
    try:
        response = httpx.request(
            method,
            f"{BACKEND_URL}{path}",
            json=payload,
            headers=headers,
            params=params,
            timeout=8.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        try:
            error_body = exc.response.json()
        except ValueError:
            error_body = {}
        detail = error_body.get("detail") if isinstance(error_body, dict) else None
        message = detail if isinstance(detail, str) else "backend rejected the request"
        if status not in {400, 401, 403, 404, 409, 422, 429}:
            logger.warning(
                "backend request rejected method=%s path=%s status=%s",
                method, path, status,
            )
            if mutating:
                raise unknown() from exc
            raise ProductError(503, "backend_unavailable", "backend is unavailable") from exc
        raise ProductError(status, "product_domain_rejected", message) from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "backend request failed method=%s path=%s error_type=%s",
            method, path, type(exc).__name__,
        )
        if mutating:
            raise unknown() from exc
        raise ProductError(503, "backend_unavailable", "backend is unavailable") from exc
    try:
        body = response.json()
    except ValueError as exc:
        if mutating:
            raise unknown() from exc
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid response") from exc
    if not isinstance(body, dict):
        if mutating:
            raise unknown()
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid response")
    return body


def _runtime_operations() -> dict[str, object]:
    try:
        response = httpx.get(f"{RUNTIME_ADAPTER_URL}/internal/runtime/operations", timeout=3.0)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        return {
            "schema_version": "runtime-operations.v1",
            "runtime": {"status": "unavailable"},
            "sessions": {"active": 0, "active_prompts": 0, "status_counts": {}},
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "model_calls": 0,
                "total_tokens": 0,
                "scope": "adapter_process_lifetime",
                "source": "unavailable",
            },
            "raw_dsh_events": False,
        }
    if not isinstance(body, dict):
        raise ProductError(502, "runtime_invalid_response", "runtime adapter returned an invalid response")
    return body


@router.get("/health")
def product_health(request: Request) -> dict[str, object]:
    _product_principal(request)
    return {"status": "ok", "service": SERVICE}


@router.post("/auth/login")
def product_login(request: Request, payload: dict[str, object]) -> dict[str, object]:
    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        raise ProductError(422, "product_request_invalid", "username and password are required")
    try:
        result = login_user(username, password)
    except ProductAuthError as exc:
        raise ProductError(exc.status_code, exc.code, exc.message) from exc
    response = JSONResponse(content={
        "user": result.get("user", {}),
        "workspace": _public_workspace(result.get("workspace")),
    })
    session_id = result.get("session_id")
    if isinstance(session_id, str):
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            httponly=True,
            samesite="lax",
            path="/",
        )
    return response


@router.post("/auth/logout")
def product_logout(request: Request) -> dict[str, object]:
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        try:
            logout_user(session_id)
        except ProductAuthError as exc:
            return JSONResponse(status_code=exc.status_code,
                content={"error": {"code": exc.code, "message": exc.message}})
    response = JSONResponse(content={"status": "ok"})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/auth/me")
def product_me(request: Request) -> dict[str, object]:
    user = resolve_user(request)
    return {
        "subject": str(user.get("username") or user.get("user_id")),
        "display_name": str(user.get("display_name") or ""),
        "role": str(user.get("role") or "user"),
        **({"research_sync_groups": user["research_sync_groups"]}
           if isinstance(user.get("research_sync_groups"), list) else {}),
        "workspace": _public_workspace(user.get("_workspace")),
    }


@router.get("/dashboard")
def product_dashboard(request: Request) -> dict[str, object]:
    _product_principal(request)
    backend = _backend_get("/readyz")
    headers = _trusted_agent_headers(request)
    counts: dict[str, object] = {}
    for path, key in (
        ("/v1/research/tasks", "tasks"),
        ("/v1/research/experiments", "experiments"),
        ("/v1/research/artifacts", "artifacts"),
        ("/v1/research/backtests", "backtests"),
    ):
        try:
            body = _backend_request("GET", path, headers=headers)
            counts[key] = len(body.get(key, body.get("artifacts", [])))
        except ProductError:
            counts[key] = "unavailable"
    return {
        "status": "ok",
        "resources": {
            "backend": str(backend.get("status", "unknown")),
            "data": "not_loaded",
            "migration": "not_started",
            "counts": counts,
        },
    }


@router.get("/data/status")
def product_data_status(request: Request) -> dict[str, object]:
    _product_principal(request)
    backend = _backend_get("/readyz")
    return {
        "status": "ok",
        "provider": "tushare",
        "migration": "not_started",
        "backend": str(backend.get("status", "unknown")),
    }


@router.get("/research/approval-requests/{request_id}")
def product_approval_request_get(request_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/product/research/approval-requests/{quote(request_id, safe='')}",
                            headers=_trusted_agent_headers(request))


@router.get("/research/{entity_type}/{entity_id}")
def product_research_entity(entity_type: str, entity_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    if entity_type not in {"tasks", "experiments", "artifacts"}:
        raise ProductError(404, "product_entity_not_found", "research entity type is not supported")
    return _backend_request(
        "GET",
        f"/v1/research/{entity_type}/{entity_id}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/research/artifacts/{artifact_id}/reference")
def product_artifact_reference(artifact_id: str, request: Request) -> dict[str, object]:
    """Fetch the bounded Artifact identity through the Product API boundary."""
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/artifacts/{quote(artifact_id, safe='')}/reference",
        headers=_trusted_agent_headers(request),
    )


@router.get("/research/artifacts")
def product_artifacts(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", "/v1/research/artifacts", headers=_trusted_agent_headers(request))


@router.get("/research/tasks/{task_id}/handoff")
def product_research_handoff(task_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/research/tasks/{task_id}/handoff",
                            headers=_trusted_agent_headers(request))


@router.get("/research/tasks/{task_id}/execution-plan")
def product_research_execution_plan(task_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/research/tasks/{quote(task_id, safe='')}/execution-plan",
                            headers=_trusted_agent_headers(request))


@router.post("/research/tasks/{task_id}/execution-plan", status_code=201)
async def product_create_research_execution_plan(task_id: str, request: Request) -> dict[str, object]:
    # ADR-0108 foreground Product research-plan creation. Owner and workspace are
    # derived from the durable user identity (`_trusted_agent_headers`), never the
    # browser body; the body is only the closed create request (idempotency key +
    # explicit domain references). No new MCP write tool, no generalized task
    # system. A background continuation grant cannot authorize this.
    _product_principal(request)
    payload = await request.json()
    return _backend_request("POST", f"/v1/research/tasks/{quote(task_id, safe='')}/execution-plan",
                            payload=payload, headers=_trusted_agent_headers(request))


@router.get("/research/tasks")
def product_research_tasks(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", "/v1/research/tasks", headers=_trusted_agent_headers(request))


@router.get('/research/submission-watches')
def product_research_submission_watches(conversation_id: str, request: Request):
    user = resolve_user(request)
    headers = _trusted_agent_headers(request)
    headers['x-byq-actor-principal'] = str(user.get('username') or user.get('user_id'))
    return _backend_request('GET', f"/v1/product/research/submission-watches/{quote(conversation_id,safe='')}", headers=headers)


def _agent_execution_options_user_headers(
    request: Request, *, write: bool = False, required_sync_group: str | None = None,
) -> tuple[dict[str, str], str]:
    if SESSION_COOKIE not in request.cookies:
        raise ProductError(401, "product_human_identity_required", "durable user login required")
    if write and request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        raise ProductError(403, "product_cross_site_write_rejected", "cross-site configuration writes are rejected")
    try:
        user = resolve_user(request)
    except ProductAuthError as exc:
        raise ProductError(exc.status_code, exc.code, exc.message) from exc
    if required_sync_group:
        groups = user.get("research_sync_groups")
        if groups is None:
            groups = ["research", "operations"] if user.get("role") == "admin" else ["research"]
        if not isinstance(groups, list) or required_sync_group not in groups:
            raise ProductError(403, "product_forbidden", "research sync group required")
    user_id = user.get("user_id")
    owner_principal = user.get("username")
    if not isinstance(user_id, str) or not isinstance(owner_principal, str):
        raise ProductError(502, "backend_invalid_response", "authenticated user identity is invalid")
    if (not GATEWAY_SERVICE_TOKEN or len(GATEWAY_SERVICE_TOKEN.encode("utf-8")) < 32
            or GATEWAY_SERVICE_TOKEN in {PRODUCT_TOKEN, os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")}):
        raise ProductError(503, "product_service_unavailable", "Agent settings service is unavailable")
    headers = {
        "authorization": f"Bearer {GATEWAY_SERVICE_TOKEN}",
        "x-byq-owner-user-id": user_id,
    }
    if write:
        headers.update({
            "x-byq-actor-principal": owner_principal,
            "x-byq-product-human-actor": "true",
        })
    return headers, owner_principal


def _validate_user_agent_execution_options(
    body: object, *, owner_principal: str,
) -> dict[str, object]:
    fields = {"schema_version", "scope", "owner_principal", "revision", "options", "updated_at"}
    if (not isinstance(body, dict) or set(body) != fields
            or body.get("schema_version") != "agent-execution-options.v1"
            or body.get("scope") != "user"
            or body.get("owner_principal") != owner_principal
            or type(body.get("revision")) is not int or body["revision"] < 0
            or (body.get("updated_at") is not None and not isinstance(body.get("updated_at"), str))):
        raise ProductError(502, "backend_invalid_response", "Backend returned invalid user Agent settings")
    try:
        options = validate_agent_execution_options(body.get("options"))
    except (TypeError, ValueError) as exc:
        raise ProductError(502, "backend_invalid_response", "Backend returned invalid user Agent options") from exc
    if options != body["options"]:
        raise ProductError(502, "backend_invalid_response", "Backend returned noncanonical user Agent options")
    return body


@router.get("/settings/agent-execution-options")
def product_agent_execution_options(request: Request) -> dict[str, object]:
    headers, owner_principal = _agent_execution_options_user_headers(request)
    body = _backend_request("GET", "/v1/users/agent-execution-options", headers=headers)
    return _validate_user_agent_execution_options(body, owner_principal=owner_principal)


@router.put("/settings/agent-execution-options")
def update_product_agent_execution_options(
    request: Request, payload: dict,
) -> dict[str, object]:
    headers, owner_principal = _agent_execution_options_user_headers(request, write=True)
    body = _backend_request("PUT", "/v1/users/agent-execution-options",
                            payload=payload, headers=headers)
    return _validate_user_agent_execution_options(body, owner_principal=owner_principal)


def _continuation_permission_headers(request: Request) -> dict[str, str]:
    # A deployment token or model-provided owner is never human consent.
    if SESSION_COOKIE not in request.cookies:
        raise ProductError(401, "product_authentication_required", "请先登录个人账号。")
    if request.method != "GET" and request.headers.get("x-byq-continuation-confirmation") != "v1":
        raise ProductError(403, "product_confirmation_required", "请明确确认任务续接许可操作。")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise ProductError(403, "product_forbidden", "不允许跨站许可操作。")
    return _trusted_agent_headers(request)


def _product_approval_request_headers(request: Request) -> dict[str, str]:
    if SESSION_COOKIE not in request.cookies:
        raise ProductError(401, "product_authentication_required", "请先登录个人账号。")
    if request.headers.get("x-byq-product-approval-confirmation") != "v1":
        raise ProductError(403, "product_confirmation_required", "请明确确认审批申请或决定。")
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        raise ProductError(403, "product_forbidden", "不允许跨站审批操作。")
    return _trusted_agent_headers(request)


@router.post("/research/approval-requests", status_code=201)
def product_approval_request_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    headers = _product_approval_request_headers(request)
    return _backend_request("POST", "/v1/product/research/approval-requests", payload, headers=headers)


@router.get("/research/approval-requests")
def product_approval_request_list(request: Request, status: str = "pending", limit: int = 50,
                                  offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    if status not in {"pending", "unresolved", "approved", "rejected", "all"}:
        raise ProductError(422, "product_request_invalid", "审批记录筛选条件无效。")
    if not 1 <= limit <= 100 or offset < 0:
        raise ProductError(422, "product_request_invalid", "审批记录分页参数无效。")
    return _backend_request("GET", "/v1/product/research/approval-requests",
        headers=_trusted_agent_headers(request), params={"status": status, "limit": str(limit), "offset": str(offset)})


@router.get("/research/approval-requests/by-key/{request_key}")
def product_approval_request_by_key(request_key: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/product/research/approval-requests/by-key/{quote(request_key, safe='')}",
                            headers=_trusted_agent_headers(request))


@router.post("/research/approval-requests/{request_id}/reconcile")
def product_approval_request_reconcile(request_id: str, request: Request) -> dict[str, object]:
    headers = _product_approval_request_headers(request)
    return _backend_request("POST", f"/v1/product/research/approval-requests/{quote(request_id, safe='')}/reconcile",
                            headers=headers)


@router.post("/research/approval-requests/{request_id}/decision")
def product_approval_request_decide(request_id: str, request: Request,
                                    payload: dict[str, object]) -> dict[str, object]:
    headers = _product_approval_request_headers(request)
    return _backend_request("POST", f"/v1/product/research/approval-requests/{quote(request_id, safe='')}/decision",
                            payload, headers=headers)


def _judgment_cancel_user_headers(request: Request) -> dict[str, str]:
    """Keep the internal cancellation intent bound to a real browser user."""
    if SESSION_COOKIE not in request.cookies:
        raise ProductError(401, "product_authentication_required", "请先登录个人账号。")
    if request.headers.get("x-byq-judgment-cancel-confirmation") != "v1":
        raise ProductError(403, "product_confirmation_required", "请明确确认停止当前研究判断。")
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        raise ProductError(403, "product_forbidden", "不允许跨站取消操作。")
    origin = request.headers.get("origin")
    if origin is not None:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            parsed = None
        if (parsed is None or parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.netloc.casefold() != request.headers.get("host", "").casefold()
                or parsed.username or parsed.password or parsed.path
                or parsed.query or parsed.fragment):
            raise ProductError(403, "product_forbidden", "不允许跨站取消操作。")
    if (not GATEWAY_SERVICE_TOKEN or len(GATEWAY_SERVICE_TOKEN.encode("utf-8")) < 32
            or GATEWAY_SERVICE_TOKEN in {PRODUCT_TOKEN, os.environ.get("BYQ_RUNTIME_AUTHORITY_TOKEN")}):
        raise ProductError(503, "product_service_unavailable", "研究判断取消服务暂不可用。")
    return {**_trusted_agent_headers(request),
            "authorization": f"Bearer {GATEWAY_SERVICE_TOKEN}"}


@router.post("/research/tasks/{task_id}/acp-judgment/cancel-intent")
def product_cancel_acp_judgment(task_id: str, request: Request,
                                payload: dict[str, object]) -> dict[str, object]:
    """Record user intent; Backend chooses and locks the exact active root."""
    headers = _judgment_cancel_user_headers(request)
    if set(payload) != {"idempotency_key"}:
        raise ProductError(422, "product_request_invalid", "取消请求需要幂等键。")
    key = payload["idempotency_key"]
    if (not isinstance(key, str) or not 8 <= len(key) <= 96
            or not all(char.isascii() and (char.isalnum() or char in {"-", "_"}) for char in key)):
        raise ProductError(422, "product_request_invalid", "取消幂等键格式无效。")
    return _backend_request(
        "POST", f"/internal/research-judgment/{quote(task_id, safe='')}/acp-root/cancel-intent",
        {"schema_version": "byq-research-judgment-acp-cancel-intent-request.v1",
         "idempotency_key": key}, headers=headers)


@router.get("/research/tasks/{task_id}/continuation-permission")
def product_get_continuation_permission(task_id: str, request: Request) -> dict[str, object]:
    return _backend_request("GET", f"/v1/research/tasks/{quote(task_id, safe='')}/continuation-permission",
                            headers=_continuation_permission_headers(request))


@router.post("/research/tasks/{task_id}/continuation-permission", status_code=201)
def product_create_continuation_permission(task_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    headers = _continuation_permission_headers(request)
    allowed = {"idempotency_key", "execution_profile_id", "confirmed_artifact_ids", "max_turns", "valid_seconds", "turn_timeout_seconds"}
    if set(payload) - allowed:
        raise ProductError(422, "product_request_invalid", "续接许可包含不支持的字段。")
    return _backend_request("POST", f"/v1/research/tasks/{quote(task_id, safe='')}/continuation-permission", payload, headers=headers)


@router.post("/research/tasks/{task_id}/continuation-permission/revoke")
def product_revoke_continuation_permission(task_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    headers = _continuation_permission_headers(request)
    if set(payload) != {"grant_version"}:
        raise ProductError(422, "product_request_invalid", "撤销需要原许可版本。")
    return _backend_request("POST", f"/v1/research/tasks/{quote(task_id, safe='')}/continuation-permission/revoke", payload, headers=headers)


@router.post("/research/tasks", status_code=201)
def product_create_research_task(request: Request, payload: dict[str, object]) -> dict[str, object]:
    principal = _product_principal(request)
    if set(payload) != {"title", "objective"}:
        raise ProductError(422, "product_request_invalid", "research task request has invalid fields")
    supplied = request.headers.get("x-idempotency-key")
    if supplied is not None and (
        not 8 <= len(supplied) <= 96
        or not all(character.isascii() and (character.isalnum() or character in {"-", "_"}) for character in supplied)
    ):
        raise ProductError(422, "product_request_invalid", "research idempotency key has invalid format")
    headers = _trusted_agent_headers(request)
    nonce = hashlib.sha256(json.dumps([
        headers["x-byq-workspace-id"], principal.subject, supplied or uuid.uuid4().hex,
    ], separators=(",", ":")).encode()).hexdigest()[:40]
    return _backend_request(
        "POST",
        "/v1/research/tasks",
        {
            "owner_principal": principal.subject,
            "title": payload.get("title"),
            "objective": payload.get("objective"),
            "trace_id": f"product-task-{nonce}",
            "idempotency_key": f"product-task-{nonce}",
        },
        headers=headers,
    )


@router.get("/research/experiments")
def product_research_experiments(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", "/v1/research/experiments", headers=_trusted_agent_headers(request))


def _ml_nonce(prefix: str, request: Request, *, supplied_key: str | None = None) -> tuple[str, str]:
    supplied = supplied_key if supplied_key is not None else request.headers.get("x-idempotency-key")
    if supplied is not None:
        supplied = supplied.strip()
        if not 8 <= len(supplied) <= 96 or not all(
            character.isalnum() or character in {"-", "_"} for character in supplied
        ):
            raise ProductError(
                422, "product_request_invalid", "ML idempotency key has invalid format",
            )
        nonce = supplied
    else:
        nonce = uuid.uuid4().hex
    key = f"product-ml-{prefix}-{nonce}"
    return key, key


def _ml_artifact_projection(artifact: object) -> dict[str, object] | None:
    if not isinstance(artifact, dict) or artifact.get("kind") not in {
        "ml_strategy_version", "ml_strategy_approval", "ml_model", "ml_model_bundle",
        "ml_regime_snapshot",
        "ml_prediction_snapshot", "signal_snapshot",
    }:
        return None
    content = artifact.get("content") if isinstance(artifact.get("content"), dict) else {}
    kind = str(artifact["kind"])
    allowed = {
        "ml_strategy_version": {"schema_version", "version_id", "name", "learner", "feature_set", "target", "split", "learner_parameters", "signal_policy", "runtime_lock", "validation_plan", "portfolio_policy", "development_window", "prediction_window", "capability_lock", "regime", "routing_policy", "experts"},
        "ml_strategy_approval": {"schema_version", "ml_strategy_version_id", "ml_strategy_artifact_id", "decision", "rationale", "execution_authorized", "execution_outcome"},
        "ml_model": {"schema_version", "training_run_id", "strategy_version_artifact_id", "feature_snapshot_artifact_id", "stock_pool_snapshot_id", "split", "feature_order", "best_iteration", "metrics", "counts", "runtime_lock", "runtime_identity", "content_sha256", "learner_profile", "validation_plan", "folds", "selection_rule", "development_window", "prediction_window", "expert_key", "training_regimes", "coverage"},
        "ml_model_bundle": {"schema_version", "strategy_version_artifact_id", "feature_snapshot_artifact_id", "regime_snapshot_artifact_id", "stock_pool_snapshot_id", "training_run_id", "routing_policy", "experts", "prediction_window", "content_sha256"},
        "ml_regime_snapshot": {"schema_version", "definition", "benchmark_symbol", "lookback_sessions", "counts", "content_sha256"},
        "ml_prediction_snapshot": {"schema_version", "model_artifact_id", "model_bundle_artifact_id", "regime_snapshot_artifact_id", "stock_pool_snapshot_id", "prediction_split", "prediction_window", "runtime_lock", "runtime_identity", "counts", "mode", "content_sha256"},
        "signal_snapshot": {"schema_version", "strategy_version_id", "strategy_version_artifact_id", "execution", "source", "content_sha256"},
    }[kind]
    projected = {key: value for key, value in content.items() if key in allowed}
    return {
        "artifact_id": artifact.get("artifact_id"), "task_id": artifact.get("task_id"),
        "kind": kind, "status": artifact.get("status"), "content_sha256": artifact.get("content_sha256"),
        "created_at": artifact.get("created_at"), "content": projected,
    }


@router.get("/ml/capabilities")
def product_ml_capabilities(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", "/v1/research/ml/capabilities", headers=_trusted_agent_headers(request)
    )


@router.get("/ml/options")
def product_ml_options(
    request: Request, pool_id: str | None = None,
    horizon_sessions: int | None = Query(default=None, ge=1, le=20),
    mode: str | None = Query(default=None, pattern="^(compatible|walk_forward|regime)$"),
    validation_mode: str | None = Query(default=None, pattern="^(expanding|rolling)$"),
    train_sessions: int | None = Query(default=None, ge=60, le=1500),
    validation_sessions: int | None = Query(default=None, ge=10, le=250),
    step_sessions: int | None = Query(default=None, ge=10, le=250),
    folds: int | None = Query(default=None, ge=2, le=12),
    purge_sessions: int | None = Query(default=None, ge=1, le=20),
    embargo_sessions: int | None = Query(default=None, ge=0, le=20),
) -> dict[str, object]:
    _product_principal(request)
    path = "/v1/research/ml/options"
    params: dict[str, object] = {}
    if pool_id is not None:
        params["pool_id"] = pool_id
    if horizon_sessions is not None:
        params["horizon_sessions"] = horizon_sessions
    for name, value in (
        ("mode", mode), ("validation_mode", validation_mode),
        ("train_sessions", train_sessions), ("validation_sessions", validation_sessions),
        ("step_sessions", step_sessions), ("folds", folds),
        ("purge_sessions", purge_sessions), ("embargo_sessions", embargo_sessions),
    ):
        if value is not None:
            params[name] = value
    if params:
        path += "?" + urlencode(params)
    return _backend_request("GET", path, headers=_trusted_agent_headers(request))


@router.get("/ml/studies")
def product_ml_studies(
    request: Request, query: str = "", status: str = "all", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"query": query, "status": status, "limit": limit, "offset": offset})
    return _backend_request(
        "GET", f"/v1/research/ml/studies?{params}", headers=_trusted_agent_headers(request)
    )


@router.get("/ml/studies/{strategy_artifact_id}")
def product_ml_study(strategy_artifact_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    detail = _backend_request(
        "GET", f"/v1/research/ml/studies/{strategy_artifact_id}",
        headers=_trusted_agent_headers(request),
    )
    study = _ml_artifact_projection(detail.get("study"))
    artifacts = [
        projected for item in detail.get("artifacts", [])
        for projected in [_ml_artifact_projection(item)] if projected is not None
    ] if isinstance(detail.get("artifacts"), list) else []
    return {
        "schema_version": "ml-product-study-detail.v1",
        "study": study,
        "management": detail.get("management"),
        "approval_artifact_id": detail.get("approval_artifact_id"),
        "training_runs": detail.get("training_runs", {"runs": [], "total": 0}),
        "prediction_runs": detail.get("prediction_runs", {"runs": [], "total": 0}),
        "backtests": detail.get("backtests", {"backtests": [], "total": 0}),
        "artifacts": artifacts,
    }


@router.post("/ml/studies/{strategy_artifact_id}/lifecycle")
def product_ml_study_lifecycle(
    strategy_artifact_id: str, request: Request, payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    if set(payload) != {"status"} or payload.get("status") not in {"active", "archived"}:
        raise ProductError(
            422, "product_request_invalid", "ML study lifecycle status must be active or archived",
        )
    _, idempotency_key = _ml_nonce("study-lifecycle", request)
    return _backend_request(
        "POST", f"/v1/research/ml/studies/{strategy_artifact_id}/lifecycle",
        {"status": payload["status"], "idempotency_key": idempotency_key},
        headers=_trusted_agent_headers(request),
    )


@router.delete("/ml/studies/{strategy_artifact_id}")
def product_ml_study_delete(strategy_artifact_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "DELETE", f"/v1/research/ml/studies/{strategy_artifact_id}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/ml/workspace")
def product_ml_workspace(request: Request) -> dict[str, object]:
    _product_principal(request)
    headers = _trusted_agent_headers(request)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ml-workspace") as executor:
        workspace_future = executor.submit(
            _backend_request, "GET", "/v1/research/ml/workspace", headers=headers,
        )
        backtests_future = executor.submit(
            _backend_request, "GET", "/v1/research/backtests/catalog?limit=100&offset=0", headers=headers,
        )
        workspace = workspace_future.result()
        raw_backtests = backtests_future.result().get("backtests", [])
    tasks = workspace.get("tasks", [])
    pools = workspace.get("pools", [])
    artifacts = workspace.get("artifacts", [])
    training = workspace.get("training_runs", [])
    predictions = workspace.get("prediction_runs", [])
    backtests = [{key: item.get(key) for key in (
        "job_id", "task_id", "status", "strategy_version_artifact_id", "approval_artifact_id",
        "result_artifact_id", "summary", "error_code", "error_message", "created_at", "finished_at",
    )} for item in raw_backtests if isinstance(item, dict)]
    projected = [_ml_artifact_projection(item) for item in artifacts]
    return {
        "tasks": tasks, "pools": pools, "training_runs": training, "prediction_runs": predictions,
        "artifacts": [item for item in projected if item is not None], "backtests": backtests,
    }


def _ml_command(
    request: Request, path: str, payload: dict[str, object], fields: set[str], prefix: str,
    *, reconcile_training: bool = False,
) -> dict[str, object]:
    _product_principal(request)
    if set(payload) != fields:
        raise ProductError(422, "product_request_invalid", "ML research request has invalid fields")
    trace_id, idempotency_key = _ml_nonce(prefix, request)
    headers = _trusted_agent_headers(request)
    if reconcile_training:
        registration = _backend_request("POST", "/v1/research/ml/training-submissions",
            {**payload, "trace_id": trace_id, "idempotency_key": idempotency_key}, headers=headers)
        watch = registration.get("receipt_watch")
        if not isinstance(watch, dict) or not isinstance(watch.get("watch_id"), str):
            raise ProductError(503, "operation_outcome_unknown", "提交登记结果尚未确认，训练请求未继续发送。")
        if watch.get("state") == "confirmed" and isinstance(watch.get("training_run_id"), str):
            return _backend_request("GET", f"/v1/research/ml/training-runs/{quote(watch['training_run_id'], safe='')}", headers=headers)
        if watch.get("state") == "rejected":
            raise ProductError(409, "ml_submission_rejected", "原训练提交已被明确拒绝，请检查权限和输入后再提交。")
        if watch.get("registration_created") is not True or watch.get("state") != "awaiting_receipt":
            raise ProductError(503, "operation_outcome_unknown", "原训练提交仍在核对中；不会重复发送训练请求。")
    try:
        return _backend_request(
            "POST", path,
            {**payload, "trace_id": trace_id, "idempotency_key": idempotency_key},
            headers=headers,
        )
    except ProductError as error:
        if not reconcile_training or error.code not in {"backend_unavailable", "operation_outcome_unknown"}:
            raise
        # The Backend may commit just after the Product API's POST timeout.
        # Reconcile the same browser key for a short bounded window instead of
        # returning a false failure that encourages a second mutation.
        for delay in (0.0, 0.25, 0.5, 1.0, 2.0):
            if delay:
                time.sleep(delay)
            try:
                reconciled = _backend_request(
                    "GET",
                    "/v1/research/ml/training-runs/reconcile",
                    headers=headers,
                    params={"idempotency_key": idempotency_key},
                )
            except ProductError as reconcile_error:
                if reconcile_error.status_code == 404:
                    continue
                raise error
            return {**reconciled, "reconciliation": {
                "status": "confirmed", "reason": "create_response_timeout",
            }}
        raise error


@router.get("/ml/training-submissions/reconcile")
def product_ml_training_submission(request: Request, idempotency_key: str) -> dict[str, object]:
    _product_principal(request)
    _, key = _ml_nonce("training", request, supplied_key=idempotency_key)
    return _backend_request("GET", "/v1/research/ml/training-submissions/reconcile",
        params={"idempotency_key": key}, headers=_trusted_agent_headers(request))


@router.post("/ml/strategies/versions", status_code=201)
def product_ml_strategy(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _ml_command(request, "/v1/research/ml/strategies/versions", payload, {"task_id", "strategy"}, "strategy")


@router.post("/ml/strategies/approvals", status_code=201)
def product_ml_approval(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _ml_command(request, "/v1/research/ml/strategies/approvals", payload, {"task_id", "ml_strategy_artifact_id", "decision", "rationale"}, "approval")


@router.post("/ml/training-runs", status_code=202)
def product_ml_training(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _ml_command(
        request, "/v1/research/ml/training-runs", payload,
        {"task_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id"}, "training",
        reconcile_training=True,
    )


@router.get("/ml/training-runs/{run_id}")
def product_ml_training_get(run_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/research/ml/training-runs/{run_id}", headers=_trusted_agent_headers(request))


@router.post("/ml/training-runs/{run_id}/cancel")
def product_ml_training_cancel(run_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", f"/v1/research/ml/training-runs/{run_id}/cancel", headers=_trusted_agent_headers(request))


@router.post("/ml/prediction-runs", status_code=202)
def product_ml_prediction(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _ml_command(request, "/v1/research/ml/prediction-runs", payload, {"task_id", "model_artifact_id", "approval_artifact_id", "execution"}, "prediction")


@router.get("/ml/prediction-runs/{run_id}")
def product_ml_prediction_get(run_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/research/ml/prediction-runs/{run_id}", headers=_trusted_agent_headers(request))


@router.get("/ml/prediction-runs/{run_id}/rows")
def product_ml_prediction_rows(
    run_id: str, request: Request, query: str = "", limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"query": query, "limit": limit, "offset": offset})
    return _backend_request(
        "GET", f"/v1/research/ml/prediction-runs/{run_id}/rows?{params}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests/options")
def product_backtest_options(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", "/v1/research/backtests/options", headers=_trusted_agent_headers(request)
    )


@router.post("/backtests", status_code=202)
def product_backtest_submit(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST", "/v1/research/backtests?projection=summary", payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests/{job_id}")
def product_backtest_get(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/backtests/{job_id}/summary",
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests/{job_id}/result")
def product_backtest_result(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/backtests/{job_id}/result",
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests/{job_id}/manifest")
def product_backtest_manifest(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/research/backtests/{job_id}/manifest",
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests/{job_id}/analysis")
def product_backtest_analysis(
    job_id: str, request: Request, section: str = "summary", query: str = "",
    limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"section": section, "query": query, "limit": limit, "offset": offset})
    return _backend_request(
        "GET", f"/v1/research/backtests/{job_id}/analysis?{params}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/backtests")
def product_backtests(
    request: Request, query: str = "", status: str = "", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"query": query, "status": status, "limit": limit, "offset": offset})
    return _backend_request(
        "GET", f"/v1/research/backtests/catalog?{params}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/backtests/{job_id}/run")
def product_backtest_run(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/research/backtests/{job_id}/run?projection=summary",
        headers=_trusted_agent_headers(request),
    )


@router.post("/backtests/{job_id}/cancel")
def product_backtest_cancel(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/research/backtests/{job_id}/cancel?projection=summary",
        headers=_trusted_agent_headers(request),
    )

@router.delete("/backtests/{job_id}")
def product_backtest_delete(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "DELETE",
        f"/v1/research/backtests/{job_id}?projection=summary",
        headers=_trusted_agent_headers(request),
    )


@router.post("/optimization-jobs", status_code=202)
def product_optimization_job_submit(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    headers = _trusted_agent_headers(request)
    # The Backend accepts a trace only when it matches its trusted context.
    # Bind the body to the same Gateway-generated trace and discard any
    # caller-provided value.
    return _backend_request(
        "POST",
        "/v1/research/optimization-jobs",
        {**payload, "trace_id": headers["x-byq-trace-id"]},
        headers=headers,
    )


@router.get("/optimization-jobs/{job_id}")
def product_optimization_job_get(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/optimization-jobs/{quote(job_id, safe='')}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/optimization-jobs")
def product_optimization_job_find(
    request: Request, task_id: str, idempotency_key: str,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"task_id": task_id, "idempotency_key": idempotency_key})
    return _backend_request(
        "GET",
        f"/v1/research/optimization-jobs?{params}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/optimization-jobs/{job_id}/cancel")
def product_optimization_job_cancel(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/research/optimization-jobs/{quote(job_id, safe='')}/cancel",
        headers=_trusted_agent_headers(request),
    )


@router.get("/strategies/versions/{artifact_id}/export")
def product_strategy_export(artifact_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/strategies/versions/{artifact_id}/export",
        headers=_trusted_agent_headers(request),
    )


@router.get("/strategies/versions/{artifact_id}/approval")
def product_strategy_version_approval(artifact_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/strategies/versions/{artifact_id}/approval",
        headers=_trusted_agent_headers(request),
    )


@router.get("/research/task-options")
def product_research_task_options(request: Request, limit: int = 50) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/research/task-options?limit={limit}", headers=_trusted_agent_headers(request)
    )


@router.get("/strategies")
def product_strategies(
    request: Request, lifecycle: str = "active", limit: int = 50, offset: int = 0
) -> dict[str, object]:
    _product_principal(request)
    if lifecycle not in {"active", "superseded", "all"}:
        raise ProductError(422, "product_strategy_view_invalid", "strategy lifecycle view is invalid")
    return _backend_request(
        "GET",
        f"/v1/research/strategies?lifecycle={lifecycle}&limit={limit}&offset={offset}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/signal-snapshots")
def product_signal_snapshots(request: Request) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request("GET", "/v1/research/artifacts", headers=_trusted_agent_headers(request))
    artifacts = body.get("artifacts", [])
    if isinstance(artifacts, list):
        return {
            "snapshots": [
                a for a in artifacts if isinstance(a, dict) and a.get("kind") == "signal_snapshot"
            ]
        }
    return {"snapshots": []}


@router.post("/signal-producer/jobs", status_code=202)
def product_signal_producer_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/research/signal-producer/jobs",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/signal-producer/jobs")
def product_signal_producer_list(request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/signal-producer/jobs?limit={limit}&offset={offset}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/signal-producer/jobs/{job_id}")
def product_signal_producer_get(job_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/signal-producer/jobs/{job_id}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/strategies/drafts", status_code=201)
def product_strategy_draft_save(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/research/strategies/drafts",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.delete("/strategies/drafts/{artifact_id}")
def product_strategy_draft_delete(artifact_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "DELETE",
        f"/v1/research/strategies/drafts/{artifact_id}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/strategies/{strategy_id}/versions")
def product_strategy_versions(strategy_id: str, request: Request, limit: int = 1000, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/strategies/{strategy_id}/versions?{urlencode({'limit': limit, 'offset': offset})}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/strategies/{strategy_id}/backtest-count")
def product_strategy_backtest_count(strategy_id: str, request: Request, limit: int = 1000, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/research/strategies/{strategy_id}/backtest-count?{urlencode({'limit': limit, 'offset': offset})}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/strategies/validate", status_code=201)
def product_strategy_validate(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/research/strategies/validate",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/strategies/versions", status_code=201)
def product_strategy_version_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/research/strategies/versions",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/strategies/approvals", status_code=201)
def product_strategy_approval_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    principal = _product_principal(request)
    normalized = dict(payload)
    normalized["reviewer_principal"] = principal.subject
    return _backend_request(
        "POST",
        "/v1/research/strategies/approvals",
        normalized,
        headers=_trusted_agent_headers(request),
    )


@router.get("/factors")
def product_factors(request: Request) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request("GET", "/v1/research/artifacts", headers=_trusted_agent_headers(request))
    artifacts = body.get("artifacts", [])
    if isinstance(artifacts, list):
        return {"factors": [a for a in artifacts if isinstance(a, dict) and a.get("kind") == "factor_result"]}
    return {"factors": []}


@router.get("/approvals/{approval_id}")
def product_approval_get(approval_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request(
        "GET",
        f"/v1/agents/approvals/{approval_id}",
        headers=_trusted_agent_headers(request),
    )
    approval = body.get("approval")
    return {"approval": _product_approval_projection(request, approval)}


@router.get("/approvals")
def product_approvals(
    request: Request, status: str | None = None, limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({
        **({"status": status} if status else {}), "limit": limit, "offset": offset,
    })
    body = _backend_request(
        "GET", f"/v1/agents/approvals?{params}", headers=_trusted_agent_headers(request),
    )
    approvals = body.get("approvals")
    conversation_cache: dict[str, dict[str, object] | None] = {}
    return {
        "approvals": [
            _product_approval_projection(request, item, conversation_cache=conversation_cache)
            for item in approvals if isinstance(item, dict)
        ] if isinstance(approvals, list) else [],
        "total": body.get("total", 0),
        "pending_count": body.get("pending_count", 0),
        "limit": body.get("limit", limit),
        "offset": body.get("offset", offset),
    }


@router.post("/approvals/{approval_id}/decision")
def product_approval_decision(approval_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    if payload.get("decision") == "approved":
        current = _backend_request(
            "GET", f"/v1/agents/approvals/{approval_id}",
            headers=_trusted_agent_headers(request),
        ).get("approval")
        if isinstance(current, dict) and current.get("action") == "byq_ml_training_create" \
                and current.get("status") == "pending":
            preview = current.get("resource_preview")
            if not isinstance(preview, dict) or preview.get("schema_version") != "ml-training-submission-preview.v1" \
                    or preview.get("watch_id") != current.get("resource_id") \
                    or preview.get("state") != "prepared" \
                    or any(not isinstance(preview.get(key), str) or not preview[key] for key in (
                        "task_id", "ml_strategy_artifact_id", "stock_pool_snapshot_id", "idempotency_key",
                    )):
                raise ProductError(409, "training_submission_preview_unavailable",
                                   "exact frozen training submission preview is unavailable")
    body = _backend_request(
        "POST",
        f"/v1/agents/approvals/{approval_id}/decision",
        payload,
        headers=_trusted_agent_headers(request),
    )
    approval = _product_approval_projection(request, body.get("approval"))
    if approval.get("continuation_status") in {"queued", "failed"} and isinstance(approval.get("conversation_id"), str):
        from .main import continue_approval_conversation

        continuation = continue_approval_conversation(
            request, str(approval["conversation_id"]), str(approval.get("approval_id", approval_id)),
            str(approval.get("status", "")), str(approval.get("action", "")),
        )
        approval["continuation_status"] = continuation["status"]
    return {"approval": approval}


@router.post("/approvals/{approval_id}/continue")
def product_approval_continue(approval_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request(
        "GET", f"/v1/agents/approvals/{approval_id}", headers=_trusted_agent_headers(request),
    )
    approval = _product_approval_projection(request, body.get("approval"))
    if approval.get("status") not in {"approved", "rejected"}:
        raise ProductError(409, "approval_not_decided", "approval has not been decided")
    if approval.get("business_action") is not None:
        # Plan-bound approvals are represented by an exact ResearchTask action.
        # DSH continuation is not a second settlement authority for that action.
        return {"approval": approval}
    if isinstance(approval.get("conversation_id"), str):
        from .main import continue_approval_conversation

        continuation = continue_approval_conversation(
            request, str(approval["conversation_id"]), str(approval.get("approval_id", approval_id)),
            str(approval.get("status", "")), str(approval.get("action", "")),
        )
        approval["continuation_status"] = continuation["status"]
    return {"approval": approval}


def _product_approval_projection(
    request: Request, value: object,
    *, conversation_cache: dict[str, dict[str, object] | None] | None = None,
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid approval")
    projected = {
        key: value.get(key) for key in (
            "approval_id", "run_id", "action", "reason", "resource_type", "resource_id",
            "status", "decision_reason", "execution_outcome", "continuation_status",
            "created_at", "updated_at",
        )
    }
    preview = value.get("resource_preview")
    if value.get("action") == "byq_ml_training_create" and isinstance(preview, dict) \
            and preview.get("schema_version") == "ml-training-submission-preview.v1" \
            and preview.get("watch_id") == value.get("resource_id"):
        projected["resource_preview"] = {key: preview.get(key) for key in (
            "schema_version", "watch_id", "state", "task_id", "experiment_id",
            "ml_strategy_artifact_id", "stock_pool_snapshot_id", "idempotency_key",
        )}
    business_action = value.get("business_action")
    if isinstance(business_action, dict) and set(business_action) >= {"task_id", "action_id", "status"}:
        projected["business_action"] = {
            "task_id": business_action["task_id"],
            "action_id": business_action["action_id"],
            "status": business_action["status"],
        }
    else:
        projected["business_action"] = None
    source_session_id = value.get("source_session_id")
    if isinstance(source_session_id, str) and source_session_id:
        conversation = conversation_cache.get(source_session_id) if conversation_cache is not None else None
        if conversation_cache is None or source_session_id not in conversation_cache:
            try:
                conversation_body = _backend_request(
                    "GET", f"/v1/product/conversations/by-runtime/{quote(source_session_id, safe='')}",
                    headers=_trusted_agent_headers(request),
                )
                candidate = conversation_body.get("conversation")
                conversation = candidate if isinstance(candidate, dict) else None
            except ProductError as exc:
                if exc.status_code != 404:
                    raise
                conversation = None
            if conversation_cache is not None:
                conversation_cache[source_session_id] = conversation
        if isinstance(conversation, dict) and isinstance(conversation.get("conversation_id"), str):
            projected["conversation_id"] = conversation["conversation_id"]
            projected["conversation_title"] = conversation.get("title")
    return projected


@router.post("/data-center/demands", status_code=202)
def product_data_demand_create(request: Request, payload: dict[str, object]):
    _data_actor_headers(request, require_admin=True)
    return _backend_request("POST", "/v1/agent/data-demands", payload,
        headers=_trusted_agent_headers(request))


@router.get("/data-center/demands/by-key/{idempotency_key}")
def product_data_demand_reconcile(idempotency_key: str, request: Request):
    _product_principal(request)
    return _backend_request("GET", "/v1/agent/data-demands/by-key/" + quote(idempotency_key, safe=""),
        headers=_trusted_agent_headers(request))


@router.get("/data-center/demands/{demand_id}")
def product_data_demand_get(demand_id: str, request: Request):
    _product_principal(request)
    return _backend_request("GET", "/v1/agent/data-demands/" + quote(demand_id, safe=""),
        headers=_trusted_agent_headers(request))


@router.get("/data-center/capabilities")
def product_data_center_capabilities(request: Request) -> dict[str, object]:
    return _backend_request("GET", "/v1/data-center/capabilities", headers=_data_actor_headers(request))


@router.get("/data-center/research-sync-controls")
def product_research_sync_controls(request: Request):
    headers, _ = _agent_execution_options_user_headers(request, required_sync_group="operations")
    return _backend_request("GET", "/v1/data-center/research-sync-controls",
                            headers={**_trusted_agent_headers(request), **headers})


@router.put("/data-center/research-sync-controls/{capability}")
def product_set_research_sync_controls(capability: str, payload: dict[str, object], request: Request):
    headers, _ = _agent_execution_options_user_headers(request, write=True, required_sync_group="operations")
    return _backend_request("PUT", f"/v1/data-center/research-sync-controls/{quote(capability, safe='')}",
                            payload=payload, headers={**_trusted_agent_headers(request), **headers})


@router.post("/data-center/research-sync-requests/{sync_id}/stop")
def product_stop_research_sync(sync_id: str, payload: dict[str, object], request: Request):
    headers, _ = _agent_execution_options_user_headers(request, write=True, required_sync_group="operations")
    return _backend_request("POST", f"/v1/data-center/research-sync-requests/{quote(sync_id, safe='')}/stop",
                            payload=payload, headers={**_trusted_agent_headers(request), **headers})


@router.get("/data-center/research-sync-requests")
def product_research_sync_requests(request: Request, view: str = "personal") -> dict[str, object]:
    if view not in {"personal", "operations"}:
        raise ProductError(422, "product_request_invalid", "invalid research sync request view")
    headers, _ = _agent_execution_options_user_headers(
        request, required_sync_group="operations" if view == "operations" else "research",
    )
    return _backend_request(
        "GET", "/v1/data-center/research-sync-requests", params={"view": view},
        headers={**_trusted_agent_headers(request), **headers},
    )


@router.get("/data-center/status")
def product_data_center_status(request: Request, view: str = "full") -> dict[str, object]:
    if view not in {"summary", "full"}:
        raise ProductError(422, "product_data_center_view_invalid", "data-center view is invalid")
    return _backend_request(
        "GET",
        f"/v1/data-center/status?view={view}",
        headers=_data_actor_headers(request),
    )


@router.post("/data-center/source/credentials", status_code=201)
def product_tushare_credential_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-sources/tushare/credentials",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.put("/data-center/source/credentials/{credential_id}")
def product_tushare_credential_update(
    credential_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    return _backend_request(
        "PUT",
        f"/v1/data-sources/tushare/credentials/{credential_id}",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/source/credentials/{credential_id}/revoke")
def product_tushare_credential_revoke(
    credential_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    return _backend_request(
        "POST",
        f"/v1/data-sources/tushare/credentials/{credential_id}/revoke",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/source/test")
def product_tushare_connection_test(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-sources/tushare/test",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/sync-jobs", status_code=201)
def product_data_sync_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-sync/jobs",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/automation")
def product_market_sync_automation(request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        "/v1/data-sync/automation",
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.put("/data-center/automation/config")
def product_market_sync_automation_update(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    return _backend_request(
        "PUT",
        "/v1/data-sync/automation/config",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/automation/run-now", status_code=202)
def product_market_sync_run_now(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-sync/automation/run-now",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/automation/run-now/{request_id}")
def product_market_sync_run_get(request_id: str, request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        f"/v1/data-sync/automation/run-now/{request_id}",
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/sync-jobs/{job_id}")
def product_data_sync_get(job_id: str, request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        f"/v1/data-sync/jobs/{job_id}",
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/coverage")
def product_data_coverage(request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        "/v1/data-center/coverage",
        headers=_data_actor_headers(request),
    )


@router.post("/data-center/readiness")
def product_data_readiness(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-center/readiness",
        payload,
        headers=_data_actor_headers(request),
    )


def _conversation_preparation_headers(request: Request, *, write: bool = False) -> dict[str, str]:
    if SESSION_COOKIE not in request.cookies:
        raise ProductError(401, "product_human_identity_required", "durable user login required")
    if write and request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        raise ProductError(403, "product_cross_site_write_rejected", "cross-site data requests are rejected")
    try:
        return _trusted_agent_headers(request)
    except ProductAuthError as exc:
        raise ProductError(exc.status_code, exc.code, exc.message) from exc


def _conversation_preparation_path(conversation_id: str, request_id: str | None = None) -> str:
    path = f"/v1/data-center/conversations/{quote(conversation_id, safe='')}/research-preparations"
    return path if request_id is None else f"{path}/{quote(request_id, safe='')}"


@router.post("/data-center/conversations/{conversation_id}/research-preparations")
def product_conversation_preparation_create(conversation_id: str, request: Request, payload: dict[str, object]):
    return _backend_request("POST", _conversation_preparation_path(conversation_id), payload,
                            headers=_conversation_preparation_headers(request, write=True))


@router.get("/data-center/conversations/{conversation_id}/research-preparations")
def product_conversation_preparation_list(conversation_id: str, request: Request):
    return _backend_request("GET", _conversation_preparation_path(conversation_id),
                            headers=_conversation_preparation_headers(request))


@router.get("/data-center/conversations/{conversation_id}/research-preparations/{request_id}")
def product_conversation_preparation_get(conversation_id: str, request_id: str, request: Request):
    return _backend_request("GET", _conversation_preparation_path(conversation_id, request_id),
                            headers=_conversation_preparation_headers(request))


@router.post("/data-center/conversations/{conversation_id}/research-preparations/{request_id}/control")
def product_research_control(conversation_id: str, request_id: str, payload: dict[str, object], request: Request):
    return _backend_request("POST", _conversation_preparation_path(conversation_id, request_id) + "/control",
                            payload, headers=_conversation_preparation_headers(request, write=True))


@router.post("/data-center/conversations/{conversation_id}/research-preparations/{request_id}/stop-continuation")
def product_conversation_preparation_stop(conversation_id: str, request_id: str, request: Request):
    return _backend_request(
        "POST", _conversation_preparation_path(conversation_id, request_id) + "/stop-continuation",
        headers=_conversation_preparation_headers(request, write=True),
    )


@router.post("/data-center/conversations/{conversation_id}/research-preparations/{request_id}/retry")
def product_conversation_preparation_retry(
    conversation_id: str, request_id: str, request: Request, payload: dict[str, object],
):
    return _backend_request("POST", _conversation_preparation_path(conversation_id, request_id) + "/retry",
                            payload, headers=_conversation_preparation_headers(request, write=True))


@router.post("/data-center/research-preparations")
def product_research_preparation_create(
    request: Request, payload: dict[str, object],
) -> dict[str, object]:
    """Create an admin-confirmed bounded repair using the Product API boundary."""

    return _backend_request(
        "POST",
        "/v1/data-center/research-preparations",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/research-preparations/{request_id}")
def product_research_preparation_get(request_id: str, request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        f"/v1/data-center/research-preparations/{request_id}",
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/research-preparations/{request_id}/retry")
def product_research_preparation_retry(
    request_id: str, request: Request, payload: dict[str, object],
) -> dict[str, object]:
    return _backend_request(
        "POST",
        f"/v1/data-center/research-preparations/{request_id}/retry",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.post("/data-center/security-master/sync-jobs", status_code=201)
def product_security_master_sync_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request(
        "POST",
        "/v1/data-sync/security-master/jobs",
        payload,
        headers=_data_actor_headers(request, require_admin=True),
    )


@router.get("/data-center/security-master/sync-jobs/{job_id}")
def product_security_master_sync_get(job_id: str, request: Request) -> dict[str, object]:
    return _backend_request(
        "GET",
        f"/v1/data-sync/security-master/jobs/{job_id}",
        headers=_data_actor_headers(request, require_admin=True),
    )


_FUND_CATALOG = "/v1/data/fund-catalog"


def _fund_catalog_headers(request: Request, *, require_admin: bool = False) -> dict[str, str]:
    identity, _ = _agent_execution_options_user_headers(request, write=request.method == "POST")
    return {**_data_actor_headers(request, require_admin=require_admin), **identity}


def _catalog_symbol_path(symbol: str, *, refresh: bool = False) -> str:
    if not re.fullmatch(r"[0-9]{6,7}\.(?:OF|SH|SZ)", symbol) or (refresh and len(symbol) != 9):
        raise ProductError(422, "invalid_fund_code", "基金代码格式无效")
    return f"{_FUND_CATALOG}/{symbol}"


@router.get("/data-center/lifecycle-quality")
def product_lifecycle_quality(request: Request) -> dict[str, object]:
    return _backend_request("GET", "/v1/data/lifecycle-quality", headers=_fund_catalog_headers(request),
                            params=dict(request.query_params))


@router.get("/data-center/macro")
def product_macro(request: Request):
    return _backend_request("GET", "/v1/data/macro", headers=_fund_catalog_headers(request))


@router.get("/data-center/macro/history")
def product_macro_history(request: Request):
    return _backend_request("GET", "/v1/data/macro/history", headers=_fund_catalog_headers(request),
                            params=dict(request.query_params))


@router.post("/data-center/macro/schedule")
def product_macro_schedule(payload: dict[str, object], request: Request):
    return _backend_request("POST", "/v1/data/macro/schedule", payload,
                            headers=_fund_catalog_headers(request, require_admin=True))


@router.post("/data-center/macro/sync", status_code=202)
def product_macro_sync(payload: dict[str, object], request: Request):
    return _backend_request("POST", "/v1/data/macro/sync", payload,
                            headers=_fund_catalog_headers(request, require_admin=True))


@router.get("/data-center/fund-catalog")
def product_funds(request: Request) -> dict[str, object]:
    return _backend_request("GET", _FUND_CATALOG, headers=_fund_catalog_headers(request),
                            params=dict(request.query_params))


@router.get("/data-center/fund-catalog/sync")
def product_fund_sync_status(request: Request) -> dict[str, object]:
    return _backend_request("GET", f"{_FUND_CATALOG}/sync", headers=_fund_catalog_headers(request, require_admin=True))


@router.post("/data-center/fund-catalog/sync", status_code=202)
def product_fund_sync(request: Request, payload: dict[str, object]) -> dict[str, object]:
    return _backend_request("POST", f"{_FUND_CATALOG}/sync", payload,
                            headers=_fund_catalog_headers(request, require_admin=True))


@router.get("/data-center/fund-catalog/{symbol}")
def product_fund_detail(symbol: str, request: Request) -> dict[str, object]:
    return _backend_request("GET", _catalog_symbol_path(symbol), headers=_fund_catalog_headers(request),
                            params=dict(request.query_params))


@router.get("/data-center/fund-catalog/{symbol}/managers")
def product_fund_managers(symbol: str, request: Request) -> dict[str, object]:
    return _backend_request("GET", _catalog_symbol_path(symbol) + "/managers", headers=_fund_catalog_headers(request))


@router.post("/data-center/fund-catalog/{symbol}/managers")
def product_fund_manager_refresh(symbol: str, request: Request) -> dict[str, object]:
    return _backend_request("POST", _catalog_symbol_path(symbol, refresh=True) + "/managers", {},
                            headers=_fund_catalog_headers(request, require_admin=True))


@router.get("/data-center/securities")
def product_security_master_list(request: Request) -> dict[str, object]:
    params = {key: value for key, value in request.query_params.items()}
    return _backend_request(
        "GET",
        "/v1/data-center/securities",
        headers=_data_actor_headers(request),
        params=params,
    )


@router.get("/admin/users")
def product_admin_users(request: Request) -> dict[str, object]:
    user = resolve_user(request)
    if user.get("role") != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    return _backend_request("GET", "/v1/users", headers={"x-byq-actor-role": "admin"})


@router.put("/admin/users/{user_id}/research-sync-groups")
def product_admin_research_sync_groups(user_id: str, payload: dict[str, object], request: Request):
    headers, _ = _agent_execution_options_user_headers(request, write=True)
    return _backend_request("PUT", f"/v1/users/{quote(user_id, safe='')}/research-sync-groups",
                            payload=payload, headers=headers)


@router.post("/admin/users/{user_id}/disable")
def product_admin_disable_user(user_id: str, request: Request) -> dict[str, object]:
    user = resolve_user(request)
    if user.get("role") != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    return _backend_request("POST", f"/v1/users/{user_id}/disable", headers={"x-byq-actor-role": "admin"})


@router.get("/settings/status")
def product_settings_status(request: Request) -> dict[str, object]:
    _product_principal(request)
    return {
        "profile": {"configured": True},
        "model_provider": {"configured": False},
        "data_provider": {"provider": "tushare", "migration": "not_started"},
        "storage": {"status": "ready"},
        "approval_inbox": {"pending": 0},
    }


@router.get("/profile")
def product_profile_get(request: Request) -> dict[str, object]:
    return {"profile": _public_profile(resolve_user(request))}


@router.put("/profile")
def product_profile_update(request: Request, payload: dict[str, object]) -> dict[str, object]:
    user = resolve_user(request)
    user_id = user.get("user_id")
    if not isinstance(user_id, str):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid user")
    body = _backend_request(
        "PUT",
        f"/v1/users/{user_id}/profile",
        payload,
        headers={"x-byq-owner-user-id": user_id},
    )
    updated = body.get("user")
    if not isinstance(updated, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid user")
    return {"profile": _public_profile(updated)}


@router.get("/settings/appearance")
def product_appearance_get(request: Request) -> dict[str, object]:
    user = resolve_user(request)
    user_id = user.get("user_id")
    if not isinstance(user_id, str):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid user")
    body = _backend_request(
        "GET",
        f"/v1/users/{user_id}/ui-preferences",
        headers={"x-byq-owner-user-id": user_id},
    )
    preferences = body.get("preferences")
    if not isinstance(preferences, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned invalid UI preferences")
    return {"preferences": preferences}


@router.put("/settings/appearance")
def product_appearance_update(request: Request, payload: dict[str, object]) -> dict[str, object]:
    user = resolve_user(request)
    user_id = user.get("user_id")
    if not isinstance(user_id, str):
        raise ProductError(502, "backend_invalid_response", "backend returned an invalid user")
    body = _backend_request(
        "PUT",
        f"/v1/users/{user_id}/ui-preferences",
        payload,
        headers={"x-byq-owner-user-id": user_id},
    )
    preferences = body.get("preferences")
    if not isinstance(preferences, dict):
        raise ProductError(502, "backend_invalid_response", "backend returned invalid UI preferences")
    return {"preferences": preferences}


@router.get("/settings/security/key-history")
def product_key_history(request: Request) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request(
        "GET", "/v1/users/model-credential-audit?limit=50", headers=_trusted_agent_headers(request)
    )
    events = body.get("events")
    fields = ("action", "purpose", "credential_id", "created_at")
    if not isinstance(events, list) or any(
        not isinstance(row, dict) or any(
            row.get(key) is not None and not isinstance(row[key], str) for key in fields
        ) for row in events
    ):
        raise ProductError(502, "backend_invalid_response", "backend returned invalid key history")
    return {"events": [{key: row.get(key) for key in fields} for row in events]}


def _system_model() -> dict[str, str]:
    """Only the qualified environment route can serve unbound ordinary turns."""
    unavailable = {"status": "unavailable"}
    try:
        response = httpx.get(f"{RUNTIME_ADAPTER_URL}/readyz", timeout=1.0)
        response.raise_for_status()
        ready = response.json()
    except (httpx.HTTPError, ValueError):
        return unavailable
    if not isinstance(ready, dict) or ready.get("runtime_adapter") != "ready":
        return unavailable
    if ready.get("model_credentials") in ("resolver", "missing"):
        return {"status": "missing"}
    if (ready.get("model_credentials") == "configured"
            and ready.get("model_provider") == PRODUCT_TURN_PROVIDER
            and ready.get("model") == PRODUCT_TURN_MODEL):
        return {"status": "configured", "model": PRODUCT_TURN_MODEL}
    return unavailable


@router.get("/settings/models")
def product_model_settings(request: Request) -> dict[str, object]:
    _product_principal(request)
    headers = _trusted_agent_headers(request)
    catalog = _backend_request("GET", "/v1/users/model-catalog", headers=headers)
    credential_body = _backend_request("GET", "/v1/users/model-credentials", headers=headers)
    profile_body = _backend_request("GET", "/v1/users/model-profiles", headers=headers)
    binding_body = _backend_request("GET", "/v1/users/model-bindings", headers=headers)
    credentials = credential_body.get("credentials", [])
    if not isinstance(credentials, list) or any(not isinstance(item, dict) for item in credentials):
        raise ProductError(502, "backend_invalid_response", "backend returned invalid credentials")
    model_credentials = [item for item in credentials if item.get("purpose") == "model_api_key"]
    search_records = [
        item for item in credentials
        if item.get("purpose") == "web_search_api_key" and item.get("status") != "revoked"
    ]
    if len(search_records) > 1:
        raise ProductError(502, "backend_invalid_response", "backend returned ambiguous search credentials")
    if search_records:
        search_row = search_records[0]
        if (search_row.get("scope") != "user" or search_row.get("provider") != "deepseek"
                or search_row.get("status") not in {"active", "disabled"}
                or type(search_row.get("version")) is not int or search_row["version"] < 1
                or not isinstance(search_row.get("credential_id"), str)
                or not re.fullmatch(r"cred_[0-9a-f]{32}", search_row["credential_id"])
                or (search_row.get("masked") is not None
                    and not isinstance(search_row.get("masked"), str))):
            raise ProductError(502, "backend_invalid_response", "backend returned invalid search credentials")
        search_credential = {
            "configured": search_row["status"] == "active",
            "status": search_row["status"],
            "masked": search_row.get("masked"),
            "version": search_row["version"],
            "credential_id": search_row["credential_id"],
            "provider": "deepseek",
        }
    else:
        search_credential = {
            "configured": False,
            "status": "missing",
            "masked": None,
            "version": None,
            "credential_id": None,
            "provider": "deepseek",
        }
    return {
        "provider": "deepseek",
        "system_model": _system_model(),
        "providers": catalog.get("providers", []),
        "configured": any(
            isinstance(item, dict) and item.get("status") == "active"
            for item in model_credentials
        ),
        "search_credential": search_credential,
        "models": catalog.get("models", []),
        "agents": catalog.get("agents", []),
        "credential_items": model_credentials,
        "profiles": profile_body.get("profiles", []),
        "bindings": binding_body.get("bindings", []),
        "encryption": credential_body.get("encryption", {}),
        "credentials": {"masked": True, "write_only": True},
    }


@router.get("/settings/models/credentials/receipts")
def product_model_credential_receipt(
    request: Request,
    operation: str,
    request_id: str,
    credential_id: str | None = None,
    purpose: str = "model_api_key",
) -> dict[str, object]:
    from urllib.parse import urlencode
    params = {"operation":operation,"request_id":request_id}
    if credential_id is not None:
        params["credential_id"] = credential_id
    if purpose != "model_api_key":
        params["purpose"] = purpose
    return _backend_request("GET","/v1/users/model-credentials/receipts?"+urlencode(params),headers=_trusted_agent_headers(request))


@router.post("/settings/models/credentials", status_code=201)
def product_model_credential_create(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/users/model-credentials",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.put("/settings/models/credentials/{credential_id}")
def product_model_credential_update(
    credential_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "PUT",
        f"/v1/users/model-credentials/{credential_id}",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/settings/models/credentials/{credential_id}/revoke")
def product_model_credential_revoke(
    credential_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/model-credentials/{credential_id}/revoke",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/settings/models/credentials/{credential_id}/models")
def product_model_credential_models(credential_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/users/model-credentials/{credential_id}/models",
        headers=_trusted_agent_headers(request),
    )


@router.get("/settings/models/profiles/receipts")
def product_model_profile_receipt(request: Request, key_name: str) -> dict[str, object]:
    from urllib.parse import urlencode
    return _backend_request("GET", "/v1/users/model-profiles/receipts?"+urlencode({"key_name":key_name}), headers=_trusted_agent_headers(request))


@router.post("/settings/models/profiles", status_code=201)
def product_model_profile_create(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/users/model-profiles",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/settings/models/commands/receipts")
def product_model_command_receipt(request: Request, operation: str, resource_id: str, expected_version: int, profile_id: str | None = None) -> dict[str, object]:
    from urllib.parse import urlencode
    params={"operation":operation,"resource_id":resource_id,"expected_version":expected_version}
    if profile_id is not None:params["profile_id"]=profile_id
    return _backend_request("GET","/v1/users/model-commands/receipts?"+urlencode(params),headers=_trusted_agent_headers(request))


@router.post("/settings/models/profiles/{profile_id}/delete")
def product_model_profile_delete(
    profile_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/model-profiles/{profile_id}/delete",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/settings/models/profiles/{profile_id}/disable")
def product_model_profile_disable(
    profile_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/model-profiles/{profile_id}/disable",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/settings/models/profiles/{profile_id}/enable")
def product_model_profile_enable(
    profile_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/model-profiles/{profile_id}/enable",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.put("/settings/models/bindings/{agent_id}")
def product_model_binding_update(
    agent_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "PUT",
        f"/v1/users/model-bindings/{agent_id}",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/settings/agent-policy")
def product_agent_policy(request: Request) -> dict[str, object]:
    _product_principal(request)
    approval_body = _backend_request(
        "GET", "/v1/agents/approvals?status=pending&limit=1&offset=0",
        headers=_trusted_agent_headers(request),
    )
    pending = int(approval_body.get("pending_count") or approval_body.get("total") or 0)
    policy_body = _backend_request(
        "GET",
        "/v1/users/agent-policy",
        headers=_trusted_agent_headers(request),
    )
    personal = policy_body.get("policy", {})
    return {
        "platform_policy": {
            "automation_enabled": False,
            "paused": False,
            "default_decision_mode": "manual",
            "max_auto_executions_per_hour": 20,
            "max_auto_failures_per_hour": 3,
        },
        "personal_policy": personal,
        "rules": policy_body.get("rules", []),
        "presets": policy_body.get("presets", []),
        "audit": policy_body.get("audit", []),
        "approval_inbox": {"pending": pending},
    }


@router.get("/settings/agent-policy/receipts")
def product_agent_policy_receipt(request: Request, operation: str, request_id: str, resource_id: str | None = None) -> dict[str, object]:
    from urllib.parse import urlencode
    params={"operation":operation,"request_id":request_id}
    if resource_id is not None:params["resource_id"]=resource_id
    return _backend_request("GET","/v1/users/agent-policy/receipts?"+urlencode(params),headers=_trusted_agent_headers(request))


@router.put("/settings/agent-policy")
def product_agent_policy_update(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    body = _backend_request(
        "PUT",
        "/v1/users/agent-policy",
        payload,
        headers=_trusted_agent_headers(request),
    )
    return {"personal_policy": body.get("policy", {})}


@router.post("/settings/agent-policy/rules", status_code=201)
def product_agent_policy_rule_create(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/users/agent-policy/rules",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.put("/settings/agent-policy/rules/{rule_id}")
def product_agent_policy_rule_update(
    rule_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "PUT",
        f"/v1/users/agent-policy/rules/{rule_id}",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/settings/agent-policy/rules/{rule_id}/delete")
def product_agent_policy_rule_delete(
    rule_id: str,
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/agent-policy/rules/{rule_id}/delete",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/settings/agent-policy/presets/{preset_id}/apply")
def product_agent_policy_preset_apply(preset_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        f"/v1/users/agent-policy/presets/{preset_id}/apply",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/settings/assets")
def product_assets(request: Request) -> dict[str, object]:
    _product_principal(request)
    strategies, backtests, pools, accounts = _asset_lists(request)
    result: dict[str, object] = {
        "strategies": strategies,
        "backtests": backtests,
        "pools": pools,
        "paper_accounts": accounts,
        "summary": {
            "strategies": len(strategies),
            "backtests": len(backtests),
            "pools": len(pools),
            "paper_accounts": len(accounts),
        },
    }
    workspace = _session_workspace(request)
    if workspace is not None:
        result["workspace"] = workspace
    return result


@router.get("/settings/assets/export")
def product_assets_export(request: Request) -> dict[str, object]:
    principal = _product_principal(request)
    headers = _trusted_agent_headers(request)
    strategies, backtests, pools, accounts = _asset_lists(request)
    portable_strategies = [item for value in strategies if (item := _portable_strategy(value))]
    portable_backtests = [item for value in backtests if (item := _portable_backtest(value))]
    portable_accounts: list[object] = []
    for account in accounts:
        account_id = account.get("account_id") if isinstance(account, dict) else None
        if not isinstance(account_id, str):
            continue
        body = _backend_request("GET", f"/v1/paper/accounts/{account_id}/export", headers=headers)
        bundle = body.get("bundle")
        if isinstance(bundle, dict):
            portable_accounts.append(bundle)
    assets = {
        "strategies": portable_strategies,
        "backtests": portable_backtests,
        "pools": [_clean_pool(value) for value in pools],
        "paper_accounts": portable_accounts,
    }
    document = {
        "schema_version": "byq-workspace-assets-v2",
        "manifest_algorithm": "byq-semantic-json-v1",
        "exported_at": _now(),
        "owner_principal": principal.subject,
        "assets": assets,
    }
    workspace = _session_workspace(request)
    if workspace is not None:
        document["source_workspace"] = workspace
    return {**document, "manifest_sha256": _semantic_json_digest(document)}


@router.post("/settings/assets/import")
def product_assets_import(request: Request, payload: dict[str, object]) -> dict[str, object]:
    principal = _product_principal(request)
    if not isinstance(payload, dict) or payload.get("schema_version") != "byq-workspace-assets-v2":
        raise ProductError(422, "product_asset_bundle_invalid", "asset bundle is invalid")
    manifest_digest = payload.get("manifest_sha256")
    unsigned = {key: value for key, value in payload.items() if key != "manifest_sha256"}
    algorithm = payload.get("manifest_algorithm")
    expected_digest = (
        _semantic_json_digest(unsigned)
        if algorithm == "byq-semantic-json-v1"
        else _canonical_digest(unsigned)
    )
    if not isinstance(manifest_digest, str) or manifest_digest != expected_digest:
        raise ProductError(422, "product_asset_bundle_invalid", "asset bundle manifest digest does not match")
    assets = payload.get("assets")
    if not isinstance(assets, dict):
        raise ProductError(422, "product_asset_bundle_invalid", "asset bundle is invalid")
    _reject_secret_fields(assets)

    headers = _trusted_agent_headers(request)
    imported_pools = 0
    imported_accounts = 0
    imported_strategies = 0
    imported_backtests = 0
    errors: list[dict[str, str]] = []
    # Deterministic per (owner, bundle) so a retried identical import reuses the
    # original keys and reconciles to the original objects instead of duplicating.
    import_nonce = hashlib.sha256(f"{principal.subject}|{manifest_digest}".encode()).hexdigest()[:16]

    strategies = assets.get("strategies", [])
    backtests = assets.get("backtests", [])
    if not isinstance(strategies, list):
        strategies = []
    if not isinstance(backtests, list):
        backtests = []

    if strategies or backtests:
        task = _backend_request(
            "POST",
            "/v1/research/tasks",
            {
                "owner_principal": principal.subject,
                "title": "Imported workspace assets",
                "objective": "Validated re-import from a portable BYQ workspace bundle",
                "trace_id": f"product-import-{import_nonce}",
                "idempotency_key": f"workspace-import-{import_nonce}",
            },
            headers=headers,
        )
        task_id = task.get("task_id")
        if not isinstance(task_id, str):
            raise ProductError(502, "backend_invalid_response", "backend returned an invalid import task")

        for index, value in enumerate(strategies):
            try:
                portable = _validated_portable(value, "strategy_version")
                exported = portable.get("export")
                if not isinstance(exported, dict) or not isinstance(exported.get("snapshot"), dict):
                    raise ValueError("strategy_version export is invalid")
                draft = _backend_request(
                    "POST",
                    "/v1/research/strategies/validate",
                    {
                        "task_id": task_id,
                        "experiment_id": None,
                        "strategy": exported["snapshot"],
                        "trace_id": f"product-import-{import_nonce}",
                        "idempotency_key": f"import-strategy-draft-{import_nonce}-{index}",
                    },
                    headers=headers,
                )
                artifact = draft.get("artifact")
                draft_id = artifact.get("artifact_id") if isinstance(artifact, dict) else None
                if not isinstance(draft_id, str):
                    raise ValueError("strategy validation returned no draft artifact")
                rebuilt = _backend_request(
                    "POST",
                    "/v1/research/strategies/versions",
                    {
                        "task_id": task_id,
                        "experiment_id": None,
                        "draft_artifact_id": draft_id,
                        "trace_id": f"product-import-{import_nonce}",
                        "idempotency_key": f"import-strategy-version-{import_nonce}-{index}",
                    },
                    headers=headers,
                )
                rebuilt_version = rebuilt.get("strategy_version")
                if (
                    not isinstance(rebuilt_version, dict)
                    or rebuilt_version.get("version_id") != exported.get("version_id")
                ):
                    raise ValueError("rebuilt strategy identity does not match the portable export")
                imported_strategies += 1
            except (ProductError, ValueError) as exc:
                errors.append({"kind": "strategy_version", "message": str(exc)})

        for index, value in enumerate(backtests):
            try:
                portable = _validated_portable(value, "backtest_archive")
                _backend_request(
                    "POST",
                    "/v1/research/artifacts",
                    {
                        "task_id": task_id,
                        "experiment_id": None,
                        "kind": "backtest_archive",
                        "content": {
                            "schema_version": "byq-backtest-archive-v1",
                            "archive": portable,
                            "imported_at": _now(),
                        },
                        "lineage": [],
                        "trace_id": f"product-import-{import_nonce}",
                        "idempotency_key": f"import-backtest-{import_nonce}-{index}",
                    },
                    headers=headers,
                )
                imported_backtests += 1
            except (ProductError, ValueError) as exc:
                errors.append({"kind": "backtest_archive", "message": str(exc)})

    pools = assets.get("pools", [])
    if not isinstance(pools, list):
        pools = []
    for index, pool in enumerate(pools):
        try:
            clean_pool = _clean_pool(pool)
            source_name = clean_pool.get("name")
            if not isinstance(source_name, str) or not source_name.strip():
                raise ValueError("pool asset has no name")
            suffix = f" · 导入-{import_nonce[:6]}-{index + 1}"
            clean_pool["name"] = f"{source_name[:128 - len(suffix)]}{suffix}"
            pool_type = clean_pool.get("pool_type", "custom")
            if pool_type in {"index", "dynamic"}:
                portable = clean_pool.get("portable_producer")
                if not isinstance(portable, dict) or portable.get("producer_kind") != pool_type:
                    raise ValueError("producer pool asset has no valid portable definition")
                _backend_request("POST", "/v1/paper/producer-imports", {
                    "name": clean_pool["name"], "description": clean_pool.get("description"),
                    "producer_kind": pool_type, "definition": portable.get("definition"),
                    "idempotency_key": f"import-producer-{import_nonce}-{index}",
                }, headers=headers)
            else:
                custom = {key: value for key, value in clean_pool.items() if key != "portable_producer"}
                _backend_request("POST", "/v1/paper/pools", {**custom, "idempotency_key": f"import-pool-{import_nonce}-{index}"}, headers=headers)
            imported_pools += 1
        except (ProductError, ValueError) as exc:
            errors.append({"kind": "pool", "message": str(exc)})

    accounts = assets.get("paper_accounts", [])
    if not isinstance(accounts, list):
        accounts = []
    for index, account in enumerate(accounts):
        try:
            if not isinstance(account, dict):
                raise ValueError("paper account bundle must be an object")
            _backend_request("POST", "/v1/paper/accounts/import", {
                "bundle": account,
                "idempotency_key": f"import-account-{import_nonce}-{index}",
            }, headers=headers)
            imported_accounts += 1
        except (ProductError, ValueError) as exc:
            errors.append({"kind": "paper_account", "message": str(exc)})

    result: dict[str, object] = {
        "imported": {
            "strategies": imported_strategies,
            "backtests": imported_backtests,
            "pools": imported_pools,
            "paper_accounts": imported_accounts,
        },
        "source_owner_reused": False,
        "identity_policy": "new-owner-scoped-identities",
        "errors": errors,
    }
    workspace = _session_workspace(request)
    if workspace is not None:
        result["destination_workspace"] = workspace
    return result


@router.post("/paper/accounts", status_code=201)
def product_paper_account_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/paper/accounts",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/receipts")
def product_paper_receipt(request: Request, operation: str, idempotency_key: str, account_id: str | None = None):
    _product_principal(request)
    params = {"operation":operation,"idempotency_key":idempotency_key}
    if account_id is not None:
        params["account_id"] = account_id
    return _backend_request("GET", "/v1/paper/receipts?"+urlencode(params),headers=_trusted_agent_headers(request))


@router.get("/paper/accounts/{account_id}")
def product_paper_account_get(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/accounts/{account_id}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts")
def product_paper_accounts(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", "/v1/paper/accounts", headers=_trusted_agent_headers(request))


@router.delete("/paper/accounts/{account_id}")
def product_paper_account_delete(
    account_id: str, request: Request, payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "DELETE",
        f"/v1/paper/accounts/{account_id}",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.post("/paper/pools", status_code=201)
def product_stock_pool_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/paper/pools",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/index-pools/catalog")
def product_index_pool_catalog(request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/paper/index-pools/catalog?limit={limit}&offset={offset}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/paper/index-pools", status_code=202)
def product_index_pool_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST", "/v1/paper/index-pools", payload, headers=_trusted_agent_headers(request),
    )


@router.post("/paper/dynamic-pools/preview")
def product_dynamic_pool_preview(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST", "/v1/paper/dynamic-pools/preview", payload, headers=_trusted_agent_headers(request),
    )


@router.post("/paper/dynamic-pools", status_code=202)
def product_dynamic_pool_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST", "/v1/paper/dynamic-pools", payload, headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools/{pool_id}/producer")
def product_stock_pool_producer(pool_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/paper/pools/{pool_id}/producer", headers=_trusted_agent_headers(request),
    )


@router.put("/paper/pools/{pool_id}/producer")
def product_stock_pool_producer_update(
    pool_id: str, request: Request, payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "PUT", f"/v1/paper/pools/{pool_id}/producer", payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools/{pool_id}/materializations")
def product_stock_pool_materializations(
    pool_id: str, request: Request, limit: int = 50, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/paper/pools/{pool_id}/materializations?limit={limit}&offset={offset}",
        headers=_trusted_agent_headers(request),
    )


@router.post("/paper/pools/{pool_id}/materializations", status_code=202)
def product_stock_pool_materialization_create(
    pool_id: str, request: Request, payload: dict[str, object],
) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST", f"/v1/paper/pools/{pool_id}/materializations", payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools/reconcile")
def product_pool_creation_reconcile(request: Request, kind: str, idempotency_key: str):
    _product_principal(request)
    return _backend_request("GET", "/v1/paper/pools/reconcile?" + urlencode({"kind":kind, "idempotency_key":idempotency_key}),
        headers=_trusted_agent_headers(request))


@router.get("/paper/pools/{pool_id}")
def product_stock_pool_get(pool_id: str, request: Request, include_members: bool = True) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/pools/{pool_id}?include_members={'true' if include_members else 'false'}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools/{pool_id}/members")
def product_stock_pool_members(
    pool_id: str, request: Request, query: str = "", limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"query": query, "limit": limit, "offset": offset})
    return _backend_request(
        "GET", f"/v1/paper/pools/{pool_id}/members?{params}", headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools")
def product_stock_pools(request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools?limit={limit}&offset={offset}", headers=_trusted_agent_headers(request))


@router.get("/paper/pools/{pool_id}/readiness")
def product_stock_pool_readiness(pool_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools/{pool_id}/readiness", headers=_trusted_agent_headers(request))


@router.patch("/paper/pools/{pool_id}/metadata")
def product_stock_pool_metadata(pool_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PATCH", f"/v1/paper/pools/{pool_id}/metadata", payload, headers=_trusted_agent_headers(request))


@router.put("/paper/pools/{pool_id}/snapshot")
def product_stock_pool_snapshot_replace(pool_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PUT", f"/v1/paper/pools/{pool_id}/snapshot", payload, headers=_trusted_agent_headers(request))


@router.get("/paper/pools/{pool_id}/snapshots")
def product_stock_pool_snapshots(pool_id: str, request: Request, limit: int = 50, offset: int = 0) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools/{pool_id}/snapshots?limit={limit}&offset={offset}", headers=_trusted_agent_headers(request))


@router.get("/paper/pools/{pool_id}/snapshot-diff")
def product_stock_pool_snapshot_diff(
    pool_id: str, request: Request, from_snapshot_id: str, to_snapshot_id: str,
) -> dict[str, object]:
    _product_principal(request)
    query = urlencode({"from_snapshot_id": from_snapshot_id, "to_snapshot_id": to_snapshot_id})
    return _backend_request(
        "GET", f"/v1/paper/pools/{pool_id}/snapshot-diff?{query}", headers=_trusted_agent_headers(request),
    )


@router.get("/paper/pools/{pool_id}/snapshots/{snapshot_id}")
def product_stock_pool_snapshot_get(pool_id: str, snapshot_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools/{pool_id}/snapshots/{snapshot_id}", headers=_trusted_agent_headers(request))


@router.get("/paper/pools/{pool_id}/as-of/{trade_date}")
def product_stock_pool_as_of(pool_id: str, trade_date: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools/{pool_id}/as-of/{trade_date}", headers=_trusted_agent_headers(request))


@router.patch("/paper/pools/{pool_id}/lifecycle")
def product_stock_pool_lifecycle(pool_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PATCH", f"/v1/paper/pools/{pool_id}/lifecycle", payload, headers=_trusted_agent_headers(request))


@router.delete("/paper/pools/{pool_id}")
def product_stock_pool_delete(pool_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    headers = _trusted_agent_headers(request)
    headers["x-idempotency-key"] = request.headers.get("x-idempotency-key") or f"delete-{pool_id}"
    return _backend_request("DELETE", f"/v1/paper/pools/{pool_id}", headers=headers)


@router.get("/paper/pools/{pool_id}/references")
def product_stock_pool_references(pool_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/pools/{pool_id}/references", headers=_trusted_agent_headers(request))


@router.post("/paper/orders", status_code=201)
def product_paper_order_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "POST",
        "/v1/paper/orders",
        payload,
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/orders")
def product_paper_orders(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/accounts/{account_id}/orders",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/orders/{order_id}")
def product_paper_order_get(account_id: str, order_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET", f"/v1/paper/accounts/{account_id}/orders/{order_id}",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/positions")
def product_paper_positions(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/accounts/{account_id}/positions",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/fills")
def product_paper_fills(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/accounts/{account_id}/fills",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/ledger")
def product_paper_ledger(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request(
        "GET",
        f"/v1/paper/accounts/{account_id}/ledger",
        headers=_trusted_agent_headers(request),
    )


@router.get("/paper/accounts/{account_id}/snapshots")
def product_paper_snapshots(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/accounts/{account_id}/snapshots", headers=_trusted_agent_headers(request))


@router.post("/paper/accounts/{account_id}/settlements", status_code=201)
def product_paper_settlement(account_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", f"/v1/paper/accounts/{account_id}/settlements", payload, headers=_trusted_agent_headers(request))


@router.get("/paper/accounts/{account_id}/controls")
def product_paper_controls(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/accounts/{account_id}/controls", headers=_trusted_agent_headers(request))


@router.put("/paper/accounts/{account_id}/controls")
def product_paper_controls_update(account_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PUT", f"/v1/paper/accounts/{account_id}/controls", payload, headers=_trusted_agent_headers(request))


@router.put("/paper/accounts/{account_id}/binding")
def product_paper_binding_update(account_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PUT", f"/v1/paper/accounts/{account_id}/binding", payload, headers=_trusted_agent_headers(request))


@router.get("/paper/accounts/{account_id}/export")
def product_paper_export(account_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/paper/accounts/{account_id}/export", headers=_trusted_agent_headers(request))


@router.post("/paper/accounts/import", status_code=201)
def product_paper_import(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", "/v1/paper/accounts/import", payload, headers=_trusted_agent_headers(request))


@router.get("/feedback/options")
def product_feedback_options(request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", "/v1/feedback/options", headers=_feedback_headers(request))


@router.get("/feedback/items")
def product_feedback_items(
    request: Request, status: str = "all", category: str = "all", query: str = "",
    limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"status": status, "category": category, "query": query, "limit": limit, "offset": offset})
    return _backend_request("GET", f"/v1/feedback/items?{params}", headers=_feedback_headers(request))


@router.post("/feedback/items", status_code=201)
def product_feedback_create(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", "/v1/feedback/items", payload, headers=_feedback_headers(request))


@router.get("/feedback/receipts")
def product_feedback_receipt(request: Request, operation: str, idempotency_key: str, feedback_id: str | None = None):
    params = {"operation":operation,"idempotency_key":idempotency_key}
    if feedback_id is not None:
        params["feedback_id"] = feedback_id
    return _backend_request("GET", "/v1/feedback/receipts?"+urlencode(params), headers=_feedback_headers(request))


@router.get("/feedback/items/{feedback_id}")
def product_feedback_get(feedback_id: str, request: Request) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("GET", f"/v1/feedback/items/{feedback_id}", headers=_feedback_headers(request))


@router.put("/feedback/items/{feedback_id}")
def product_feedback_update(feedback_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("PUT", f"/v1/feedback/items/{feedback_id}", payload, headers=_feedback_headers(request))


@router.get("/feedback/items/{feedback_id}/revisions")
def product_feedback_revisions(
    feedback_id: str, request: Request, limit: int = 20, offset: int = 0,
) -> dict[str, object]:
    _product_principal(request)
    params = urlencode({"limit": limit, "offset": offset})
    return _backend_request("GET", f"/v1/feedback/items/{feedback_id}/revisions?{params}", headers=_feedback_headers(request))


@router.post("/feedback/items/{feedback_id}/preview")
def product_feedback_preview(feedback_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", f"/v1/feedback/items/{feedback_id}/preview", payload, headers=_feedback_headers(request))


@router.post("/feedback/items/{feedback_id}/submit")
def product_feedback_submit(feedback_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", f"/v1/feedback/items/{feedback_id}/submit", payload, headers=_feedback_headers(request))


@router.post("/feedback/items/{feedback_id}/withdraw")
def product_feedback_withdraw(feedback_id: str, request: Request, payload: dict[str, object]) -> dict[str, object]:
    _product_principal(request)
    return _backend_request("POST", f"/v1/feedback/items/{feedback_id}/withdraw", payload, headers=_feedback_headers(request))


@router.get("/operations/status")
def product_operations_status(request: Request) -> dict[str, object]:
    user = resolve_user(request)
    if user.get("role") != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    actor = str(user.get("username") or user.get("user_id") or "admin")
    backend = _backend_request(
        "GET",
        "/v1/operations/overview",
        headers={"x-byq-actor-role": "admin", "x-byq-actor-principal": actor},
    )
    runtime = _runtime_operations()
    return {
        "schema_version": "operations.v1",
        "services": {
            "gateway": "ready",
            "backend": str((backend.get("database") or {}).get("status", "unknown"))
                if isinstance(backend.get("database"), dict) else "unknown",
            "runtime_adapter": str((runtime.get("runtime") or {}).get("status", "unknown"))
                if isinstance(runtime.get("runtime"), dict) else "unknown",
        },
        **backend,
        "runtime": runtime,
        "observability": {
            "workflow_trace": "normalized",
            "audit": "append_only",
            "raw_dsh_events": False,
        },
    }


@router.put("/operations/budget")
def product_operations_budget_update(
    request: Request,
    payload: dict[str, object],
) -> dict[str, object]:
    user = resolve_user(request)
    if user.get("role") != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    actor = str(user.get("username") or user.get("user_id") or "admin")
    return _backend_request(
        "PUT",
        "/v1/operations/budget",
        payload,
        headers={"x-byq-actor-role": "admin", "x-byq-actor-principal": actor},
    )


def _plugin_admin(request: Request) -> tuple[str, dict[str, str]]:
    user = resolve_user(request)
    if user.get("role") != "admin":
        raise ProductError(403, "product_forbidden", "admin role required")
    actor = str(user.get("username") or user.get("user_id") or "admin")
    return actor, {"x-byq-actor-role": "admin", "x-byq-actor-principal": actor}


def _decorate_plugin_center(body: dict[str, object], runtime: dict[str, object]) -> dict[str, object]:
    runtime_state = runtime.get("runtime") if isinstance(runtime.get("runtime"), dict) else {}
    assert isinstance(runtime_state, dict)
    active_ids = runtime_state.get("enabled_plugin_ids")
    active_ids = active_ids if isinstance(active_ids, list) else []
    active_hash = runtime_state.get("composition_hash")
    active_profile = runtime_state.get("plugin_profile")
    runtime_ready = runtime_state.get("status") == "ready"
    plugins = body.get("plugins")
    if isinstance(plugins, list):
        for plugin in plugins:
            if not isinstance(plugin, dict):
                continue
            plugin["active"] = runtime_ready and plugin.get("id") in active_ids
            if plugin.get("credential_required") is True:
                plugin["credential_configured"] = runtime_state.get("model_credentials") == "configured"
    policy = body.get("policy") if isinstance(body.get("policy"), dict) else {}
    desired_ids = policy.get("enabled_plugin_ids") if isinstance(policy, dict) else []
    requests = body.get("requests") if isinstance(body.get("requests"), list) else []
    policy_requests = [item for item in requests if isinstance(item, dict) and item.get("request_kind") != "qualify"]
    deployment_pending = any(
        isinstance(item, dict)
        and item.get("request_kind") != "qualify"
        and item.get("deployment_state") not in {"active", "rolled_back", "not_applicable"}
        for item in requests
    )
    latest_policy_request = policy_requests[0] if policy_requests else None
    deployed_identity_matches = (
        latest_policy_request is None
        or (
            latest_policy_request.get("deployment_state") == "active"
            and latest_policy_request.get("target_composition_hash") == active_hash
        )
    )
    release_id = runtime_state.get("release_id")
    if (runtime_state.get("release_identity") != "matched"
            or release_id != "dsh-v0.3.0-rc.4"):
        release_id = None
    body["runtime"] = {
        "status": runtime_state.get("status", "unavailable"),
        "release_id": release_id,
        "sdk": runtime_state.get("sdk"),
        "runtime_bin": runtime_state.get("runtime_bin"),
        "active_profile": active_profile,
        "active_composition_hash": active_hash,
        "active_plugin_ids": active_ids,
        "desired_matches_active_plugins": (
            runtime_ready and not deployment_pending and deployed_identity_matches
            and sorted(active_ids) == sorted(desired_ids or [])
        ),
    }
    body["projection_status"] = "ready" if runtime_ready else "partial"
    return body


@router.get("/plugins")
def product_plugin_center(request: Request) -> dict[str, object]:
    _actor, headers = _plugin_admin(request)
    body = _backend_request("GET", "/v1/plugin-center", headers=headers)
    return _decorate_plugin_center(body, _runtime_operations())


@router.get("/plugins/{plugin_id}")
def product_plugin_detail(plugin_id: str, request: Request) -> dict[str, object]:
    _actor, headers = _plugin_admin(request)
    detail = _backend_request("GET", f"/v1/plugin-center/plugins/{plugin_id}", headers=headers)
    projection = {"plugins": [detail.get("plugin")], "policy": {}, **detail}
    return _decorate_plugin_center(projection, _runtime_operations())


@router.post("/plugins/changes", status_code=202)
def product_plugin_change(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _actor, headers = _plugin_admin(request)
    return _backend_request("POST", "/v1/plugin-center/changes", payload, headers=headers)


@router.post("/plugins/qualifications", status_code=202)
def product_plugin_qualification(request: Request, payload: dict[str, object]) -> dict[str, object]:
    _actor, headers = _plugin_admin(request)
    return _backend_request("POST", "/v1/plugin-center/qualifications", payload, headers=headers)
