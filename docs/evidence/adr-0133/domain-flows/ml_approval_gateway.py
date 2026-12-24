"""Real decision and timer. Interrupt before dispatch, race and lose the first ACK."""
from concurrent.futures import ThreadPoolExecutor
import httpx
import os
import json
import sys

from fastapi.testclient import TestClient
from app import main

fixture = json.loads(sys.argv[1])
scope = dict(approval_id=fixture["approval"], owner_principal="ml-contract-owner",
             workspace_id=fixture["agent"]["x-byq-workspace-id"], conversation_id=fixture["conversation"],
             session_id=fixture["session"], trace_id=fixture["trace"])
path_dispatch = "/internal/acp/approved-training/dispatch"
headers = {"authorization": "Bearer " + os.environ["BYQ_GATEWAY_SERVICE_TOKEN"]}
def dispatch(body, auth=headers):
    return httpx.post(os.environ["BYQ_BACKEND_URL"] + path_dispatch, headers=auth, json=body, timeout=25)

def forbid(*args, **kwargs):
    raise AssertionError("model access after approval")
main._adapter_post = main.require_runtime_authority = main._product_session = forbid
calls = []
def interrupt(method, path, body, **kwargs):
    assert path == path_dispatch and body == scope
    calls.append(path)
    raise main.HTTPException(503, "interrupted")
main._backend_request = interrupt
client = TestClient(main.app)
login = client.post("/api/auth/login", json={"username": "ml-contract-owner", "password": "test-password-123"})
assert login.status_code == 200, (login.status_code, login.text[:200])
path = "/api/product/approvals/" + fixture["approval"] + "/decision"
result = client.post(path, json={"decision": "approved", "rationale": "Synthetic contract review"})
assert result.status_code == 200, (result.status_code, result.text[:300])
approval = result.json()["approval"]
assert approval["status"] == "approved" and approval["continuation_status"] == "queued" and calls == [path_dispatch]
assert dispatch(scope, {}).status_code in (401, 403)
assert dispatch({**scope, "idempotency_key": "replacement"}).status_code == 422
for key in ("owner_principal", "workspace_id", "conversation_id", "trace_id", "session_id"):
    assert dispatch({**scope, key: "other"}).status_code == 403, key

def set_policy(mode):
    human = {**fixture["agent"], "x-byq-actor-principal": scope["owner_principal"]}
    response = httpx.put(os.environ["BYQ_BACKEND_URL"] + "/v1/users/agent-policy",
        headers=human, json={"automation_enabled": True, "default_decision_mode": mode,
                             "request_id": "approval-test-" + mode})
    assert response.status_code == 200, response.text[:200]

set_policy("auto_deny")
denied = dispatch(scope)
assert denied.status_code == 403 or (denied.status_code == 200 and denied.json()["state"] == "blocked")
set_policy("manual")
print("PASS policy denial after approval prevents dispatch before restoration")

context = dict(owner=scope["owner_principal"], **{k:scope[k] for k in
    ("workspace_id", "session_id", "conversation_id", "trace_id")})
ids = []
def concurrent(method, path, body, **kwargs):
    assert path == path_dispatch and body == scope
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(lambda _: dispatch(body, kwargs["headers"]), range(3)))
    for response in responses:
        assert response.status_code == 200, (response.status_code,response.text[:300])
        assert response.json()["state"] == "submitted", response.json()
        ids.append(response.json()["training_run_id"])
    raise main.HTTPException(503, "lost response after commit")
main._backend_request = concurrent
try:
    main._reconcile_research_receipts(context)
except main.HTTPException as exc:
    assert exc.status_code == 503
assert len(ids) == 3 and len(set(ids)) == 1
main._backend_request = forbid
main._reconcile_research_receipts(context)
replay = client.post(path, json={"decision": "approved", "rationale": "Synthetic contract review"})
assert replay.status_code == 200 and replay.json()["approval"]["continuation_status"] == "submitted"
print("PASS approved ML dispatch: no Adapter, denied invalid scopes, three concurrent deliveries, lost ACK and replay")
