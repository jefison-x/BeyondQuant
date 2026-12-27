from __future__ import annotations

import json
from threading import Barrier
from types import SimpleNamespace

import pytest
import httpx

from fastapi.testclient import TestClient

from app import main
from app import product_api
from app import user_session
from packages.contracts.agent_execution_options import default_agent_execution_options


def test_training_approval_projection_preserves_only_matching_trusted_preview() -> None:
    watch_id = "mlwatch_" + "a" * 32
    preview = {
        "schema_version": "ml-training-submission-preview.v1", "watch_id": watch_id,
        "state": "prepared", "task_id": "task_exact", "experiment_id": None,
        "ml_strategy_artifact_id": "artifact_exact", "stock_pool_snapshot_id": "snapshot_exact",
        "idempotency_key": "exact-key", "private": "must-not-leak",
    }
    approval = {"approval_id": "agent_approval_" + "b" * 32,
                "action": "byq_ml_training_create", "resource_id": watch_id,
                "resource_preview": preview}
    projected = product_api._product_approval_projection(None, approval)
    assert projected["resource_preview"]["idempotency_key"] == "exact-key"
    assert "private" not in projected["resource_preview"]
    assert "resource_preview" not in product_api._product_approval_projection(
        None, {**approval, "resource_id": "mlwatch_" + "c" * 32})


def test_training_approval_decision_requires_trusted_prepared_preview(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "_product_principal", lambda request: object())
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: {})
    calls: list[str] = []

    def backend(method, path, *args, **kwargs):
        calls.append(method)
        return {"approval": {"action": "byq_ml_training_create", "status": "pending",
                             "resource_id": "mlwatch_" + "a" * 32,
                             "resource_preview": None}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    with pytest.raises(product_api.ProductError) as caught:
        product_api.product_approval_decision("agent_approval_exact", None, {"decision": "approved"})
    assert caught.value.status_code == 409
    assert calls == ["GET"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("failure", ["timeout", "server", "json", "shape"])
def test_mutation_transport_or_receipt_failure_remains_unknown(monkeypatch, method, failure):
    def transport(*args, **kwargs):
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic secret must not be exposed")
        return httpx.Response(503 if failure == "server" else 202,
                              text="invalid" if failure == "json" else "[]",
                              request=httpx.Request(method, "http://backend/test"))
    monkeypatch.setattr(product_api.httpx, "request", transport)
    with pytest.raises(product_api.ProductError) as caught:
        product_api._backend_request(method, "/synthetic", {"idempotency_key": "stable"})
    assert caught.value.code == "operation_outcome_unknown"
    assert "synthetic secret" not in str(caught.value)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_explicit_domain_rejection_is_not_unknown(monkeypatch, method):
    monkeypatch.setattr(product_api.httpx, "request", lambda *args, **kwargs:
                        httpx.Response(409, json={"detail": "conflict"},
                                       request=httpx.Request(method, "http://backend/test")))
    with pytest.raises(product_api.ProductError) as caught:
        product_api._backend_request(method, "/synthetic")
    assert caught.value.code == "product_domain_rejected"
    assert caught.value.status_code == 409


def test_malformed_read_response_is_closed_error(monkeypatch):
    response = httpx.Response(200, text="truncated", request=httpx.Request("GET", "http://backend/test"))
    monkeypatch.setattr(product_api.httpx, "request", lambda *args, **kwargs: response)
    monkeypatch.setattr(product_api.httpx, "get", lambda *args, **kwargs: response)
    for read in (lambda: product_api._backend_request("GET", "/synthetic"),
                 lambda: product_api._backend_get("/synthetic")):
        with pytest.raises(product_api.ProductError) as caught:
            read()
        assert caught.value.code == "backend_invalid_response"


def test_product_api_uses_error_envelope_and_auth_boundary(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    client = TestClient(main.app)

    missing = client.get("/api/product/health")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "product_authentication_required"

    healthy = client.get(
        "/api/product/health",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert healthy.status_code == 200
    assert healthy.json()["status"] == "ok"


def test_user_agent_settings_use_durable_user_identity_without_workspace_scope(monkeypatch):
    calls = []
    user = {"user_id": "user_" + "a" * 32, "username": "ordinary-user", "role": "user"}
    gateway_token = "g" * 48
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", gateway_token)
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "p" * 48)
    monkeypatch.setenv("BYQ_RUNTIME_AUTHORITY_TOKEN", "r" * 48)
    monkeypatch.setattr(product_api, "resolve_user", lambda _request: user)

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append((method, path, payload, headers))
        options = default_agent_execution_options()
        revision = 0
        if method == "PUT":
            options.update(payload["options"])
            revision = 1
        return {"schema_version": "agent-execution-options.v1", "scope": "user",
                "owner_principal": "ordinary-user", "revision": revision,
                "options": options, "updated_at": None}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    path = "/api/product/settings/agent-execution-options"
    assert client.get(path).status_code == 401
    assert calls == []

    client.cookies.set(product_api.SESSION_COOKIE, "opaque-user-session")
    read = client.get(path)
    assert read.status_code == 200
    assert read.json()["scope"] == "user"
    assert "conversation_id" not in read.json() and "workspace_id" not in read.json()
    assert calls == [("GET", "/v1/users/agent-execution-options", None,
                      {"authorization": f"Bearer {gateway_token}",
                       "x-byq-owner-user-id": user["user_id"]})]
    assert client.get("/api/product/agent/conversations/conversation_exact/execution-options").status_code == 404
    assert len(calls) == 1

    payload = {"schema_version": "agent-execution-options.v1", "expected_revision": 0,
               "options": {"auto_continue": False, "max_tool_calls": 4}}
    cross_site = client.put(path, json=payload, headers={"sec-fetch-site": "cross-site"})
    assert cross_site.status_code == 403
    assert len(calls) == 1
    changed = client.put(path, json=payload, headers={"sec-fetch-site": "same-origin"})
    assert changed.status_code == 200
    assert changed.json()["revision"] == 1
    assert calls[-1] == ("PUT", "/v1/users/agent-execution-options", payload, {
        "authorization": f"Bearer {gateway_token}",
        "x-byq-owner-user-id": user["user_id"],
        "x-byq-actor-principal": "ordinary-user",
        "x-byq-product-human-actor": "true",
    })
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "r" * 48)
    assert client.get(path).status_code == 503
    assert len(calls) == 2


def test_typed_approval_writes_require_browser_confirmation_and_reject_cross_site(monkeypatch):
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: {"x-byq-owner-principal": "human"})
    missing_cookie = SimpleNamespace(cookies={}, headers={"x-byq-product-approval-confirmation": "v1"})
    with pytest.raises(product_api.ProductError) as caught:
        product_api._product_approval_request_headers(missing_cookie)
    assert caught.value.status_code == 401

    cookie = {user_session.SESSION_COOKIE: "session"}
    missing_confirmation = SimpleNamespace(cookies=cookie, headers={})
    with pytest.raises(product_api.ProductError) as caught:
        product_api._product_approval_request_headers(missing_confirmation)
    assert caught.value.status_code == 403

    cross_site = SimpleNamespace(cookies=cookie, headers={
        "x-byq-product-approval-confirmation": "v1", "sec-fetch-site": "Cross-Site"})
    with pytest.raises(product_api.ProductError) as caught:
        product_api._product_approval_request_headers(cross_site)
    assert caught.value.status_code == 403

    accepted = SimpleNamespace(cookies=cookie, headers={"x-byq-product-approval-confirmation": "v1"})
    assert product_api._product_approval_request_headers(accepted) == {"x-byq-owner-principal": "human"}


def test_product_approval_reconcile_is_explicit_post_and_forwards_confirmation(monkeypatch):
    request_id = "approval_request_" + "a" * 32
    request = SimpleNamespace(
        cookies={user_session.SESSION_COOKIE: "browser-session"},
        headers={"x-byq-product-approval-confirmation": "v1"},
    )
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: {
        "x-byq-owner-principal": "human", "x-byq-workspace-id": "workspace-exact"})
    calls = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append((method, path, payload, headers))
        return {"schema_version": "byq-product-approval-request.v1", "request": {
            "request_id": request_id, "status": "needs_attention"}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = product_api.product_approval_request_reconcile(request_id, request)
    assert response["request"]["status"] == "needs_attention"
    assert calls == [("POST", f"/v1/product/research/approval-requests/{request_id}/reconcile", None,
                     {"x-byq-owner-principal": "human", "x-byq-workspace-id": "workspace-exact"})]


def test_approval_request_exact_get_route_precedes_generic_research(monkeypatch) -> None:
    request_id = "approval_request_" + "a" * 32
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    trusted = {"x-byq-owner-principal": "product-user", "x-byq-workspace-id": "workspace-exact"}
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: trusted)
    calls = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append((method, path, headers))
        return {"schema_version": "byq-product-approval-request.v1", "request": {"request_id": request_id}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    path = f"/api/product/research/approval-requests/{request_id}"
    denied = client.get(path)
    assert denied.status_code == 401
    assert calls == []

    headers = {"Authorization": "Bearer product-test-token"}
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.json()["request"]["request_id"] == request_id
    assert calls == [("GET", f"/v1/product/research/approval-requests/{request_id}", trusted)]
    unsupported = client.get("/api/product/research/unsupported/id", headers=headers)
    assert unsupported.status_code == 404
    assert calls == [("GET", f"/v1/product/research/approval-requests/{request_id}", trusted)]


def test_product_artifact_reference_passes_the_bounded_backend_projection(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    artifact_id = "artifact_0123456789abcdef0123456789abcdef"
    projection = {
        "artifact_id": artifact_id,
        "workspace_id": "workspace_0123456789abcdef0123456789abcdef",
        "type": "backtest_result",
        "ref": {"kind": "artifact", "id": artifact_id},
        "metadata": {"title": "Backtest result"},
        "owner_principal": "product-user",
        "validation": {"status": "validated", "content_sha256": "a" * 64},
        "lineage": [{"kind": "research_task", "id": "task_0123456789abcdef0123456789abcdef"}],
        "created_at": "2026-09-29T01:02:03+00:00",
    }
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "headers": headers})
        return projection

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    response = client.get(
        f"/api/product/research/artifacts/{artifact_id}/reference",
        headers={"Authorization": "Bearer product-test-token"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == projection
    assert "content" not in response.json()
    assert "result_reference" not in response.json()
    assert len(calls) == 1
    assert calls[0]["method"] == "GET"
    assert calls[0]["path"] == f"/v1/research/artifacts/{artifact_id}/reference"
    forwarded_headers = calls[0]["headers"]
    assert isinstance(forwarded_headers, dict)
    assert forwarded_headers["x-byq-owner-principal"] == "product-user"


def test_feedback_product_api_is_same_origin_paged_and_forwards_only_coarse_client_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "payload": payload, "headers": headers})
        if path == "/v1/feedback/options":
            return {"schema_version": "product-feedback-options.v1", "central_hub": {"configured": True}}
        if path.startswith("/v1/feedback/items?"):
            return {"schema_version": "product-feedback-catalog.v1", "items": [], "total": 0,
                    "limit": 12, "offset": 24, "has_more": False}
        return {"feedback": {"feedback_id": "feedback_" + "a" * 32, "status": "draft"}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    browser = TestClient(main.app)
    headers = {
        "Authorization": "Bearer product-test-token",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit Chrome/125.0 Safari/537.36 raw-fingerprint",
    }
    options = browser.get("/api/product/feedback/options", headers=headers)
    assert options.status_code == 200
    assert "publisher" not in options.json() and options.json()["central_hub"]["configured"] is True
    page = browser.get("/api/product/feedback/items?status=all&category=bug&query=slow&limit=12&offset=24", headers=headers)
    assert page.status_code == 200
    created = browser.post("/api/product/feedback/items", headers=headers, json={"schema_version": "product-feedback.v1"})
    assert created.status_code == 201
    assert calls[1]["path"] == "/v1/feedback/items?status=all&category=bug&query=slow&limit=12&offset=24"
    for call in calls:
        forwarded = call["headers"]
        assert forwarded["x-byq-feedback-browser-family"] == "chrome"
        assert forwarded["x-byq-feedback-os-family"] == "linux"
        assert "user-agent" not in forwarded


def test_feedback_local_moderation_and_publisher_routes_are_removed(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "payload": payload, "headers": headers})
        return {}

    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "_backend_request", backend)
    browser = TestClient(main.app)
    headers = {"Authorization": "Bearer product-test-token"}
    requests = (
        ("GET", "/api/product/feedback/moderation/items"),
        ("POST", "/api/product/feedback/moderation/items/feedback_" + "a" * 32 + "/triage"),
        ("GET", "/api/product/feedback/moderation/receipts?feedback_id=feedback_" + "a" * 32 + "&action=triage&idempotency_key=old"),
        ("GET", "/api/product/feedback/moderation/publisher-status"),
    )
    for method, path in requests:
        response = browser.request(method, path, headers=headers, json={} if method == "POST" else None)
        assert response.status_code == 404
    assert calls == []


