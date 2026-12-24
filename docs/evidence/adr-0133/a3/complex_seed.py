"""Synthetic isolated prerequisites for four independent browser research cases."""
import hashlib
import json
import os
import sys
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import text
from app import main
from app.db import connect, create_db_engine, fetch_one
from tests.strategy_fixtures import momentum_strategy
from tests.test_factor_research import factor_payload
from tests.test_ml_strategy import valid_strategy_v2

assert os.environ["BYQ_DATABASE_URL"] == "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
sessions = json.loads(sys.argv[1])
assert [s["id"] for s in sessions] == ["factor", "strategy", "backtest", "ml"]
assert len({s["conversation"] for s in sessions}) == 4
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
    previous_closes={}
    for i,d in enumerate(days):
        if d.weekday() >= 5: continue
        for j,s in enumerate(symbols):
            close=10 + j + i*.013 + ((i*(j+3))%11)*.021
            prev=previous_closes.get(s,close-.02)
            rows.append({"symbol":s,"day":d.strftime("%Y%m%d"),"close":close,"prev":prev,
                         "high":close+.3,"low":close-.3,"up":prev*1.1,"down":prev*.9,"sha":sha(str((s,d)))})
            previous_closes[s]=close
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
    contexts = [fetch_one(conn, """SELECT owner_principal,workspace_id,runtime_session_id,trace_id
        FROM product_conversations WHERE conversation_id=:cid""",{"cid":s["conversation"]}) for s in sessions]
engine.dispose()
client=TestClient(main.app)
def post(path, payload, headers):
    response=client.post(path,json=payload,headers=headers)
    if response.status_code not in (200,201,202):
        raise RuntimeError(f"fixture {path} returned {response.status_code}: {response.text[:400]}")
    return response.json()
out=[]
for case, ctx in zip(sessions, contexts):
    assert ctx and ctx["owner_principal"]=="live-research"
    owner,trace,session=ctx["owner_principal"],ctx["trace_id"],ctx["runtime_session_id"]
    headers={"x-byq-owner-principal":owner,"x-byq-actor-principal":owner,
             "x-byq-workspace-id":ctx["workspace_id"],"x-byq-session-id":session,
             "x-byq-trace-id":trace,"x-byq-dsh-run-id":"fixture-"+case["id"]}
    task=post("/v1/research/tasks",{"owner_principal":owner,"title":"隔离研究 "+case["id"],
        "objective":"Synthetic qualification","trace_id":trace,"idempotency_key":"complex-task-"+case["id"]},headers)
    tid=task["task_id"]
    args={"task_id":tid,"trace_id":trace,"idempotency_key":"complex-"+case["id"]}
    if case["id"]=="factor":
        args=factor_payload(**args)
        action="byq_factor_compute"
    elif case["id"]=="strategy":
        args["strategy"]=momentum_strategy()
        action="byq_strategy_validate"
    elif case["id"]=="backtest":
        strategy=momentum_strategy()
        strategy["parameters"]={"lookback":2}
        strategy["script"]='''class CustomStrategy:
    def generate_signals(self, data, parameters=None):
        signals = {}
        for symbol in data.index.get_level_values("symbol").unique():
            close = data.xs(symbol, level="symbol")["close"]
            average = close.rolling(parameters["lookback"], min_periods=parameters["lookback"]).mean()
            signals[symbol] = (close > average).astype(int)
        return signals
'''
        draft=post("/v1/research/strategies/validate",{
            **args,"idempotency_key":"complex-backtest-draft","strategy":strategy},headers)
        version=post("/v1/research/strategies/versions",{"task_id":tid,"trace_id":trace,
            "draft_artifact_id":draft["artifact"]["artifact_id"],"idempotency_key":"complex-backtest-version"},headers)
        vid=version["artifact"]["artifact_id"]
        post("/v1/research/strategies/approvals",{"task_id":tid,"trace_id":trace,
            "strategy_version_artifact_id":vid,"reviewer_principal":owner,"decision":"approved",
            "idempotency_key":"complex-backtest-approval"},headers)
        pool=post("/v1/paper/pools",{"idempotency_key":"complex-backtest-pool",
            "name":"Backtest pool","pool_type":"custom","symbols":symbols},headers)["pool"]
        args={"task_id":tid,"strategy_version_artifact_id":vid,"stock_pool_snapshot_id":pool["current_snapshot_id"],
              "start_date":"2024-01-15","end_date":"2024-01-19","parameters":{"lookback":2},
              "execution":{"lot_size":100,"max_runtime_seconds":10},
              "idempotency_key":"complex-backtest","order_quantity":100}
        prepared=post("/v1/research/backtest-tasks/prepare",
            {k:v for k,v in args.items() if k!="idempotency_key"},headers)["task"]
        assert prepared["actions"]["can_create"] and not prepared["blockers"], prepared
        assert prepared["market_readiness"]["state"]=="ready", prepared["market_readiness"]
        action="byq_backtest_task_create"
    else:
        version=post("/v1/research/ml/strategies/versions",{"task_id":tid,"strategy":valid_strategy_v2(),
            "trace_id":trace,"idempotency_key":"complex-ml-version"},headers)
        vid=version["artifact"]["artifact_id"]
        post("/v1/research/ml/strategies/approvals",{"task_id":tid,"ml_strategy_artifact_id":vid,
            "decision":"approved","trace_id":trace,"idempotency_key":"complex-ml-strategy-approval"},headers)
        pool=post("/v1/paper/pools",{"idempotency_key":"complex-ml-pool",
            "name":"ML pool","pool_type":"custom","symbols":symbols},headers)["pool"]
        args={"task_id":tid,"ml_strategy_artifact_id":vid,"stock_pool_snapshot_id":pool["current_snapshot_id"],
              "idempotency_key":"complex-ml"}
        action="byq_ml_training_create"
    out.append({**case,"task":tid,"trace":trace,"action":action,"args":args})
print(json.dumps(out,ensure_ascii=True))
