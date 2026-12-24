"""Isolated synthetic ML approval contract fixture. No model or comparison run."""
import hashlib
import json
import os
from datetime import date, timedelta
from sqlalchemy import text
from fastapi.testclient import TestClient
from app import main
from uuid import uuid4
from tests.test_acp_domain_call_proof import _open_root, _bind, _observe_tool, _settle_tool
from app.db import create_db_engine
from tests.test_ml_strategy import valid_strategy_v2
from tests.workspace_helpers import trusted_agent_context, trusted_product_agent_context

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
owner = "ml-contract-owner"
session = "ml-contract-session"
trace = "ml-contract-trace"
human = trusted_agent_context(owner)
agent = trusted_product_agent_context(owner, actor=f"byq-product-agent-{session}",
    session_id=session, trace_id=trace, dsh_run_id="ml-contract-dsh-run")
conversation = main.conversation_store.create(owner, session, trace)
engine = create_db_engine()
symbols = ["000001.SZ", "000002.SZ", "000003.SZ", "600001.SH", "600002.SH", "600003.SH"]
days = [(date(2024, 1, 1) + timedelta(days=i)) for i in range(244)]
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
engine = create_db_engine()
with engine.begin() as conn:
    conn.execute(text("""INSERT INTO security_master_snapshots
        (snapshot_id,provider,endpoint,dataset_id,request_fingerprint,statuses_json,row_count,retrieved_at,requested_by)
        VALUES ('sms_complex','tushare','stock_basic','synthetic','complex','["L"]',:n,now(),'isolated')"""),
        {"n":len(symbols)})
    conn.execute(text("""INSERT INTO security_master_snapshot_members
        (snapshot_id,symbol,local_symbol,name,exchange,list_status,list_date,asset_type,content_sha256)
        VALUES ('sms_complex',:symbol,:local,:symbol,:exchange,'L','19910101','stock',:sha)"""),
        [{"symbol":s,"local":s[:6],"exchange":"SZSE" if s.endswith("SZ") else "SSE","sha":sha(s)} for s in symbols])
    conn.execute(text("""INSERT INTO market_trading_sessions
        (trade_date,exchange,is_open,previous_open_date,data_source,request_fingerprint,retrieved_at,content_sha256,updated_at)
        VALUES (:day,'SSE',:open,:prev,'tushare','complex',now(),:sha,now())"""),
        [{"day":d.strftime("%Y%m%d"),"open":d.weekday()<5,
          "prev":next((x.strftime("%Y%m%d") for x in reversed(days[:i]) if x.weekday()<5),None),
          "sha":sha(str(d))} for i,d in enumerate(days)])
    rows=[]
    for i,d in enumerate(days):
        if d.weekday() >= 5: continue
        for j,s in enumerate(symbols):
            close=10 + j + i*.013 + ((i*(j+3))%11)*.021
            rows.append({"symbol":s,"day":d.strftime("%Y%m%d"),"close":close,"prev":close-.02,
                         "high":close+.3,"low":close-.3,"up":close*1.1,"down":close*.9,"sha":sha(str((s,d)))})
    conn.execute(text("""INSERT INTO market_daily_bars
        (symbol,trade_date,open,high,low,close,volume,amount,adjust,asset_type,data_source,
         content_sha256,provenance_json,imported_at)
        VALUES (:symbol,:day,:close,:high,:low,:close,1000,10000,'none','stock','tushare',:sha,'{}',now())"""),rows)
    conn.execute(text("""INSERT INTO market_daily_status
        (symbol,trade_date,is_suspended,pre_close,up_limit,down_limit,data_source,provenance_json,content_sha256,updated_at)
        VALUES (:symbol,:day,FALSE,:prev,:up,:down,'tushare','{}',:sha,now())"""),rows)
    conn.execute(text("""INSERT INTO market_adjustment_factors
        (symbol,trade_date,adj_factor,data_source,provenance_json,content_sha256,updated_at)
        VALUES (:symbol,:day,1,'tushare','{}',:sha,now())"""),rows)
    conn.execute(text("""INSERT INTO market_session_supplement_completeness
        (trade_date,adjustment_complete,corporate_actions_complete,factor_row_count,
         corporate_action_row_count,content_sha256,provenance_json,verified_at)
        VALUES (:day,TRUE,TRUE,:count,0,:sha,'{}',now())"""),
        [{"day":d.strftime("%Y%m%d"),"count":len(symbols),"sha":sha(str(d))}
         for d in days if d.weekday()<5])
engine.dispose()
client = TestClient(main.app)
def post(path, data, headers):
    response = client.post(path, json=data, headers=headers)
    assert response.status_code in (200, 201, 202), (path, response.status_code, response.text[:300])
    return response.json()
task = post("/v1/research/tasks", {"owner_principal": owner, "title": "ML contract",
    "objective": "Synthetic approval contract", "trace_id": trace, "idempotency_key": "ml-contract-task"},
    agent)
context = {**human, "x-byq-trace-id": trace}
version = post("/v1/research/ml/strategies/versions", {"task_id": task["task_id"],
    "strategy": valid_strategy_v2(), "trace_id": trace, "idempotency_key": "ml-contract-version"}, context)
vid = version["artifact"]["artifact_id"]
post("/v1/research/ml/strategies/approvals", {"task_id": task["task_id"], "ml_strategy_artifact_id": vid,
    "decision": "approved", "trace_id": trace, "idempotency_key": "ml-contract-strategy-approval"}, context)
pool = post("/v1/paper/pools", {"name": "ML contract pool", "pool_type": "custom",
    "symbols": symbols, "idempotency_key": "ml-contract-pool"}, context)["pool"]
payload = {"task_id": task["task_id"], "ml_strategy_artifact_id": vid,
    "stock_pool_snapshot_id": pool["current_snapshot_id"], "trace_id": trace, "idempotency_key": "ml-contract-training"}
store = main.agent_store
agent["x-byq-runtime-boot-id"] = store.rotate_runtime_authority(uuid4().hex)["boot_id"]
root, identity = _open_root(store, agent, "ml-contract-run", str(uuid4()), role_id="ml_researcher")
_bind(store, agent, identity)
prepared = {k:v for k,v in payload.items() if k != "trace_id"}
ingress = _observe_tool(store, agent, identity, "byq_ml_training_create", {**prepared, "prepare_only":True})
watch = post("/v1/research/ml/training-submissions", {**payload, "prepare_only": True}, agent)["receipt_watch"]
assert watch["state"] == "prepared"
_settle_tool(store, agent, identity, ingress)
request = {"run_id": identity["agent_run_id"], "action": "byq_ml_training_create",
    "reason": "One synthetic CPU training", "resource_type": "ml_training_submission",
    "resource_id": watch["watch_id"], "idempotency_key": "ml-contract-approval"}
ingress = _observe_tool(store, agent, identity, "byq_agent_approval_request", request)
grant = store.create_approval(request, trusted_owner=owner, trusted_actor=agent["x-byq-actor-principal"],
    trusted_session_id=session, trusted_dsh_run_id=agent["x-byq-dsh-run-id"],
    trusted_boot_id=agent["x-byq-runtime-boot-id"])
_settle_tool(store, agent, identity, ingress)
print(json.dumps({"conversation": conversation["conversation_id"], "session": session, "trace": trace,
    "approval": grant["approval_id"], "watch": watch["watch_id"], "payload": payload, "agent": agent}))