def test_ml_workspace_projects_safe_artifacts_and_owner_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    calls: list[tuple[str, dict[str, str]]] = []
    concurrent_reads = Barrier(2)
    def backend(_method, path, payload=None, *, headers=None):
        calls.append((path, headers))
        concurrent_reads.wait(timeout=1)
        if path == "/v1/research/ml/workspace":
            return {
                "tasks": [], "pools": [], "training_runs": [], "prediction_runs": [],
                "artifacts": [{"artifact_id": "artifact_model", "task_id": "task_1", "kind": "ml_model", "status": "validated", "content": {"best_iteration": 7, "object_reference": "/secret/model.txt", "rows": [{"features": {"leak": 1}}]}}, {"artifact_id": "artifact_features", "kind": "ml_feature_snapshot", "content": {"rows": [{"secret": 1}]}}],
            }
        return {"backtests": []}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).get("/api/product/ml/workspace", headers={"Authorization": "Bearer product-test-token"})
    assert response.status_code == 200
    assert response.json()["artifacts"][0]["content"] == {"best_iteration": 7}
    assert "object_reference" not in response.text
    assert "ml_feature_snapshot" not in response.text
    assert {path for path, _ in calls} == {
        "/v1/research/ml/workspace",
        "/v1/research/backtests/catalog?limit=100&offset=0",
    }
    assert all(headers["x-byq-owner-principal"] == "product-user" for _, headers in calls)


def test_ml_commands_reject_browser_identity_fields_and_generate_them_server_side(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    captured: dict[str, object] = {}
    def backend(method, path, payload=None, *, headers=None):
        captured.update(method=method, path=path, payload=payload, headers=headers)
        return {"artifact": {"artifact_id": "artifact_ml"}}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer product-test-token"}
    bad = client.post("/api/product/ml/strategies/versions", headers=headers, json={"task_id": "task_1", "strategy": {}, "trace_id": "browser"})
    assert bad.status_code == 422
    good = client.post("/api/product/ml/strategies/versions", headers=headers, json={"task_id": "task_1", "strategy": {}})
    assert good.status_code == 201
    assert str(captured["payload"]["trace_id"]).startswith("product-ml-strategy-")
    assert captured["payload"]["trace_id"] == captured["payload"]["idempotency_key"]


def test_ml_training_reconciles_timeout_by_server_generated_idempotency_key(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "payload": payload, "params": params})
        if path == "/v1/research/ml/training-submissions":
            return {"receipt_watch": {"watch_id": "mlwatch_test", "state": "awaiting_receipt", "registration_created": True}}
        if method == "POST":
            raise product_api.ProductError(503, "backend_unavailable", "backend is unavailable")
        assert path == "/v1/research/ml/training-runs/reconcile"
        assert params == {"idempotency_key": calls[0]["payload"]["idempotency_key"]}
        return {"training_run": {"training_run_id": "mlrun_" + "a" * 32, "status": "waiting_for_data"}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).post(
        "/api/product/ml/training-runs",
        headers={"Authorization": "Bearer product-test-token"},
        json={
            "task_id": "task_1", "ml_strategy_artifact_id": "artifact_1",
            "stock_pool_snapshot_id": "snapshot_1",
        },
    )
    assert response.status_code == 202
    assert response.json()["reconciliation"] == {
        "status": "confirmed", "reason": "create_response_timeout",
    }
    assert [call["method"] for call in calls] == ["POST", "POST", "GET"]


def test_ml_training_reuses_browser_idempotency_key_and_waits_for_commit_race(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api.time, "sleep", lambda _delay: None)
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "payload": payload, "params": params})
        if path == "/v1/research/ml/training-submissions":
            return {"receipt_watch": {"watch_id": "mlwatch_test", "state": "awaiting_receipt", "registration_created": True}}
        if method == "POST":
            raise product_api.ProductError(503, "backend_unavailable", "backend is unavailable")
        if sum(call["method"] == "GET" for call in calls) < 3:
            raise product_api.ProductError(404, "product_domain_rejected", "not committed yet")
        return {"training_run": {"training_run_id": "mlrun_" + "b" * 32, "status": "queued"}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).post(
        "/api/product/ml/training-runs",
        headers={
            "Authorization": "Bearer product-test-token",
            "x-idempotency-key": "browser-training-12345678",
        },
        json={
            "task_id": "task_1", "ml_strategy_artifact_id": "artifact_1",
            "stock_pool_snapshot_id": "snapshot_1",
        },
    )
    assert response.status_code == 202
    assert calls[0]["payload"]["idempotency_key"] == (
        "product-ml-training-browser-training-12345678"
    )
    assert calls[0]["payload"]["trace_id"] == calls[0]["payload"]["idempotency_key"]
    assert [call["method"] for call in calls] == ["POST", "POST", "GET", "GET", "GET"]


