"""Run only inside business-probe.sh's disposable Backend container."""
import base64
import hmac
import json
import os
import time
from urllib.request import Request, urlopen
from uuid import uuid4

assert __debug__ and os.environ["BYQ_DATABASE_URL"] == (
    "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
)
from app.agent_research import AgentResearchStore
from app.conversation_catalog import ConversationCatalogStore
from app.research import ResearchStore
from tests.test_acp_domain_call_proof import _bind, _context, _create_task, _open_root


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def sign(context, identity):
    claims = {k.removeprefix("x-byq-").replace("-", "_"): v for k, v in context.items()}
    claims.update({k: v for k, v in identity.items() if k not in {"agent_run_id", "parent_run_id"}})
    claims.update(v=1, aud="byq-product-mcp", expires_at=int(time.time()*1000)+120000)
    payload = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.digest(b"isolated-signing-key-2026-research-only", payload, "sha256")
    return f"byq-acp-v1.{encode(payload)}.{encode(signature)}"


def call(token, name, **args):
    body = {"jsonrpc": "2.0", "id": uuid4().hex, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    request = Request("http://127.0.0.1:8300/mcp/v1", json.dumps(body).encode(), {
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with urlopen(request, timeout=15) as response:
        data = response.read().decode()
    if data.startswith("event:"):
        data = next(line[5:] for line in data.splitlines() if line.startswith("data:"))
    result = json.loads(data)["result"]
    text = result["content"][0]["text"]
    assert text.startswith("{"), text[:450]
    assert len(result["content"]) == 1
    if result.get("isError"):
        assert set(result) == {"content", "isError"}, result.keys()
    return bool(result.get("isError")), json.loads(text)


def read(token, task):
    return call(token, "byq_research_get", entity_type="research_task", entity_id=task)


# The fixture selects a role from the Backend catalog, never from MCP input.
from app.agent_research import ROLE_BY_ID

role = os.environ.get("PROBE_ROLE", "strategy_researcher")
assert role in {"market_researcher", "factor_researcher", "strategy_researcher",
                "backtest_analyst", "ml_researcher"}
assert role in ROLE_BY_ID


def child_run(store, ctx, root, parent_native_id, key):
    identity = {"root_run_id": root, "runtime_boot_id": ctx["x-byq-runtime-boot-id"],
        "native_root_session_id": parent_native_id, "native_agent_session_id": str(uuid4()),
        "native_parent_session_id": parent_native_id, "origin": "subagent", "depth": 1}
    # Registration and native binding must cross the actual MCP boundary.
    error, response = call(sign(ctx, identity), "byq_agent_run_start",
                           role_id=role, idempotency_key=key)
    assert not error, response
    run = response["run"]
    assert run["status"] == "active"
    actual = store._fetch_one("SELECT role_id, role_version FROM agent_runs WHERE run_id=:id",
                              {"id": run["run_id"]})
    assert actual == {"role_id": role, "role_version": ROLE_BY_ID[role].version}
    return {**identity, "agent_run_id": run["run_id"], "parent_run_id": parent_native_id}


def setup(label):
    ctx = _context(label)
    native = str(uuid4())
    root, parent = _open_root(store, ctx, uuid4().hex, native)
    _bind(store, ctx, parent)
    child = child_run(store, ctx, root, native, uuid4().hex)
    task = _create_task(ctx, catalog, research, label)["task_id"]
    return ctx, child, task


def allowed(bearer, resource, ctx):
    error, data = read(bearer, resource)
    assert not error and data["task_id"] == resource
    assert data["owner_principal"] == ctx["x-byq-owner-principal"]
    assert data["trace_id"] == ctx["x-byq-trace-id"]
    if os.environ.get("PROBE_ADAPTER") == "1":
        # A task-level read cannot confer a separate resource or mutation.
        unrelated = {
            "market_researcher": ("byq_market_daily", {"ts_code":"600036.SH","trade_date":"20241119"}),
            "factor_researcher": ("byq_factor_job_get", {"job_id":"factorjob_"+"2"*32}),
            "strategy_researcher": ("byq_research_get", {"entity_type":"research_task", "entity_id":"task_"+"5"*32}),
            "backtest_analyst": ("byq_optimization_get", {"job_id":"optimizationjob_"+"3"*32}),
            "ml_researcher": ("byq_ml_training_get", {"training_run_id":"mlrun_"+"4"*32}),
        }
        tool, args = unrelated[role]
        denied(call(bearer, tool, **args), "acp_ingress_observation_unavailable")


def denied(response, reason, code=None):
    expected = {"status": reason}
    if code is not None:
        expected["http_status"] = code
    assert response == (True, {"service": "beyondquant-mcp", "status": "error", "backend": expected}), response


def fenced(bearer, resource):
    denied(read(bearer, resource), "acp_ingress_observation_unavailable")


for port in [8000, 8300]:
    for attempt in range(60):
        try:
            with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2):
                break
        except OSError:
            if attempt == 59:
                raise
            time.sleep(0.5)
store = AgentResearchStore()
catalog = ConversationCatalogStore()
research = ResearchStore()
if os.environ.get("PROBE_ADAPTER") == "1":
    from flow import exercise
    exercise(store, setup, sign, allowed, fenced, read, denied, child_run, role, call)
    raise SystemExit(0)
from flow import assignment
from resources import seed
from tests.test_strategy_artifact import strategy_payload

store.rotate_runtime_authority(uuid4().hex)
ctx = _context("auto-assigned")
native = str(uuid4())
root, parent = _open_root(store, ctx, uuid4().hex, native)
_bind(store, ctx, parent)
historical = _create_task(ctx, catalog, research, "historical")["task_id"]
token = sign(ctx, parent)


def create(key):
    error, result = call(token, "byq_research_task_create", title="Task isolation",
                         objective="Check task provenance", owner_principal="ignored-owner",
                         trace_id="ignored-trace", idempotency_key=key)
    assert not error and "task_id" in result, result
    assert result["owner_principal"] == ctx["x-byq-owner-principal"]
    return result["task_id"]


task = create("automatic-1")
assert store._fetch_one("SELECT count(*) AS n FROM agent_acp_created_tasks WHERE task_id=:task", {"task": task})["n"] == 1
children = []
for role in ("market_researcher", "factor_researcher", "strategy_researcher", "backtest_analyst", "ml_researcher"):
    child = child_run(store, ctx, root, native, uuid4().hex)
    allowed(sign(ctx, child), task, ctx)
    tool, lookup = seed(role, ctx, task)
    if role == "market_researcher":
        denied(call(sign(ctx, child), tool, **lookup), "acp_ingress_observation_unavailable")
        from app.data_demand import DataDemandStore
        from tests.test_data_demand import _payload
        demand_store = DataDemandStore()
        from app import main
        from app.db import execute
        with store._transaction() as conn:
            execute(conn, """INSERT INTO security_master_snapshots
                (snapshot_id,provider,endpoint,dataset_id,request_fingerprint,statuses_json,
                 row_count,retrieved_at,requested_by)
                VALUES ('sms_market','tushare','stock_basic','synthetic','probe','["L"]',1,now(),'probe')""")
            execute(conn, """INSERT INTO security_master_snapshot_members
                (snapshot_id,symbol,local_symbol,name,exchange,list_status,list_date,asset_type,content_sha256)
                VALUES ('sms_market','600036.SH','600036','synthetic','SSE','L','19910101','stock',:hash)""",
                {"hash": "0"*64})
        context = {k[6:].replace("-", "_"): v for k, v in ctx.items()}
        pool = main.paper_store.create_pool({"name": "Market scope", "symbols": [lookup["ts_code"]]},
                                            trusted_owner=context["owner_principal"])
        payload = {**_payload(), "task_id": task, "start_date":"2024-11-18", "end_date":"2024-11-18",
                   "stock_pool_snapshot_id":pool["current_snapshot_id"]}
        scope, requirements = main._data_demand_requirements(payload, context)
        def add_demand(key):
            demand_store.create({**payload, "idempotency_key":key}, context=context, scope=scope,
                                requirements=requirements, repair_request_ids=["repair_1"])
        add_demand("market-proof-1")
        denied(call(sign(ctx, child), tool, **{**lookup, "trade_date":"20241119"}),
               "acp_ingress_observation_unavailable")
    err, data = call(sign(ctx, child), tool, **lookup)
    assert not err and next(reversed(lookup.values())) in json.dumps(data), data
    if role == "market_researcher":
        add_demand("market-proof-2")
        denied(call(sign(ctx, child), tool, **lookup), "acp_ingress_observation_unavailable")
        demand_store.close()
    print("PASS exact resource", role, tool)
    allowed(sign(ctx, child), task, ctx)
    children.append(child)
extra = create("automatic-2")
assert extra != task
for child in children:
    fenced(sign(ctx, child), extra)
    allowed(sign(ctx, child), task, ctx)
print("PASS five signed children auto-assigned one fresh task, never rebound to second task")
role = "strategy_researcher"
child = child_run(store, ctx, root, native, uuid4().hex)
bearer = sign(ctx, child)
fenced(bearer, task)
fenced(bearer, extra)
grant = ["byq_strategy_validate", {"task_id": task}]
assignment(ctx, child["agent_run_id"], task, role, grant)
args = {"agent_run_id": child["agent_run_id"], "task_id": task,
        "trace_id": ctx["x-byq-trace-id"], "idempotency_key": "test-draft-001", "strategy": strategy_payload()}
fenced(bearer, extra)
err, result = call(bearer, "byq_strategy_validate", **args)
assert not err and result["artifact"]["task_id"] == task and result["validation"]["success"], result
artifact = result["artifact"]["artifact_id"]
err, result = call(bearer, "byq_strategy_validate", **args)
assert not err and result["artifact"]["artifact_id"] == artifact, result
denied(call(bearer, "byq_strategy_validate", **{**args, "task_id":extra}), "acp_ingress_observation_unavailable")
assignment(ctx, child["agent_run_id"], task, role, grant, action="withdraw")
denied(call(bearer, "byq_strategy_validate", **args), "acp_ingress_observation_unavailable")
print("PASS ambiguous task denied, explicit validation creates one draft, replay stable, cross-task and withdrawal denied")

from tests.test_factor_research import factor_payload

role = "factor_researcher"
early = sign(ctx, child_run(store, ctx, root, native, uuid4().hex))
fenced(early, historical)
def compute(target):
    error, result = call(token, "byq_factor_compute", agent_run_id=parent["agent_run_id"], **factor_payload(
        task_id=target, trace_id=ctx["x-byq-trace-id"], idempotency_key=uuid4().hex))
    assert not error, result
    return result["job"]["job_id"]

job = compute(historical)
assert store._fetch_one("SELECT fresh_resource FROM agent_domain_call_claims WHERE task_id=:task",
                        {"task": historical})["fresh_resource"]
late = sign(ctx, child_run(store, ctx, root, native, uuid4().hex))
for subject in (early, late):
    allowed(subject, historical, ctx)
    fenced(subject, extra)
    err, result = call(subject, "byq_factor_job_get", job_id=job)
    assert not err and result["job"]["job_id"] == job, result
other = compute(extra)
ambiguous = sign(ctx, child_run(store, ctx, root, native, uuid4().hex))
for target in (historical, task, extra):
    fenced(ambiguous, target)
for subject in (early, late):
    denied(call(subject, "byq_factor_job_get", job_id=other), "acp_ingress_observation_unavailable")
    allowed(subject, historical, ctx)
print("PASS historical task and exact factor job, pre/post-bind, ambiguous receipts and no rebinding")

role = "strategy_researcher"
err, result = call(token, "byq_strategy_validate", **{**args, "agent_run_id": parent["agent_run_id"],
                   "task_id": historical, "idempotency_key": uuid4().hex})
assert not err and result["validation"]["success"], result
reader_run = child_run(store, ctx, root, native, uuid4().hex)
reader = sign(ctx, reader_run)
allowed(reader, historical, ctx)
fenced(reader, task)
denied(call(reader, "byq_strategy_validate", **{**args, "agent_run_id": reader_run["agent_run_id"],
            "task_id": historical, "idempotency_key": uuid4().hex}), "acp_ingress_observation_unavailable")
print("PASS historical strategy receipt confers task read only")

role = "ml_researcher"
manual = child_run(store, ctx, root, native, uuid4().hex)
lookup = ["byq_research_get", {"entity_type":"research_task", "entity_id":extra}]
assignment(ctx, manual["agent_run_id"], extra, role, lookup)
tool, job_args = seed(role, ctx, extra)
denied(call(sign(ctx, manual), tool, **job_args), "acp_ingress_observation_unavailable")
print("PASS explicit task-only permission never expands to late training job")