def test_ml_training_rejects_invalid_browser_idempotency_key(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    response = TestClient(main.app).post(
        "/api/product/ml/training-runs",
        headers={"Authorization": "Bearer product-test-token", "x-idempotency-key": "bad key"},
        json={
            "task_id": "task_1", "ml_strategy_artifact_id": "artifact_1",
            "stock_pool_snapshot_id": "snapshot_1",
        },
    )
    assert response.status_code == 422


def test_ml_training_does_not_resubmit_an_existing_unconfirmed_watch(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls = []
    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append(path)
        assert path == "/v1/research/ml/training-submissions"
        return {"receipt_watch": {"watch_id": "mlwatch_test", "state": "awaiting_receipt", "registration_created": False}}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).post("/api/product/ml/training-runs",
        headers={"Authorization": "Bearer product-test-token", "x-idempotency-key": "original-key-123"},
        json={"task_id": "task_1", "ml_strategy_artifact_id": "artifact_1", "stock_pool_snapshot_id": "snapshot_1"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "operation_outcome_unknown"
    assert len(calls) == 1


def test_ml_receipt_watch_query_uses_the_original_browser_key_namespace(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    def backend(method, path, payload=None, *, headers=None, params=None):
        assert method == "GET" and path == "/v1/research/ml/training-submissions/reconcile"
        assert params == {"idempotency_key": "product-ml-training-original-key-123"}
        return {"receipt_watch": {"state": "needs_attention", "check_count": 8}}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).get("/api/product/ml/training-submissions/reconcile",
        headers={"Authorization": "Bearer product-test-token"}, params={"idempotency_key": "original-key-123"})
    assert response.status_code == 200
    assert response.json()["receipt_watch"]["state"] == "needs_attention"


def test_ml_prediction_rows_forwards_bounded_page_and_owner_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    captured: dict[str, object] = {}
    def backend(method, path, payload=None, *, headers=None):
        captured.update(method=method, path=path, headers=headers)
        return {"rows": [], "total": 0, "limit": 25, "offset": 50}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).get(
        "/api/product/ml/prediction-runs/run_1/rows?query=000001.SZ&limit=25&offset=50",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert captured["path"] == "/v1/research/ml/prediction-runs/run_1/rows?query=000001.SZ&limit=25&offset=50"
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_ml_dynamic_capabilities_paged_catalog_and_lazy_detail(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls: list[str] = []

    def backend(method, path, payload=None, *, headers=None):
        assert method == "GET"
        calls.append(path)
        assert headers["x-byq-owner-principal"] == "product-user"
        if path == "/v1/research/ml/capabilities":
            return {"registry": {"schema_version": "ml-capability-registry.v2", "components": []}}
        if path == "/v1/research/ml/options":
            return {"schema_version": "ml-options.v1", "tasks": [], "pools": []}
        if path.startswith("/v1/research/ml/studies?"):
            return {"schema_version": "ml-study-catalog.v1", "studies": [], "total": 0}
        assert path == "/v1/research/ml/studies/artifact_" + "a" * 32
        return {
            "study": {
                "artifact_id": "artifact_" + "a" * 32, "task_id": "task_1",
                "kind": "ml_strategy_version", "status": "validated",
                "content": {"schema_version": "ml-strategy-version.v2", "name": "状态专家", "python": "drop"},
            },
            "approval_artifact_id": None,
            "training_runs": {"runs": [], "total": 0},
            "prediction_runs": {"runs": [], "total": 0},
            "backtests": {"backtests": [], "total": 0},
            "artifacts": [
                {"artifact_id": "artifact_model", "task_id": "task_1", "kind": "ml_model_bundle",
                 "status": "validated", "content": {"schema_version": "ml-model-bundle.v1", "object_reference": "/secret"}},
                {"artifact_id": "artifact_prediction", "task_id": "task_1", "kind": "ml_prediction_snapshot",
                 "status": "validated", "content": {"schema_version": "ml-prediction-snapshot.v2", "rows": [{"score": 99}]}},
                {"artifact_id": "artifact_signal", "task_id": "task_1", "kind": "signal_snapshot",
                 "status": "validated", "content": {"schema_version": "signal-snapshot.v1", "signals": [{"target_weight": 1}], "universe": ["secret"]}},
            ],
        }

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer product-test-token"}
    assert client.get("/api/product/ml/capabilities", headers=headers).status_code == 200
    assert client.get("/api/product/ml/options", headers=headers).status_code == 200
    assert client.get(
        "/api/product/ml/studies?query=状态&status=active&limit=12&offset=24", headers=headers,
    ).status_code == 200
    detail = client.get("/api/product/ml/studies/artifact_" + "a" * 32, headers=headers)
    assert detail.status_code == 200
    assert detail.json()["study"]["content"] == {
        "schema_version": "ml-strategy-version.v2", "name": "状态专家",
    }
    assert detail.json()["artifacts"][0]["content"] == {"schema_version": "ml-model-bundle.v1"}
    assert detail.json()["artifacts"][1]["content"] == {"schema_version": "ml-prediction-snapshot.v2"}
    assert detail.json()["artifacts"][2]["content"] == {"schema_version": "signal-snapshot.v1"}
    assert all(term not in detail.text for term in ("object_reference", "python", "target_weight", "secret"))
    assert calls[2] == "/v1/research/ml/studies?query=%E7%8A%B6%E6%80%81&status=active&limit=12&offset=24"


def test_ml_study_delete_forwards_only_trusted_product_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    captured: dict[str, object] = {}

    def backend(method, path, payload=None, *, headers=None):
        captured.update(method=method, path=path, payload=payload, headers=headers)
        return {
            "schema_version": "ml-study-delete.v1",
            "study": {"artifact_id": "artifact_" + "a" * 32, "status": "superseded"},
            "invalidated_approval_ids": [],
        }

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).delete(
        "/api/product/ml/studies/artifact_" + "a" * 32,
        headers={"Authorization": "Bearer product-test-token", "x-byq-owner-principal": "spoofed"},
    )
    assert response.status_code == 200
    assert captured["method"] == "DELETE"
    assert captured["path"] == "/v1/research/ml/studies/artifact_" + "a" * 32
    assert captured["payload"] is None
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_ml_study_lifecycle_forwards_only_allowlisted_status(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    captured: dict[str, object] = {}

    def backend(method, path, payload=None, *, headers=None):
        captured.update(method=method, path=path, payload=payload, headers=headers)
        return {
            "schema_version": "ml-study-lifecycle.v1",
            "study": {"artifact_id": "artifact_" + "a" * 32, "status": "archived"},
            "management": {"lifecycle_status": "archived", "can_restore": True},
        }

    monkeypatch.setattr(product_api, "_backend_request", backend)
    browser = TestClient(main.app)
    response = browser.post(
        "/api/product/ml/studies/artifact_" + "a" * 32 + "/lifecycle",
        headers={"Authorization": "Bearer product-test-token", "x-idempotency-key": "archive-request-123"},
        json={"status": "archived"},
    )
    assert response.status_code == 200
    assert captured["method"] == "POST"
    assert captured["payload"] == {
        "status": "archived", "idempotency_key": "product-ml-study-lifecycle-archive-request-123",
    }
    denied = browser.post(
        "/api/product/ml/studies/artifact_" + "a" * 32 + "/lifecycle",
        headers={"Authorization": "Bearer product-test-token"},
        json={"status": "archived", "owner_principal": "spoofed"},
    )
    assert denied.status_code == 422


def test_asset_diagnostics_name_destination_workspace_without_trust_metadata(monkeypatch) -> None:
    workspace = {
        "contract": "personal-workspace.v1",
        "workspace_id": "workspace_alice",
        "kind": "personal",
        "display_name": "Alice 的个人工作区",
        "role": "owner",
        "membership_id": "must-not-leak",
    }
    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "user_id": "user_alice", "username": "alice", "role": "user", "_workspace": workspace,
    })
    monkeypatch.setattr(product_api, "resolve_principal", lambda _request: product_api.Principal(subject="alice"))
    monkeypatch.setattr(product_api, "_asset_lists", lambda _request: ([], [], [], []))
    browser = TestClient(main.app)
    browser.cookies.set(product_api.SESSION_COOKIE, "session_alice")

    summary = browser.get("/api/product/settings/assets")
    assert summary.status_code == 200
    assert summary.json()["workspace"]["display_name"] == "Alice 的个人工作区"
    assert "membership_id" not in summary.text

    exported = browser.get("/api/product/settings/assets/export")
    assert exported.status_code == 200
    bundle = exported.json()
    assert bundle["source_workspace"]["workspace_id"] == "workspace_alice"
    imported = browser.post("/api/product/settings/assets/import", json=bundle)
    assert imported.status_code == 200
    assert imported.json()["destination_workspace"]["workspace_id"] == "workspace_alice"
    assert imported.json()["source_owner_reused"] is False


def test_operations_projection_is_admin_only_and_aggregates_normalized_runtime(monkeypatch) -> None:
    persisted_usage = {
        "schema_version": "operations-usage.v1",
        "scope": "persisted_continuation_requests",
        "source": "backend_validated_request_receipts",
        "completeness": "partial",
        "request_count": 1, "known_requests": 1, "unknown_requests": 0, "invalid_requests": 0,
        "known_totals": {"input_tokens": 47589, "cache_read_tokens": 319232,
                         "output_tokens": 1539, "provider_attempts": 8, "total_tokens": 368360},
        "uncovered_sources": ["ordinary_product_roots", "research_judgment"],
        "truncated": False,
    }
    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "user_id": "user_admin", "username": "admin", "role": "admin",
    })
    monkeypatch.setattr(product_api.httpx, "request", lambda *args, **kwargs: FakeResponse({
        "schema_version": "operations.v1",
        "database": {"status": "ready", "engine": "postgresql"},
        "cache": {"kind": "postgresql_market_data", "redis": "not_used"},
        "models": {"secrets_exposed": False},
        "agents": {"recent_runs": []},
        "graphs": {"raw_dsh_events": False},
        "access": {"operations_audit": []},
        "budget": {"version": 1},
        "usage": persisted_usage,
    }))
    monkeypatch.setattr(product_api.httpx, "get", lambda *args, **kwargs: FakeResponse({
        "schema_version": "runtime-operations.v1",
        "runtime": {"status": "ready", "sdk": "deepseek-harness-sdk==0.1.1rc1"},
        "sessions": {"active": 1, "active_prompts": 0, "status_counts": {"idle": 1}},
        "usage": {"total_tokens": 125, "model_calls": 1},
        "product_slot_leases": {
            "configured": 2, "held": 0, "awaiting_backend_ack": 0,
            "awaiting_cleanup": 0, "scope": "adapter_process_lifetime",
            "source": "live_product_slot_registry",
        },
        "raw_dsh_events": False,
    }))
    client = TestClient(main.app)
    response = client.get("/api/product/operations/status")
    assert response.status_code == 200
    body = response.json()
    assert body["services"]["runtime_adapter"] == "ready"
    assert body["runtime"]["usage"]["total_tokens"] == 125
    assert body["usage"] == persisted_usage
    assert body["runtime"]["product_slot_leases"]["held"] == 0
    assert body["cache"]["redis"] == "not_used"
    assert "api_key" not in response.text.lower()

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "user_id": "user_regular", "username": "regular", "role": "user",
    })
    denied = client.get("/api/product/operations/status")
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "product_forbidden"


def test_plugin_projection_omits_aggregate_product_slot_counts() -> None:
    projection = product_api._decorate_plugin_center(
        {"plugins": [{"id": "test-plugin"}], "policy": {}},
        {
            "runtime": {"status": "ready", "enabled_plugin_ids": [],
                        "model_credentials": "missing"},
            "product_slot_leases": {"configured": 2, "held": 1},
        },
    )
    assert "product_slot_leases" not in projection
    assert "product_slot_leases" not in projection["runtime"]
    assert "product_slot_leases" not in json.dumps(projection)


def test_operations_status_without_browser_session_returns_401(monkeypatch) -> None:
    def missing_session(_request):
        raise product_api.ProductAuthError(
            401,
            "product_authentication_required",
            "product authentication required",
        )

    monkeypatch.setattr(product_api, "resolve_user", missing_session)
    response = TestClient(main.app).get("/api/product/operations/status")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "product_authentication_required"


def test_operations_budget_update_forwards_only_admin_actor_context(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"budget": {"version": 2, "enabled": True}}

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "user_id": "user_admin", "username": "admin", "role": "admin",
    })

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.put("/api/product/operations/budget", json={
        "enabled": True,
        "alert_total_tokens": 500000,
        "alert_requests": 60,
        "expected_version": 1,
        "idempotency_key": "gateway-budget-1",
    })
    assert response.status_code == 200
    assert captured["method"] == "PUT"
    assert str(captured["url"]).endswith("/v1/operations/budget")
    assert captured["headers"] == {
        "x-byq-actor-role": "admin",
        "x-byq-actor-principal": "admin",
    }


def test_product_dashboard_is_safe_and_normalized(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"status": "ok"}

    monkeypatch.setattr(product_api.httpx, "get", lambda *args, **kwargs: FakeResponse())
    monkeypatch.setattr(
        product_api.httpx,
        "request",
        lambda *args, **kwargs: FakeResponse(),
    )
    client = TestClient(main.app)
    response = client.get(
        "/api/product/dashboard",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["resources"]["migration"] == "not_started"


def test_product_profile_loads_and_updates_owner_profile(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "user": {
                    "user_id": "user_abc123",
                    "username": "testuser",
                    "display_name": "老李",
                    "preferences": "低波动",
                    "default_prompt": "先给结论",
                    "role": "user",
                    "status": "active",
                },
                "workspace": {"workspace_id": "workspace_test", "kind": "personal", "role": "owner"},
            }

    monkeypatch.setattr(user_session.httpx, "get", lambda *args, **kwargs: FakeResponse())
    monkeypatch.setattr(product_api.httpx, "request", lambda *args, **kwargs: FakeResponse())
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_test")

    response = client.get("/api/product/profile")
    assert response.status_code == 200
    assert response.json()["profile"]["display_name"] == "老李"
    response = client.put("/api/product/profile", json={"display_name": "量化小周"})
    assert response.status_code == 200
    assert response.json()["profile"]["display_name"] == "老李"


def test_product_appearance_is_owner_scoped_and_versioned(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls: list[tuple[str, str, dict[str, object]]] = []

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    monkeypatch.setattr(
        user_session.httpx,
        "get",
        lambda *args, **kwargs: FakeResponse({
            "user": {
                "user_id": "user_abc123",
                "username": "alice",
                "display_name": "Alice",
                "role": "user",
                "status": "active",
            },
            "workspace": {"workspace_id": "workspace_test", "kind": "personal", "role": "owner"},
        }),
    )

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        calls.append((method, url, kwargs))
        payload = kwargs.get("json") or {}
        return FakeResponse({
            "preferences": {
                "schema_version": "ui-preferences.v1",
                "color_mode": payload.get("color_mode", "system"),
                "accent_theme": payload.get("accent_theme", "amber"),
                "version": 1 if method == "PUT" else 0,
                "updated_at": None,
            }
        })

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_test")

    response = client.get("/api/product/settings/appearance")
    assert response.status_code == 200
    assert response.json()["preferences"]["accent_theme"] == "amber"
    response = client.put(
        "/api/product/settings/appearance",
        json={
            "schema_version": "ui-preferences.v1",
            "color_mode": "dark",
            "accent_theme": "indigo",
            "expected_version": 0,
        },
    )
    assert response.status_code == 200
    assert response.json()["preferences"]["version"] == 1
    assert all(call[1].endswith("/v1/users/user_abc123/ui-preferences") for call in calls)
    assert all(call[2]["headers"]["x-byq-owner-user-id"] == "user_abc123" for call in calls)

@pytest.mark.parametrize("credential,model,expected", [
    ("configured", "deepseek-v4.1-flash", {"status": "configured", "model": "deepseek-v4.1-flash"}),
    ("resolver", "deepseek-v4.1-flash", {"status": "missing"}),
    ("missing", "deepseek-v4.1-flash", {"status": "missing"}),
    ("configured", "unexpected", {"status": "unavailable"}),
])
def test_system_model_projection(monkeypatch, credential, model, expected):
    def ready(url, **kwargs):
        assert url.endswith("/readyz")
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "runtime_adapter": "ready", "model_provider": "opencode-go-chat", "model": model,
            "model_credentials": credential, "extra": "private",
        })

    monkeypatch.setattr(product_api.httpx, "get", ready)
    assert product_api._system_model() == expected


def test_product_model_settings_are_secret_free(monkeypatch) -> None:
    def offline(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(product_api.httpx, "get", offline)
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        if url.endswith("/v1/users/model-catalog"):
            return FakeResponse({
                "providers": [
                    {"provider": "deepseek", "display_name": "DeepSeek"},
                    {"provider": "opencode-go", "display_name": "OpenCode Go"},
                ],
                "models": [{"provider": "deepseek", "model": "deepseek-v4-flash"}],
                "agents": [{"agent_id": "byq-product", "name": "小巴 Product Agent"}],
            })
        if url.endswith("/v1/users/model-credentials"):
            return FakeResponse({
                "credentials": [{
                    "credential_id": "cred_0123456789abcdef0123456789abcdef",
                    "purpose": "model_api_key",
                    "provider": "deepseek",
                    "scope": "user",
                    "status": "active",
                    "configured": True,
                    "masked": "sk-…abcd",
                }, {
                    "credential_id": "cred_1123456789abcdef0123456789abcdef",
                    "purpose": "web_search_api_key",
                    "provider": "deepseek",
                    "scope": "user",
                    "status": "active",
                    "configured": True,
                    "masked": "sk-…wxyz",
                    "version": 1,
                }],
                "encryption": {"configured": True, "status": "ready"},
            })
        if url.endswith("/v1/users/model-profiles"):
            return FakeResponse({"profiles": []})
        if url.endswith("/v1/users/model-bindings"):
            return FakeResponse({"bindings": []})
        if url.endswith("/v1/users/model-credential-audit?limit=50"):
            return FakeResponse({"events": [{
                "action": "created", "purpose": "model_api_key", "created_at": "2026-01-10",
                "credential_id": "cred_example", "actor_principal": "private", "secret": "sensitive",
            }]})
        raise AssertionError(url)

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.get(
        "/api/product/settings/models",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert response.json()["system_model"] == {"status": "unavailable"}
    assert "audit" not in response.json()
    path = "/api/product/settings/security/key-history"
    assert client.get(path).status_code == 401
    history = client.get(path, headers={"Authorization": "Bearer product-test-token"})
    assert history.status_code == 200
    assert history.json() == {"events": [{
        "action": "created", "purpose": "model_api_key", "created_at": "2026-01-10",
        "credential_id": "cred_example",
    }]}
    assert response.json()["credentials"]["masked"] is True
    assert response.json()["providers"][1]["provider"] == "opencode-go"
    assert response.json()["agents"][0]["name"] == "小巴 Product Agent"
    assert response.json()["credential_items"][0]["masked"] == "sk-…abcd"
    assert len(response.json()["credential_items"]) == 1
    assert response.json()["credential_items"][0]["purpose"] == "model_api_key"
    assert response.json()["configured"] is True
    assert response.json()["search_credential"] == {
        "configured": True,
        "status": "active",
        "masked": "sk-…wxyz",
        "version": 1,
        "credential_id": "cred_1123456789abcdef0123456789abcdef",
        "provider": "deepseek",
    }
    assert "token" not in response.text.lower()
    assert "secret" not in response.text.lower()


def test_product_search_credential_does_not_configure_models(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "_system_model", lambda: {"status": "missing"})
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    def backend(method: str, path: str, *args, **kwargs):
        if path == "/v1/users/model-catalog":
            return {"providers": [], "models": [], "agents": []}
        if path == "/v1/users/model-credentials":
            return {"credentials": [{
                "credential_id": "cred_1123456789abcdef0123456789abcdef",
                "purpose": "web_search_api_key", "provider": "deepseek", "scope": "user",
                "status": "active", "configured": True, "masked": "sk-…wxyz", "version": 1,
            }], "encryption": {}}
        if path == "/v1/users/model-profiles":
            return {"profiles": []}
        if path == "/v1/users/model-bindings":
            return {"bindings": []}
        if path.startswith("/v1/users/model-credential-audit"):
            return {"events": []}
        raise AssertionError(path)

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).get(
        "/api/product/settings/models",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert response.json()["configured"] is False
    assert response.json()["credential_items"] == []
    assert response.json()["search_credential"]["configured"] is True


def test_product_credential_receipt_forwards_purpose(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    seen = []

    def backend(method: str, path: str, *args, **kwargs):
        seen.append((method, path))
        return {"state": "not_found"}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).get(
        "/api/product/settings/models/credentials/receipts",
        params={"operation": "create", "request_id": "search-create-1",
                "purpose": "web_search_api_key"},
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert seen == [(
        "GET",
        "/v1/users/model-credentials/receipts?operation=create&request_id=search-create-1&purpose=web_search_api_key",
    )]


def test_search_credential_unknown_create_is_not_retried(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    calls = []

    def timeout(method: str, url: str, **kwargs):
        calls.append((method, str(url), kwargs.get("json")))
        raise httpx.ReadTimeout("private search key must stay redacted")

    monkeypatch.setattr(product_api.httpx, "request", timeout)
    secret = "private-search-key-not-in-response"
    response = TestClient(main.app).post(
        "/api/product/settings/models/credentials",
        headers={"Authorization": "Bearer product-test-token"},
        json={"purpose": "web_search_api_key", "provider": "deepseek",
              "label": "search", "secret": secret,
              "idempotency_key": "search-unknown-create-1"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "operation_outcome_unknown"
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert str(calls[0][1]).endswith("/v1/users/model-credentials")
    assert calls[0][2]["purpose"] == "web_search_api_key"
    assert secret not in response.text
    assert "private search key" not in response.text


def test_product_model_credential_models_forward_owner_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    seen: dict[str, object] = {}
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None
        def json(self) -> dict[str, object]:
            return {"provider": "opencode-go", "models": [
                {"model": "kimi-k3", "display_name": "kimi-k3", "reasoning_supported": False,
                 "runtime_provider": "opencode-go-chat", "supported": True},
            ]}
    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        seen["method"] = method
        seen["url"] = url
        seen["headers"] = kwargs.get("headers") or {}
        return FakeResponse()
    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.get(
        "/api/product/settings/models/credentials/cred_0123456789abcdef0123456789abcdef/models",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert seen["method"] == "GET"
    assert str(seen["url"]).endswith(
        "/v1/users/model-credentials/cred_0123456789abcdef0123456789abcdef/models"
    )
    assert seen["headers"]["x-byq-owner-principal"] == "product-user"
    assert "secret" not in response.text.lower()


def test_product_model_profile_lifecycle_routes_forward_owner_context(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    profile_id = "profile_" + "a" * 32
    seen: list[dict[str, object]] = []

    class FakeResponse:
        def __init__(self, status: str) -> None:
            self.status = status

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"profile": {"profile_id": profile_id, "status": self.status, "version": 2}}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        status = "disabled" if str(url).endswith("/disable") else "active"
        seen.append({"method": method, "url": url, "headers": kwargs.get("headers") or {},
                     "json": kwargs.get("json")})
        return FakeResponse(status)

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}
    disabled = client.post(
        f"/api/product/settings/models/profiles/{profile_id}/disable",
        headers=auth,
        json={"expected_version": 1},
    )
    enabled = client.post(
        f"/api/product/settings/models/profiles/{profile_id}/enable",
        headers=auth,
        json={"expected_version": 2},
    )
    assert disabled.status_code == 200 and enabled.status_code == 200
    assert disabled.json()["profile"]["status"] == "disabled"
    assert enabled.json()["profile"]["status"] == "active"
    assert seen[0]["method"] == "POST"
    assert str(seen[0]["url"]).endswith(f"/v1/users/model-profiles/{profile_id}/disable")
    assert str(seen[1]["url"]).endswith(f"/v1/users/model-profiles/{profile_id}/enable")
    assert seen[0]["json"] == {"expected_version": 1}
    assert seen[1]["json"] == {"expected_version": 2}
    assert all(entry["headers"]["x-byq-owner-principal"] == "product-user" for entry in seen)
    assert "secret" not in disabled.text.lower() and "secret" not in enabled.text.lower()


def test_product_model_mutations_keep_secret_write_only(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "credential": {
                    "credential_id": "cred_0123456789abcdef0123456789abcdef",
                    "provider": "deepseek",
                    "status": "active",
                    "configured": True,
                    "masked": "sk-…abcd",
                    "version": 1,
                }
            }

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/settings/models/credentials",
        headers={"Authorization": "Bearer product-test-token"},
        json={
            "provider": "deepseek",
            "label": "个人 API",
            "secret": "sk-browser-write-only-abcd",
            "idempotency_key": "browser-create-1",
        },
    )
    assert response.status_code == 201
    assert captured["method"] == "POST"
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"
    assert captured["json"]["secret"] == "sk-browser-write-only-abcd"
    assert "sk-browser-write-only-abcd" not in response.text
    assert "ciphertext" not in response.text


def test_browser_cannot_override_session_workspace_context(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "user_id": "user_alice", "username": "alice", "role": "user",
        "_workspace": {"workspace_id": "workspace_alice", "kind": "personal", "role": "owner"},
    })
    monkeypatch.setattr(
        product_api, "resolve_principal", lambda _request: product_api.Principal(subject="alice")
    )

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"credential": {"credential_id": "credential_test"}}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_alice")
    response = client.post(
        "/api/product/settings/models/credentials",
        headers={"x-byq-workspace-id": "workspace_forged"},
        json={
            "provider": "deepseek", "label": "test", "secret": "write-only-test",
            "idempotency_key": "workspace-spoof-test",
        },
    )
    assert response.status_code == 201
    assert captured["headers"]["x-byq-workspace-id"] == "workspace_alice"
    assert captured["headers"]["x-byq-owner-principal"] == "alice"


def test_product_assets_export_and_import_are_owner_scoped(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        if method == "GET" and url.endswith("/v1/research/artifacts"):
            return FakeResponse({"artifacts": [{
                "artifact_id": "artifact_1", "kind": "strategy_version", "status": "validated",
                "content_sha256": "a" * 64,
                "content": {"export": {"schema_version": "strategy-version-v1", "version_id": "version-portable-1", "snapshot": {"strategy_id": "portable_one"}}},
            }]})
        if url.endswith("/v1/research/backtests"):
            return FakeResponse({"backtests": [{"job_id": "backtest_1", "status": "succeeded", "input_manifest": {"schema_version": "backtest-input-manifest-v1"}, "summary": {"total_return": 0.1}}]})
        if method == "GET" and url.endswith("/v1/paper/pools"):
            return FakeResponse({"pools": [{"pool_id": "stock_pool_1", "name": "沪深300", "symbols": ["000001.SZ"]}]})
        if method == "GET" and url.endswith("/v1/paper/accounts"):
            return FakeResponse({"accounts": []})
        if method == "POST" and url.endswith("/v1/research/tasks"):
            assert kwargs["json"]["owner_principal"] == "product-user"
            return FakeResponse({"task_id": "task_import_1"})
        if method == "POST" and url.endswith("/v1/research/strategies/validate"):
            return FakeResponse({"artifact": {"artifact_id": "artifact_draft_1"}})
        if method == "POST" and url.endswith("/v1/research/strategies/versions"):
            return FakeResponse({"artifact": {"artifact_id": "artifact_version_2"}, "strategy_version": {"version_id": "version-portable-1"}})
        if method == "POST" and url.endswith("/v1/research/artifacts"):
            assert kwargs["json"]["kind"] == "backtest_archive"
            return FakeResponse({"artifact_id": "artifact_archive_1"})
        return FakeResponse({})

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}
    exported = client.get("/api/product/settings/assets/export", headers=auth)
    assert exported.status_code == 200
    bundle = exported.json()
    assert bundle["schema_version"] == "byq-workspace-assets-v2"
    assert bundle["assets"]["strategies"][0]["kind"] == "strategy_version"
    assert bundle["assets"]["backtests"][0]["kind"] == "backtest_archive"
    assert bundle["manifest_algorithm"] == "byq-semantic-json-v1"
    assert bundle["manifest_sha256"]

    imported = client.post(
        "/api/product/settings/assets/import",
        headers=auth,
        json=bundle,
    )
    assert imported.status_code == 200
    assert imported.json()["imported"]["pools"] == 1
    assert imported.json()["imported"]["strategies"] == 1
    assert imported.json()["imported"]["backtests"] == 1
    assert imported.json()["source_owner_reused"] is False


def test_product_asset_import_reuses_stable_keys_on_retry(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    calls: list[dict[str, object]] = []

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        calls.append({"method": method, "url": url, "json": kwargs.get("json")})
        if url.endswith("/v1/research/tasks"):
            return FakeResponse({"task_id": "task_import_1"})
        if url.endswith("/v1/research/strategies/validate"):
            return FakeResponse({"artifact": {"artifact_id": "artifact_draft_1"}})
        if url.endswith("/v1/research/strategies/versions"):
            return FakeResponse({"strategy_version": {"version_id": "version-portable-1"}})
        if url.endswith("/v1/research/artifacts"):
            return FakeResponse({"artifact_id": "artifact_archive_1"})
        return FakeResponse({})

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    unsigned = {
        "schema_version": "byq-workspace-assets-v2",
        "manifest_algorithm": "byq-semantic-json-v1",
        "exported_at": "2026-09-16T00:00:00+00:00",
        "owner_principal": "product-user",
        "assets": {
            "strategies": [{
                "kind": "strategy_version",
                "export": {"schema_version": "strategy-version-v1", "version_id": "version-portable-1",
                           "snapshot": {"strategy_id": "portable_one"}},
            }],
            "backtests": [{"kind": "backtest_archive", "archive": {}}],
            "pools": [
                {"pool_id": "stock_pool_1", "name": "沪深300", "pool_type": "custom",
                 "symbols": ["000001.SZ"]},
                {"pool_id": "stock_pool_2", "name": "动量池", "pool_type": "dynamic",
                 "portable_producer": {"producer_kind": "dynamic",
                                       "definition": {"base_universe": {"kind": "security_master"},
                                                      "top_n": 5, "cadence": "daily"}}},
            ],
            "paper_accounts": [],
        },
    }
    bundle = {**unsigned, "manifest_sha256": product_api._semantic_json_digest(unsigned)}
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}

    first = client.post("/api/product/settings/assets/import", headers=auth, json=bundle)
    first_calls = [call["json"] for call in calls if call["method"] == "POST"]
    calls.clear()
    second = client.post("/api/product/settings/assets/import", headers=auth, json=bundle)
    second_calls = [call["json"] for call in calls if call["method"] == "POST"]

    assert first.status_code == 200 and second.status_code == 200
    assert first_calls == second_calls
    keyed = [
        (payload.get("idempotency_key"), payload.get("trace_id"))
        for payload in first_calls if isinstance(payload, dict)
    ]
    assert all(key is not None for key, _ in keyed)
    assert len({key for key, _ in keyed}) == len(keyed)
    assert any(
        isinstance(payload, dict) and str(payload.get("idempotency_key", "")).startswith("import-producer-")
        for payload in first_calls
    )


def test_product_asset_manifest_survives_browser_number_round_trip() -> None:
    document = {
        "schema_version": "byq-workspace-assets-v2",
        "manifest_algorithm": "byq-semantic-json-v1",
        "assets": {"pools": [{"weights": {"600036.SH": 10.0}}]},
    }
    browser_round_trip = {
        **document,
        "assets": {"pools": [{"weights": {"600036.SH": 10}}]},
    }
    assert product_api._semantic_json_digest(document) == product_api._semantic_json_digest(browser_round_trip)


def test_product_backtest_result_is_owner_scoped(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"job_id": "backtest_1", "result": {"total_return": 0.1, "trade_count": 2, "equity_curve": []}}

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.get(
        "/api/product/backtests/backtest_1/result",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert response.json()["result"]["trade_count"] == 2
    assert captured["url"].endswith("/v1/research/backtests/backtest_1/result")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_product_backtest_browser_reads_use_bounded_projections(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    captured: list[str] = []

    class FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload
        def raise_for_status(self) -> None:
            return None
        def json(self) -> dict[str, object]:
            return self.payload

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append(url)
        if "/catalog?" in url:
            return FakeResponse({"backtests": [], "total": 0, "limit": 20, "offset": 0})
        if url.endswith("/summary"):
            return FakeResponse({"job": {"job_id": "backtest_1", "status": "completed"}})
        if "/analysis?" in url:
            return FakeResponse({"job_id": "backtest_1", "analysis": {"section": "trades", "page": {"items": [], "total": 0}}})
        return FakeResponse({"job_id": "backtest_1", "input_manifest": {"schema_version": "backtest-input-v1"}})

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer product-test-token"}
    assert client.get("/api/product/backtests?query=abc&status=completed&limit=20&offset=40", headers=headers).status_code == 200
    assert client.get("/api/product/backtests/backtest_1", headers=headers).status_code == 200
    assert client.get("/api/product/backtests/backtest_1/analysis?section=trades&query=600000&limit=50&offset=0", headers=headers).status_code == 200
    assert client.get("/api/product/backtests/backtest_1/manifest", headers=headers).status_code == 200
    assert client.post("/api/product/backtests", headers=headers, json={}).status_code == 202
    assert client.post("/api/product/backtests/backtest_1/run", headers=headers).status_code == 200
    assert client.post("/api/product/backtests/backtest_1/cancel", headers=headers).status_code == 200
    assert client.delete("/api/product/backtests/backtest_1", headers=headers).status_code == 200
    assert any("/v1/research/backtests/catalog?query=abc&status=completed&limit=20&offset=40" in url for url in captured)
    assert any(url.endswith("/v1/research/backtests/backtest_1/summary") for url in captured)
    assert any("/v1/research/backtests/backtest_1/analysis?section=trades&query=600000&limit=50&offset=0" in url for url in captured)
    assert any(url.endswith("/v1/research/backtests/backtest_1/manifest") for url in captured)
    assert any(url.endswith("/v1/research/backtests?projection=summary") for url in captured)
    assert any(url.endswith("/v1/research/backtests/backtest_1/run?projection=summary") for url in captured)
    assert any(url.endswith("/v1/research/backtests/backtest_1/cancel?projection=summary") for url in captured)
    assert any(url.endswith("/v1/research/backtests/backtest_1?projection=summary") for url in captured)


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("post", "/api/product/optimization-jobs", {}),
        ("get", "/api/product/optimization-jobs/optimizationjob_1", None),
        ("get", "/api/product/optimization-jobs?task_id=task_1&idempotency_key=optimization-key-1", None),
        ("post", "/api/product/optimization-jobs/optimizationjob_1/cancel", None),
    ],
)
def test_product_optimization_job_routes_require_authentication(
    monkeypatch, method: str, path: str, payload: dict[str, object] | None,
) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        product_api, "_backend_request",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {},
    )
    client = TestClient(main.app)

    response = client.request(method, path, json=payload)

    assert response.status_code == 401
    assert calls == []


def test_product_optimization_job_routes_forward_trusted_context_and_idempotency(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    monkeypatch.setenv("BYQ_PRODUCT_WORKSPACE_ID", "workspace-product-test")
    calls: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"job": {"job_id": "optimizationjob_1"}}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        calls.append({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    headers = {
        "Authorization": "Bearer product-test-token",
        "x-byq-owner-principal": "caller-owner",
        "x-byq-workspace-id": "caller-workspace",
        "x-byq-trace-id": "caller-trace",
        "x-idempotency-key": "header-idempotency-key",
    }
    body = {
        "task_id": "task_1",
        "trace_id": "caller-body-trace",
        "idempotency_key": "optimization-key-1",
        "objective": "total_return",
        "candidates": [
            {"backtest_job_id": "backtest_1", "parameters": {"lookback": 10}},
            {"backtest_job_id": "backtest_2", "parameters": {"lookback": 20}},
        ],
    }

    created = client.post("/api/product/optimization-jobs", headers=headers, json=body)
    fetched = client.get("/api/product/optimization-jobs/optimizationjob_1", headers=headers)
    found = client.get(
        "/api/product/optimization-jobs?task_id=task_1&idempotency_key=optimization-key-1",
        headers=headers,
    )
    cancelled = client.post(
        "/api/product/optimization-jobs/optimizationjob_1/cancel", headers=headers,
    )

    assert created.status_code == 202
    assert fetched.status_code == found.status_code == cancelled.status_code == 200
    assert [call["method"] for call in calls] == ["POST", "GET", "GET", "POST"]
    assert [call["url"] for call in calls] == [
        f"{product_api.BACKEND_URL}/v1/research/optimization-jobs",
        f"{product_api.BACKEND_URL}/v1/research/optimization-jobs/optimizationjob_1",
        f"{product_api.BACKEND_URL}/v1/research/optimization-jobs?task_id=task_1&idempotency_key=optimization-key-1",
        f"{product_api.BACKEND_URL}/v1/research/optimization-jobs/optimizationjob_1/cancel",
    ]
    forwarded_body = calls[0]["json"]
    forwarded_headers = calls[0]["headers"]
    assert forwarded_body == {**body, "trace_id": forwarded_headers["x-byq-trace-id"]}
    assert forwarded_body["idempotency_key"] == "optimization-key-1"
    assert forwarded_headers["x-byq-owner-principal"] == "product-user"
    assert forwarded_headers["x-byq-actor-principal"] == "product-user"
    assert forwarded_headers["x-byq-workspace-id"] == "workspace-product-test"
    assert forwarded_headers["x-byq-trace-id"].startswith("product-")
    assert all(
        call["headers"]["x-byq-owner-principal"] == "product-user"
        and call["headers"]["x-byq-workspace-id"] == "workspace-product-test"
        for call in calls
    )


def test_product_strategy_version_create_proxy(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"artifact": {"artifact_id": "artifact_version_1", "kind": "strategy_version"}}

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["method"] = method
        captured["url"] = url
        captured["payload"] = kwargs.get("json")
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/strategies/versions",
        headers={"Authorization": "Bearer product-test-token"},
        json={"task_id": "task_1", "draft_artifact_id": "artifact_draft_1"},
    )
    assert response.status_code == 201
    assert captured["url"].endswith("/v1/research/strategies/versions")
    assert captured["payload"] == {"task_id": "task_1", "draft_artifact_id": "artifact_draft_1"}


def test_product_strategy_draft_and_projection_routes_forward_owner_headers(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        if url.endswith("/v1/research/strategies/drafts"):
            return FakeResponse({"artifact": {"artifact_id": "artifact_draft_1", "kind": "strategy_draft"}})
        if url.endswith("/strategies/MomentumStrategy/versions?limit=1000&offset=0"):
            return FakeResponse({"strategy_id": "MomentumStrategy", "versions": [{"artifact_id": "artifact_version_1"}]})
        if url.endswith("/strategies/MomentumStrategy/backtest-count?limit=1000&offset=0"):
            return FakeResponse({"strategy_id": "MomentumStrategy", "version_count": 1, "backtest_count": 2})
        return FakeResponse({"artifact": {"artifact_id": "artifact_draft_1", "status": "superseded"}})

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}

    saved = client.post(
        "/api/product/strategies/drafts",
        headers=auth,
        json={"task_id": "task_1", "strategy": {"strategy_id": "MomentumStrategy", "script": "class CustomStrategy: pass"}},
    )
    assert saved.status_code == 201
    assert captured["url"].endswith("/v1/research/strategies/drafts")
    assert saved.json()["artifact"]["kind"] == "strategy_draft"

    deleted = client.delete("/api/product/strategies/drafts/artifact_draft_1", headers=auth)
    assert deleted.status_code == 200
    assert captured["url"].endswith("/v1/research/strategies/drafts/artifact_draft_1")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"

    history = client.get("/api/product/strategies/MomentumStrategy/versions", headers=auth)
    assert history.status_code == 200
    assert history.json()["versions"][0]["artifact_id"] == "artifact_version_1"
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"

    counts = client.get("/api/product/strategies/MomentumStrategy/backtest-count", headers=auth)
    assert counts.status_code == 200
    assert counts.json()["backtest_count"] == 2
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"

    for suffix in ("versions", "backtest-count"):
        response = client.get(f"/api/product/strategies/MomentumStrategy/{suffix}?limit=50&offset=1000", headers=auth)
        assert response.status_code == 200
        assert captured["url"].endswith(f"/{suffix}?limit=50&offset=1000")
        assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_product_strategy_projection_read_failures_stay_explicit(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}

    def failure(status: int, detail: str):
        def fake_request(method: str, url: str, **kwargs) -> httpx.Response:
            return httpx.Response(status, json={"detail": detail}, request=httpx.Request(method, url))
        return fake_request

    monkeypatch.setattr(product_api.httpx, "request", failure(422, "strategy_id has invalid format"))
    for suffix in ("versions", "backtest-count"):
        response = client.get(f"/api/product/strategies/1bad/{suffix}", headers=auth)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "product_domain_rejected"
        assert response.json()["error"]["message"] == "strategy_id has invalid format"

    monkeypatch.setattr(product_api.httpx, "request", failure(503, "research storage is unavailable"))
    for suffix in ("versions", "backtest-count"):
        response = client.get(f"/api/product/strategies/MomentumStrategy/{suffix}", headers=auth)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "backend_unavailable"

    def timeout(method: str, url: str, **kwargs) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout")

    monkeypatch.setattr(product_api.httpx, "request", timeout)
    for suffix in ("versions", "backtest-count"):
        response = client.get(f"/api/product/strategies/MomentumStrategy/{suffix}", headers=auth)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "backend_unavailable"


def test_product_strategy_catalog_forwards_lifecycle_and_rejects_unknown_view(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> httpx.Response:
        captured.update(method=method, url=url, headers=kwargs.get("headers", {}))
        return httpx.Response(200, json={"strategies": [], "total": 0}, request=httpx.Request(method, url))

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}

    response = client.get("/api/product/strategies?lifecycle=all&limit=20&offset=40", headers=auth)
    assert response.status_code == 200
    assert captured["url"].endswith("/v1/research/strategies?lifecycle=all&limit=20&offset=40")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"

    invalid = client.get("/api/product/strategies?lifecycle=deleted", headers=auth)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "product_strategy_view_invalid"


def test_product_stock_pool_create_forwards_owner_headers(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"pool": {"pool_id": "stock_pool_1", "name": "测试池", "pool_type": "custom"}}

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/paper/pools",
        headers={"Authorization": "Bearer product-test-token"},
        json={"name": "测试池", "symbols": ["000001.SZ"], "pool_type": "custom"},
    )
    assert response.status_code == 201
    assert captured["url"].endswith("/v1/paper/pools")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_product_stock_pool_depth_routes_forward_methods_and_owner(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    captured: list[tuple[str, str, dict[str, str]]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append((method, url, kwargs.get("headers", {})))
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}
    assert client.patch("/api/product/paper/pools/stock_pool_1/metadata", headers=auth, json={}).status_code == 200
    assert client.put("/api/product/paper/pools/stock_pool_1/snapshot", headers=auth, json={}).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/snapshots", headers=auth).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/members?query=银行&limit=20&offset=0", headers=auth).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/readiness", headers=auth).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/snapshot-diff?from_snapshot_id=a&to_snapshot_id=b", headers=auth).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/as-of/20240131", headers=auth).status_code == 200
    assert client.patch("/api/product/paper/pools/stock_pool_1/lifecycle", headers=auth, json={}).status_code == 200
    assert client.get("/api/product/paper/pools/stock_pool_1/references", headers=auth).status_code == 200
    assert [item[0] for item in captured] == ["PATCH", "PUT", "GET", "GET", "GET", "GET", "GET", "PATCH", "GET"]
    assert "query=%E9%93%B6%E8%A1%8C" in captured[3][1]
    assert all(item[2]["x-byq-owner-principal"] == "product-user" for item in captured)


def test_product_stock_pool_mutation_preserves_domain_validation(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    request = product_api.httpx.Request("PUT", "http://backend/v1/paper/pools/pool_1/snapshot")
    response = product_api.httpx.Response(
        422,
        request=request,
        json={"detail": "weights must sum to 1"},
    )
    monkeypatch.setattr(product_api.httpx, "request", lambda *args, **kwargs: response)

    client = TestClient(main.app)
    result = client.put(
        "/api/product/paper/pools/pool_1/snapshot",
        headers={"Authorization": "Bearer product-test-token"},
        json={},
    )

    assert result.status_code == 422
    assert result.json()["error"]["code"] == "product_domain_rejected"
    assert result.json()["error"]["message"] == "weights must sum to 1"


def test_product_paper_ledger_forwards_owner_headers(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ledger": [{"fill_id": "fill_1", "cash_delta": -1000.0}]}

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.get(
        "/api/product/paper/accounts/paper_account_1/ledger",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert captured["url"].endswith("/v1/paper/accounts/paper_account_1/ledger")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_product_paper_order_create_forwards_owner_headers(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"order": {"order_id": "order_1", "status": "filled"}}

    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/paper/orders",
        headers={"Authorization": "Bearer product-test-token"},
        json={"account_id": "paper_account_1", "symbol": "000001.SZ", "side": "buy"},
    )
    assert response.status_code == 201
    assert captured["url"].endswith("/v1/paper/orders")
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"


def test_product_paper_depth_routes_forward_methods_and_owner(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    captured: list[tuple[str, str, dict[str, str]]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append((method, url, kwargs.get("headers", {})))
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}
    base = "/api/product/paper/accounts/paper_account_1"
    assert client.get(f"{base}/orders/paper_order_1", headers=auth).status_code == 200
    assert client.get(f"{base}/snapshots", headers=auth).status_code == 200
    assert client.post(f"{base}/settlements", headers=auth, json={}).status_code == 201
    assert client.get(f"{base}/controls", headers=auth).status_code == 200
    assert client.put(f"{base}/controls", headers=auth, json={}).status_code == 200
    assert client.put(f"{base}/binding", headers=auth, json={}).status_code == 200
    assert client.get(f"{base}/export", headers=auth).status_code == 200
    assert client.request("DELETE", base, headers=auth, json={}).status_code == 200
    assert client.post("/api/product/paper/accounts/import", headers=auth, json={}).status_code == 201
    assert [item[0] for item in captured] == ["GET", "GET", "POST", "GET", "PUT", "PUT", "GET", "DELETE", "POST"]
    assert all(item[2]["x-byq-owner-principal"] == "product-user" for item in captured)


def test_product_approval_decision_forwards_owner_headers(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    captured: list[dict[str, object]] = []
    continued: dict[str, str] = {}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append({
            "url": url, "headers": kwargs.get("headers", {}), "payload": kwargs.get("json"),
        })
        if "/v1/product/conversations/by-runtime/" in url:
            return FakeResponse({"conversation": {
                "conversation_id": "conversation_1", "title": "原始研究会话",
            }})
        return FakeResponse({"approval": {
            "approval_id": "agent_approval_1", "status": "approved",
            "action": "byq_strategy_approve", "continuation_status": "blocked",
            "business_action": {
                "task_id": "task_1", "action_id": "research_action_1", "status": "pending",
            },
            "source_session_id": "byq-session-source",
        }})

    def continue_conversation(_request, conversation_id, approval_id, decision, action):
        continued.update({
            "conversation_id": conversation_id, "approval_id": approval_id,
            "decision": decision, "action": action,
        })
        return {"status": "submitted"}

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    monkeypatch.setattr(main, "continue_approval_conversation", continue_conversation)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/approvals/agent_approval_1/decision",
        headers={"Authorization": "Bearer product-test-token"},
        json={"decision": "approved", "rationale": "ok"},
    )
    assert response.status_code == 200
    assert captured[0]["url"].endswith("/v1/agents/approvals/agent_approval_1")
    assert captured[1]["url"].endswith("/v1/agents/approvals/agent_approval_1/decision")
    assert captured[1]["headers"]["x-byq-owner-principal"] == "product-user"
    assert captured[1]["payload"] == {"decision": "approved", "rationale": "ok"}
    assert response.json()["approval"]["conversation_id"] == "conversation_1"
    assert response.json()["approval"]["continuation_status"] == "blocked"
    assert response.json()["approval"]["business_action"] == {
        "task_id": "task_1", "action_id": "research_action_1", "status": "pending",
    }
    assert "source_session_id" not in response.text
    assert continued == {}

    readback = client.get(
        "/api/product/approvals/agent_approval_1",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert readback.status_code == 200
    assert readback.json()["approval"]["business_action"]["status"] == "pending"
    continued_response = client.post(
        "/api/product/approvals/agent_approval_1/continue",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert continued_response.status_code == 200
    assert continued_response.json()["approval"]["business_action"]["status"] == "pending"
    assert continued == {}


def test_product_approval_continue_propagates_missing_action_conflict_without_dsh(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    continued: list[tuple] = []

    def backend(method: str, url: str, **kwargs):
        assert method == "GET"
        assert url.endswith("/v1/agents/approvals/agent_approval_missing-action")
        return httpx.Response(409, json={
            "detail": "decided plan approval has no exact business action",
        }, request=httpx.Request(method, url))

    def continue_conversation(*args, **kwargs):
        continued.append(args)
        return {"status": "submitted"}

    monkeypatch.setattr(product_api.httpx, "request", backend)
    monkeypatch.setattr(main, "continue_approval_conversation", continue_conversation)
    response = TestClient(main.app).post(
        "/api/product/approvals/agent_approval_missing-action/continue",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "product_domain_rejected"
    assert continued == []


def test_product_agent_policy_get_and_update(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def __init__(self, body: dict[str, object]) -> None:
            self.body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.body

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        if "/v1/agents/approvals?status=pending&limit=1&offset=0" in url:
            return FakeResponse({"approvals": [], "pending_count": 0, "total": 0})
        if method == "PUT":
            assert kwargs["json"]["request_id"] == "gateway-policy-test"
            return FakeResponse({"policy": {"owner_principal": "product-user", "automation_enabled": False, "paused": True, "default_decision_mode": "manual"}})
        return FakeResponse({"policy": {"owner_principal": "product-user", "automation_enabled": True, "default_decision_mode": "manual"}})

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    auth = {"Authorization": "Bearer product-test-token"}
    response = client.get("/api/product/settings/agent-policy", headers=auth)
    assert response.status_code == 200
    assert response.json()["personal_policy"]["automation_enabled"] is True

    updated = client.put(
        "/api/product/settings/agent-policy",
        headers=auth,
        json={"automation_enabled": False, "paused": True,"request_id":"gateway-policy-test"},
    )
    assert updated.status_code == 200
    assert updated.json()["personal_policy"]["paused"] is True


def test_product_data_center_status_exposes_masked_provider_capability(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "schema_version": "data-center.v3", "provider": "tushare", "legacy_providers": [],
                "migration": "not_started", "quality": "empty",
                "source": {"configured": True, "effective_source": "credential_store", "credentials": [{"masked": "configured"}], "secrets_exposed": False, "can_manage": False},
                "jobs": [], "security_master_jobs": [], "security_master": {"quality": "empty", "total": 0},
                "coverage": {"quality": "empty", "row_count": 0, "symbol_count": 0, "groups": [], "symbols": []},
            }

    requested: list[str] = []
    def fake_request(_method: str, url: str, **_kwargs) -> FakeResponse:
        requested.append(url)
        return FakeResponse()
    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.get(
        "/api/product/data-center/status",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert response.status_code == 200
    assert response.json()["source"]["configured"] is True
    assert response.json()["source"]["effective_source"] == "credential_store"
    assert "token" not in response.text.lower()
    assert "ciphertext" not in response.text.lower()
    summary = client.get(
        "/api/product/data-center/status?view=summary",
        headers={"Authorization": "Bearer product-test-token"},
    )
    assert summary.status_code == 200
    assert requested[-1].endswith("/v1/data-center/status?view=summary")


def test_market_data_capabilities_requires_authentication_and_uses_product_identity(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    calls = []

    def fetch(method, url, **kwargs):
        calls.append((method, url, kwargs["headers"]))
        return httpx.Response(200, json={"schema_version": "market-data-capabilities.v1"},
                              request=httpx.Request(method, url))

    monkeypatch.setattr(product_api.httpx, "request", fetch)
    client = TestClient(main.app)
    path = "/api/product/data-center/capabilities"
    assert client.get(path).status_code == 401
    response = client.get(path, headers={"Authorization": "Bearer product-test-token",
                                         "x-byq-actor-role": "admin"})
    assert response.status_code == 200
    assert response.json()["schema_version"] == "market-data-capabilities.v1"
    assert len(calls) == 1
    method, url, headers = calls[0]
    assert method == "GET" and url.endswith("/v1/data-center/capabilities")
    assert headers["x-byq-actor-principal"] == "product-user"
    assert headers["x-byq-actor-role"] == "user"


def test_product_data_readiness_forwards_trusted_identity_and_bounded_request(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"schema_version": "data-readiness-product.v1", "verdict": "usable", "issues": []}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "username": "alice", "role": "user", "_workspace": {"workspace_id": "workspace_alice"},
    })
    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_alice")
    response = client.post("/api/product/data-center/readiness", json={
        "symbols": ["600036.SH"], "start_date": "20260101", "end_date": "20260826", "use_case": "research",
    })

    assert response.status_code == 200
    assert str(captured["url"]).endswith("/v1/data-center/readiness")
    assert captured["headers"]["x-byq-actor-principal"] == "alice"
    assert captured["headers"]["x-byq-workspace-id"] == "workspace_alice"
    assert captured["json"]["symbols"] == ["600036.SH"]


def test_product_research_preparation_is_admin_only_and_uses_backend_boundary(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    role = {"value": "user"}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"request_id": "datarepair_1", "status": "queued"}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "username": "alice", "role": role["value"],
        "_workspace": {"workspace_id": "workspace_alice"},
    })
    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_alice")
    payload = {
        "symbols": ["600036.SH"], "start_date": "20260824", "end_date": "20260825",
        "use_case": "research", "data_requirements": {"daily_basic": ["pe_ttm"]},
    }

    forbidden = client.post("/api/product/data-center/research-preparations", json=payload)
    assert forbidden.status_code == 403
    assert captured == []

    role["value"] = "admin"
    accepted = client.post("/api/product/data-center/research-preparations", json=payload)
    assert accepted.status_code == 200
    assert accepted.json() == {"request_id": "datarepair_1", "status": "queued"}
    assert str(captured[0]["url"]).endswith("/v1/data-center/research-preparations")
    assert captured[0]["method"] == "POST"
    assert captured[0]["headers"]["x-byq-actor-principal"] == "alice"
    assert captured[0]["headers"]["x-byq-actor-role"] == "admin"
    assert captured[0]["json"] == payload


def test_product_conversation_preparation_requires_login_and_trusted_context(monkeypatch):
    captured = []

    def fake_backend(method, path, payload=None, *, headers):
        captured.append((method, path, payload, headers))
        return {"status": "queued", "request_id": "datademand_1"}

    monkeypatch.setattr(product_api, "_backend_request", fake_backend)
    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "username": "alice", "role": "user", "_workspace": {"workspace_id": "workspace_alice"},
    })
    client = TestClient(main.app)
    path = "/api/product/data-center/conversations/conversation_1/research-preparations"
    assert client.post(path, json={}).status_code == 401
    client.cookies.set(product_api.SESSION_COOKIE, "session_alice")
    assert client.post(path, json={}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert captured == []
    assert client.post(path, json={}, headers={"x-byq-owner-principal": "bob"}).status_code == 200
    assert client.get(f"{path}/datademand_1").status_code == 200
    assert client.post(f"{path}/datademand_1/retry", json={"retry_token": "revision"}).status_code == 200
    assert captured[0][1] == "/v1/data-center/conversations/conversation_1/research-preparations"
    assert captured[0][3]["x-byq-owner-principal"] == "alice"
    assert captured[0][3]["x-byq-workspace-id"] == "workspace_alice"
    assert captured[-1][2] == {"retry_token": "revision"}


def test_product_data_center_writes_are_admin_only_and_use_backend_boundary(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"job": {"job_id": "sync_1", "status": "completed"}, "created": True}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {
        "username": "admin", "role": "admin",
        "_workspace": {"workspace_id": "workspace_admin"},
    })
    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "session_admin")
    response = client.post("/api/product/data-center/sync-jobs", json={
        "mode": "range", "symbols": ["000001.SZ"], "start_date": "20240102",
        "end_date": "20240112", "idempotency_key": "gateway-sync-1",
    })
    assert response.status_code == 201
    assert str(captured[0]["url"]).endswith("/v1/data-sync/jobs")
    assert captured[0]["headers"]["x-byq-actor-principal"] == "admin"
    assert captured[0]["headers"]["x-byq-actor-role"] == "admin"
    assert captured[0]["headers"]["x-byq-workspace-id"] == "workspace_admin"

    master = client.post("/api/product/data-center/security-master/sync-jobs", json={"idempotency_key": "master-1"})
    assert master.status_code == 201
    assert str(captured[1]["url"]).endswith("/v1/data-sync/security-master/jobs")

    catalogue = client.get("/api/product/data-center/securities?statuses=L&limit=25")
    assert catalogue.status_code == 200
    assert str(captured[2]["url"]).endswith("/v1/data-center/securities")
    assert captured[2]["params"] == {"statuses": "L", "limit": "25"}

    automation = client.put("/api/product/data-center/automation/config", json={
        "enabled": True, "schedule_time": "18:30", "catchup_days": 7,
        "security_master_enabled": True, "expected_version": 1,
        "idempotency_key": "automation-config-1",
    })
    assert automation.status_code == 200
    assert str(captured[3]["url"]).endswith("/v1/data-sync/automation/config")
    run_now = client.post(
        "/api/product/data-center/automation/run-now",
        json={"idempotency_key": "automation-run-1"},
    )
    assert run_now.status_code == 202
    assert str(captured[4]["url"]).endswith("/v1/data-sync/automation/run-now")

    monkeypatch.setattr(product_api, "resolve_user", lambda _request: {"username": "alice", "role": "user"})
    denied = client.post("/api/product/data-center/source/test", json={"symbol": "000001.SZ", "trade_date": "20240102"})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "product_forbidden"


def test_product_asset_import_rejects_secret_fields(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    client = TestClient(main.app)
    unsigned = {
        "schema_version": "byq-workspace-assets-v2",
        "exported_at": "2026-08-22T00:00:00+00:00",
        "owner_principal": "product-user",
        "assets": {"pools": [{"name": "bad", "api_token": "secret"}]},
    }
    response = client.post(
        "/api/product/settings/assets/import",
        headers={"Authorization": "Bearer product-test-token"},
        json={**unsigned, "manifest_sha256": product_api._canonical_digest(unsigned)},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "product_asset_bundle_invalid"


def test_product_asset_import_rejects_tampered_manifest(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    client = TestClient(main.app)
    response = client.post(
        "/api/product/settings/assets/import",
        headers={"Authorization": "Bearer product-test-token"},
        json={
            "schema_version": "byq-workspace-assets-v2",
            "exported_at": "2026-08-22T00:00:00+00:00",
            "owner_principal": "alice",
            "assets": {"strategies": []},
            "manifest_sha256": "0" * 64,
        },
    )
    assert response.status_code == 422
    assert "digest" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("get", "/api/product/research/tasks/task_1", None),
        ("get", "/api/product/backtests/backtest_1", None),
        ("post", "/api/product/backtests/backtest_1/run", None),
        ("post", "/api/product/backtests/backtest_1/cancel", None),
        ("post", "/api/product/signal-producer/jobs", {}),
        ("get", "/api/product/signal-producer/jobs/signaljob_1", None),
        ("get", "/api/product/strategies/versions/artifact_1/export", None),
        ("post", "/api/product/strategies/drafts", {}),
        ("post", "/api/product/strategies/approvals", {}),
        ("post", "/api/product/strategies/validate", {}),
        ("get", "/api/product/paper/accounts/paper_account_1", None),
        ("get", "/api/product/paper/pools/stock_pool_1", None),
    ],
)
def test_product_business_proxy_routes_forward_owner_context(
    monkeypatch,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {}

    captured: dict[str, object] = {}

    def fake_request(request_method: str, url: str, **kwargs) -> FakeResponse:
        captured["method"] = request_method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.request(
        method,
        path,
        headers={"Authorization": "Bearer product-test-token"},
        json=payload,
    )

    assert response.status_code < 400, response.text
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"
    assert captured["headers"]["x-byq-actor-principal"] == "product-user"


def test_product_research_task_creation_owns_identity_fields(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "product-user")
    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"task_id": "task_1", "owner_principal": "product-user"}

    def fake_request(method: str, url: str, **kwargs) -> FakeResponse:
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(product_api.httpx, "request", fake_request)
    client = TestClient(main.app)
    response = client.post(
        "/api/product/research/tasks",
        headers={"Authorization": "Bearer product-test-token"},
        json={"title": "Momentum research", "objective": "Evaluate the signal"},
    )

    assert response.status_code == 201
    assert captured["method"] == "POST"
    assert str(captured["url"]).endswith("/v1/research/tasks")
    assert captured["json"]["owner_principal"] == "product-user"
    assert captured["headers"]["x-byq-owner-principal"] == "product-user"
    assert set(captured["json"]) == {
        "owner_principal", "title", "objective", "trace_id", "idempotency_key",
    }

    invalid = client.post(
        "/api/product/research/tasks",
        headers={"Authorization": "Bearer product-test-token"},
        json={"title": "bad", "objective": "bad", "owner_principal": "other-user"},
    )
    assert invalid.status_code == 422

    stable_headers = {"Authorization": "Bearer product-test-token", "x-idempotency-key": "stable-task-request-1"}
    body = {"title": "Momentum research", "objective": "Evaluate the signal"}
    assert client.post("/api/product/research/tasks", headers=stable_headers, json=body).status_code == 201
    original_request = dict(captured["json"])
    assert client.post("/api/product/research/tasks", headers=stable_headers, json=body).status_code == 201
    assert captured["json"] == original_request
    monkeypatch.setenv("BYQ_PRODUCT_WORKSPACE_ID", "workspace_other")
    assert client.post("/api/product/research/tasks", headers=stable_headers, json=body).status_code == 201
    assert captured["json"]["idempotency_key"] != original_request["idempotency_key"]
    for invalid_key in ("tiny", "bad key with spaces", "界" * 12, "x" * 97):
        assert client.post("/api/product/research/tasks", headers={**stable_headers, "x-idempotency-key": invalid_key.encode("utf-8")}, json=body).status_code == 422


def test_handoff_uses_authenticated_product_read_boundary(monkeypatch):
    monkeypatch.setattr(product_api, 'PRODUCT_TOKEN', 'product-test-token')
    calls = []
    monkeypatch.setattr(product_api, '_backend_request', lambda method, path, **kwargs:
                        calls.append((method, path, kwargs)) or {'state': 'needs_permission'})
    client = TestClient(main.app)
    path = '/api/product/research/tasks/task_one/handoff'
    assert client.get(path).status_code == 401
    assert calls == []
    result = client.get(path, headers={'Authorization': 'Bearer product-test-token'})
    assert result.status_code == 200
    assert calls[0][0:2] == ('GET', '/v1/research/tasks/task_one/handoff')


def test_historical_demand_product_route_preserves_admin_gate_and_original_key(monkeypatch):
    captured = []
    monkeypatch.setattr(product_api, "_product_principal", lambda request: None)
    user = {"username":"admin", "role":"admin", "_workspace":{"workspace_id":"workspace_admin"}}
    monkeypatch.setattr(product_api, "resolve_user", lambda request: user)
    def backend(method, path, *args, **kwargs):
        captured.append((method, path, kwargs["headers"]))
        return {"state":"not_found"}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "synthetic")
    assert client.post("/api/product/data-center/demands", json={}).status_code == 202
    assert captured[-1][1] == "/v1/agent/data-demands"
    assert captured[-1][2]["x-byq-workspace-id"] == "workspace_admin"
    assert client.get("/api/product/data-center/demands/by-key/index-snapshot-v1:000300.SH:20210815").status_code == 200
    assert captured[-1][0] == "GET" and "/by-key/" in captured[-1][1]
    user["role"] = "user"
    count = len(captured)
    assert client.post("/api/product/data-center/demands", json={}).status_code == 403
    assert len(captured) == count


def test_ml_training_cancel_forwards_trusted_browser_context_without_agent_grant(monkeypatch) -> None:
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    monkeypatch.setattr(product_api, "PRODUCT_PRINCIPAL", "phase12-browser-owner")
    run_id = "mlrun_" + "a" * 32
    calls: list[dict[str, object]] = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append({"method": method, "path": path, "payload": payload, "headers": headers})
        return {"training_run": {"training_run_id": run_id, "status": "cancelled"}}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    response = TestClient(main.app).post(
        f"/api/product/ml/training-runs/{run_id}/cancel",
        headers={"Authorization": "Bearer product-test-token"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["training_run"]["training_run_id"] == run_id
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["path"] == f"/v1/research/ml/training-runs/{run_id}/cancel"
    assert calls[0]["payload"] is None
    forwarded = calls[0]["headers"]
    assert isinstance(forwarded, dict)
    assert forwarded["x-byq-owner-principal"] == "phase12-browser-owner"
    assert forwarded["x-byq-actor-principal"] == "phase12-browser-owner"
    assert forwarded["x-byq-session-id"] == "browser"
    assert forwarded["x-byq-dsh-run-id"] == "browser"


def test_ml_options_only_forwards_optional_pool_reference_with_trusted_identity(monkeypatch):
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "product-test-token")
    calls = []
    def backend(method, path, payload=None, *, headers=None):
        assert method == "GET" and payload is None
        assert headers["x-byq-owner-principal"] == "product-user"
        calls.append(path)
        return {"schema_version": "ml-options.v1", "tasks": [], "pools": []}
    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    headers = {"Authorization": "Bearer product-test-token"}
    assert client.get("/api/product/ml/options", headers=headers).status_code == 200
    assert calls[-1] == "/v1/research/ml/options"
    assert client.get("/api/product/ml/options?pool_id=stock_pool_test&owner=other",
                      headers=headers).status_code == 200
    assert calls[-1] == "/v1/research/ml/options?pool_id=stock_pool_test"
    assert client.get(
        "/api/product/ml/options?pool_id=stock_pool_test&horizon_sessions=7",
        headers=headers,
    ).status_code == 200
    assert calls[-1] == "/v1/research/ml/options?pool_id=stock_pool_test&horizon_sessions=7"
    assert client.get(
        "/api/product/ml/options?horizon_sessions=21", headers=headers,
    ).status_code == 422
    assert client.get(
        "/api/product/ml/options?pool_id=stock_pool_test&mode=walk_forward&horizon_sessions=10"
        "&validation_mode=rolling&train_sessions=100&validation_sessions=20&step_sessions=25"
        "&folds=3&purge_sessions=10&embargo_sessions=2",
        headers=headers,
    ).status_code == 200
    assert calls[-1] == (
        "/v1/research/ml/options?pool_id=stock_pool_test&horizon_sessions=10&mode=walk_forward"
        "&validation_mode=rolling&train_sessions=100&validation_sessions=20&step_sessions=25"
        "&folds=3&purge_sessions=10&embargo_sessions=2"
    )


def test_research_sync_group_and_policy_routes_project_exact_browser_request(monkeypatch):
    identity = {"user_id": "user_operator", "username": "operator", "role": "user",
                "research_sync_groups": ["operations"]}
    monkeypatch.setattr(product_api, "resolve_user", lambda request: identity)
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: {})
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "gateway-proof-" * 3)
    calls = []

    def backend(method, path, *, payload=None, headers=None, **options):
        calls.append((method, path, payload, headers, options))
        return {"accepted": True}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "isolated-browser-session")
    assert client.get("/api/product/data-center/research-sync-requests").status_code == 403
    assert client.get("/api/product/data-center/research-sync-requests?view=operations").status_code == 200
    change = {"revision": 0, "paused": True, "max_active": 1, "reason": "isolated fixture"}
    route = "/api/product/data-center/research-sync-controls/index_daily"
    assert client.put(route, json=change).status_code == 200
    assert calls[-1][1:3] == ("/v1/data-center/research-sync-controls/index_daily", change)
    assert calls[-1][3]["x-byq-owner-user-id"] == "user_operator"

    stop = "/api/product/data-center/research-sync-requests/datarepair_1/stop"
    payload = {"attempt": 1, "reason": "capacity"}
    assert client.post(stop, json=payload).status_code == 200
    assert calls[-1][:3] == ("POST", "/v1/data-center/research-sync-requests/datarepair_1/stop", payload)

    # The membership mutation reaches a distinct Backend admin gate with the human identity.
    assignment = {"groups": ["research"], "expected_groups": ["operations"], "reason": "isolated fixture"}
    assert client.put("/api/product/admin/users/user_target/research-sync-groups", json=assignment).status_code == 200
    assert calls[-1][1:3] == ("/v1/users/user_target/research-sync-groups", assignment)
    identity["research_sync_groups"] = ["research"]
    assert client.put(route, json=change).status_code == 403
    assert client.post(stop, json=payload).status_code == 403


def test_fund_catalog_shared_reads_and_trusted_admin_writes(monkeypatch):
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "s" * 48)
    user = {"username": "reader", "user_id": "reader_id", "role": "user",
            "_workspace": {"workspace_id": "workspace_reader"}}
    monkeypatch.setattr(product_api, "resolve_user", lambda _: user)
    seen = []

    def backend(method, path, payload=None, **kw):
        assert kw["headers"]["authorization"] == "Bearer " + "s" * 48
        seen.append((method, path, kw["headers"]["x-byq-actor-role"], kw.get("params")))
        return {}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    client.cookies.set(product_api.SESSION_COOKIE, "reader_session")
    base = "/api/product/data-center/fund-catalog"
    assert client.get(base + "?market=E&category=ETF").status_code == 200
    assert seen[-1] == ("GET", "/v1/data/fund-catalog", "user", {"market": "E", "category": "ETF"})
    for suffix in ("/123456.OF", "/123456.OF/managers"):
        assert client.get(base + suffix).status_code == 200
    assert client.get(base + "/bad%3Fcode").status_code == 422
    assert client.get(base + "/sync").status_code == 403
    for suffix in ("/sync", "/123456.OF/managers"):
        assert client.post(base + suffix, json={}, headers={"x-byq-actor-role": "admin"}).status_code == 403
    assert len(seen) == 3
    user["role"] = "admin"
    assert client.post(base + "/sync", json={"mode": "full"}).status_code == 202
    assert client.post(base + "/123456.OF/managers").status_code == 200
    assert seen[-1][:3] == ("POST", "/v1/data/fund-catalog/123456.OF/managers", "admin")
    assert client.get(base + "/1234567.OF").status_code == 200
    assert client.post(base + "/1234567.OF/managers").status_code == 422
    assert client.post(base + "/sync", json={}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    client.cookies.clear()
    assert client.get(base).status_code == 401


def test_lifecycle_quality_requires_user_session_and_forwards_only_read(monkeypatch):
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "g" * 48)
    user = {"username": "reader", "user_id": "reader_id", "role": "user",
            "_workspace": {"workspace_id": "workspace_reader"}}
    monkeypatch.setattr(product_api, "resolve_user", lambda _: user)
    seen = []

    def backend(method, path, payload=None, **kw):
        seen.append((method, path, kw["headers"]["x-byq-actor-role"], kw["params"]))
        return {}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    path = "/api/product/data-center/lifecycle-quality?dataset=stocks"
    assert client.get(path).status_code == 401
    client.cookies.set(product_api.SESSION_COOKIE, "reader_session")
    assert client.get(path, headers={"x-byq-actor-role": "admin"}).status_code == 200
    assert client.post(path).status_code == 405
    assert seen == [("GET", "/v1/data/lifecycle-quality", "user", {"dataset": "stocks"})]
