"""Count durable business results and exact ACP evidence for independent cases."""
import json
import os
import re
import sys
from app.domain_call_admission import _canonical_acp_arguments
from app.db import connect, create_db_engine, execute, fetch_one

assert os.environ["BYQ_DATABASE_URL"]=="postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
cases,results=map(json.loads,sys.argv[1:3])
assert [c["id"] for c in cases]==["factor","strategy","backtest","ml"]
assert len({c["conversation"] for c in cases})==4
if os.getenv("TRAINING_CRASH"):
    cases=cases[-1:]
assert [c["id"] for c in cases]==[r["id"] for r in results]
engine=create_db_engine()
passed=0
with connect(engine) as conn:
    for c,r in zip(cases,results):
        assert c["conversation"]==r["conversation"]
        scope={"task":c["task"],"cid":c["conversation"],"tool":c["action"]}
        task=fetch_one(conn,"""SELECT t.owner_principal,t.workspace_id FROM research_tasks t
            JOIN product_conversations c ON c.conversation_id=t.conversation_id
            WHERE t.task_id=:task AND c.conversation_id=:cid AND t.trace_id=c.trace_id
              AND t.owner_principal=c.owner_principal AND t.workspace_id=c.workspace_id""",scope)
        assert task
        if c["id"]=="factor":
            row=fetch_one(conn,"""SELECT count(*) AS n FROM factor_jobs j JOIN artifacts a
                ON a.artifact_id=j.result_artifact_id AND a.task_id=j.task_id
                WHERE j.task_id=:task AND j.workspace_id=:workspace AND j.owner_principal=:owner
                  AND j.status='completed' AND a.kind='factor_result' AND a.status='validated'
                  AND a.owner_principal=j.owner_principal AND a.workspace_id=j.workspace_id""",
                {**scope,"workspace":task["workspace_id"],"owner":task["owner_principal"]})
        elif c["id"]=="strategy":
            row=fetch_one(conn,"""SELECT count(*) AS n FROM artifacts WHERE task_id=:task
                AND owner_principal=:owner AND kind='strategy_draft' AND status='validated'""",
                {**scope,"owner":task["owner_principal"]})
        elif c["id"]=="backtest":
            row=fetch_one(conn,"""SELECT count(*) AS n FROM backtest_jobs j
                JOIN artifacts a ON a.artifact_id=j.result_artifact_id AND a.task_id=j.task_id
                  AND a.owner_principal=j.owner_principal AND a.workspace_id=j.workspace_id
                  AND a.kind='backtest_result' AND a.status='validated'
                WHERE j.task_id=:task AND j.owner_principal=:owner AND j.status='completed'""",
                {**scope,"owner":task["owner_principal"]})
        else:
            row=fetch_one(conn,"""SELECT count(*) AS n FROM ml_training_runs j
                JOIN ml_training_receipt_watches w ON w.training_run_id=j.training_run_id
                  AND w.workspace_id=j.workspace_id AND w.owner_principal=j.owner_principal
                  AND w.state='confirmed' AND w.idempotency_key=:key
                  AND w.identity_json->>'task_id'=j.task_id
                  AND w.identity_json->>'ml_strategy_artifact_id'=j.ml_strategy_artifact_id
                  AND w.identity_json->>'stock_pool_snapshot_id'=j.stock_pool_snapshot_id
                JOIN agent_approvals a ON a.resource_id=w.watch_id AND a.approval_id=:approval
                  AND a.owner_principal=j.owner_principal AND a.status='approved'
                  AND a.action='byq_ml_training_create' AND a.resource_type='ml_training_submission'
                  AND a.continuation_status='submitted' AND a.execution_outcome='authorized'
                JOIN agent_runs r ON r.run_id=a.run_id AND r.workspace_id=j.workspace_id
                JOIN agent_acp_ml_approval_sources s ON s.watch_id=w.watch_id AND s.root_run_id=r.root_run_id
                JOIN artifacts f ON f.artifact_id=j.feature_artifact_id AND f.task_id=j.task_id
                  AND f.owner_principal=j.owner_principal AND f.workspace_id=j.workspace_id
                  AND f.kind='ml_feature_snapshot' AND f.status='validated'
                JOIN artifacts m ON m.artifact_id=j.model_artifact_id AND m.task_id=j.task_id
                  AND m.owner_principal=j.owner_principal AND m.workspace_id=j.workspace_id
                  AND m.status='validated' AND m.kind IN ('ml_model','ml_model_bundle')
                WHERE j.task_id=:task AND j.workspace_id=:workspace AND j.owner_principal=:owner
                  AND j.status='completed' AND j.feature_artifact_id IS NOT NULL
                  AND j.ml_strategy_artifact_id=:strategy AND j.stock_pool_snapshot_id=:pool
                  AND j.experiment_id IS NULL AND j.idempotency_key=:key""",
                {**scope,"workspace":task["workspace_id"],"owner":task["owner_principal"],
                 "approval":r["approvalId"],"key":c["args"]["idempotency_key"],
                 "strategy":c["args"]["ml_strategy_artifact_id"],"pool":c["args"]["stock_pool_snapshot_id"]})
        if c["id"] in ("factor","strategy"):
            proof=fetch_one(conn,"""SELECT count(*) AS n FROM agent_acp_domain_call_observations o
                JOIN agent_domain_call_claims c ON c.root_run_id=o.root_run_id
                  AND c.task_id=o.task_id AND c.action=o.action
                  AND c.evidence_sequence=o.evidence_sequence
                  AND c.idempotency_key=o.idempotency_key AND c.input_sha256=o.input_sha256
                WHERE o.session_id=(SELECT runtime_session_id FROM product_conversations WHERE conversation_id=:cid)
                  AND o.task_id=:task AND o.action=:tool
                  AND c.status='succeeded' AND c.fresh_resource""",scope)
        elif c["id"]=="ml" and os.getenv("ML_DIRECT_RESULT"):
            proof=fetch_one(conn,"""SELECT count(*) AS n FROM agent_approvals a
                JOIN agent_acp_ml_approval_sources s ON s.watch_id=a.resource_id
                JOIN ml_training_receipt_watches w ON w.watch_id=s.watch_id
                JOIN agent_runs r ON r.run_id=a.run_id AND r.root_run_id=s.root_run_id
                WHERE a.approval_id=:approval AND a.status='approved'
                  AND a.continuation_status='submitted' AND a.continuation_root_id IS NULL
                  AND w.state='confirmed' AND w.identity_json->>'task_id'=:task""",
                {**scope,"approval":r["approvalId"]})
        elif c["id"]=="ml":
            submitted={**c["args"], "agent_approval_id":r["approvalId"]}
            exact=_canonical_acp_arguments(submitted)[0]
            explicit=_canonical_acp_arguments({**submitted,"prepare_only":False})[0]
            proof=fetch_one(conn,"""SELECT count(*) AS n FROM agent_acp_tool_ingress_observations i
                JOIN agent_approvals a ON a.continuation_root_id=i.root_run_id
                  AND a.approval_id=:approval AND a.status='approved'
                WHERE i.tool_name=:tool AND i.origin='root' AND i.arguments_sha256 IN (:exact,:explicit)
                  AND i.status='settled' AND i.settlement_json->>'outcome'='settled'""",
                {**scope,"approval":r["approvalId"],"exact":exact,"explicit":explicit})
        else:
            signal=fetch_one(conn,"""SELECT min(job_id) AS job FROM signal_producer_jobs
                WHERE task_id=:task AND idempotency_key=:key AND strategy_version_artifact_id=:version
                AND stock_pool_snapshot_id=:pool HAVING count(*)=1""",
                {**scope,"key":c["args"]["idempotency_key"],"version":c["args"]["strategy_version_artifact_id"],
                 "pool":c["args"]["stock_pool_snapshot_id"]})
            public_id=signal["job"].replace("signaljob_", "backtesttask_") if signal else None
            digest=_canonical_acp_arguments({"backtest_task_id":public_id})[0]
            proof=fetch_one(conn,"""SELECT count(*) AS n FROM agent_acp_tool_ingress_observations i
                JOIN product_conversations c ON c.runtime_session_id=i.session_id
                  AND c.owner_principal=i.owner_principal AND c.workspace_id=i.workspace_id
                  AND c.trace_id=i.trace_id
                WHERE c.conversation_id=:cid AND i.tool_name='byq_backtest_task_execute'
                  AND i.arguments_sha256=:digest AND i.status='settled'
                  AND i.settlement_json->>'outcome'='settled'""",{**scope,"digest":digest})
        calls=execute(conn,"""SELECT tool_name,status,settlement_json->>'outcome' AS outcome,count(*) AS n
            FROM agent_acp_tool_ingress_observations WHERE session_id=(
                SELECT runtime_session_id FROM product_conversations WHERE conversation_id=:cid)
            GROUP BY tool_name,status,settlement_json->>'outcome' ORDER BY tool_name,status""",scope)
        diagnostics=[{"tool":x["tool_name"],"status":x["status"],
                      "outcome":x["outcome"] if isinstance(x["outcome"],str) and re.fullmatch(r"[a-z_]{1,64}",x["outcome"]) else None,
                      "count":x["n"]} for x in calls]
        claims=execute(conn,"""SELECT o.action,c.status,c.result_json->>'reason' AS reason,count(*) AS n
            FROM agent_acp_domain_call_observations o
            LEFT JOIN agent_domain_call_claims c ON c.root_run_id=o.root_run_id
              AND c.task_id=o.task_id AND c.action=o.action AND c.evidence_sequence=o.evidence_sequence
            WHERE o.session_id=(SELECT runtime_session_id FROM product_conversations WHERE conversation_id=:cid)
              AND o.task_id=:task GROUP BY o.action,c.status,c.result_json->>'reason'
            ORDER BY o.action,c.status""",scope)
        domain_diagnostics=[{"tool":x["action"],"status":x["status"],
            "failure_type":x["reason"] if isinstance(x["reason"],str) and re.fullmatch(r"[a-z_]{1,64}",x["reason"]) else None,
            "count":x["n"]} for x in claims]
        writes=fetch_one(conn, """SELECT count(*) AS n FROM (
            SELECT task_id FROM factor_jobs WHERE task_id=:task
            UNION ALL SELECT task_id FROM artifacts WHERE task_id=:task AND kind='strategy_draft' AND :case='strategy'
            UNION ALL SELECT task_id FROM backtest_jobs WHERE task_id=:task
            UNION ALL SELECT task_id FROM ml_training_runs WHERE task_id=:task) actual""",
            {**scope,"case":c["id"]})
        business_completed=bool(writes["n"]==1 and row["n"]==1 and proof["n"])
        direct_ml = c["id"] == "ml" and bool(os.getenv("ML_DIRECT_RESULT"))
        answer_success=bool(not direct_ml and r["answerConfirmed"] and business_completed and r["submitted"] and r["persisted"]
                            and (c["id"]!="ml" or r["approvalStatus"]=="submitted"))
        # Direct ML completes without a second model answer. Keep answer
        # confirmation separate from the business completion criterion.
        direct_business_success=bool(direct_ml
            and business_completed and r["submitted"] and r["persisted"] and r["approvalStatus"]=="submitted")
        success=answer_success or direct_business_success
        audit=execute(conn,"""SELECT a.outcome,count(*) AS n FROM agent_audit a
            JOIN agent_runs r ON r.run_id=a.run_id
            JOIN product_conversations c ON c.runtime_session_id=r.session_id
              AND c.owner_principal=r.owner_principal AND c.workspace_id=r.workspace_id
              AND c.trace_id=r.trace_id
            WHERE c.conversation_id=:cid AND a.action=:tool
            GROUP BY a.outcome ORDER BY a.outcome""",scope)
        stages=execute(conn,"""SELECT 'signal' AS stage,status,error_code FROM signal_producer_jobs WHERE task_id=:task
            UNION ALL SELECT 'backtest',status,error_code FROM backtest_jobs WHERE task_id=:task
            UNION ALL SELECT 'training',status,error_code FROM ml_training_runs WHERE task_id=:task
            UNION ALL SELECT 'watch',state,NULL FROM ml_training_receipt_watches WHERE identity_json->>'task_id'=:task""",scope)
        for item in audit+stages:
            for k,v in item.items():
                if isinstance(v,str) and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}",v):
                    item[k]="redacted"
        passed+=success
        print("COMPLEX_VERIFIED "+json.dumps({"id":c["id"],"submitted":r["submitted"],
            "persisted":r["persisted"],"answer_confirmed":r["answerConfirmed"],
            "business_completed":business_completed,"answer_success":answer_success,
            "writes":writes["n"],"approval":r["approvalStatus"],"completed_results":row["n"],"successful_proofs":proof["n"],
            "elapsed_ms":r["elapsed_ms"],"failure":r["failure"] or
                ("missing-business-result" if not row["n"] else "missing-proof" if not proof["n"] else "unconfirmed-answer" if not r["answerConfirmed"] and not (c["id"]=="ml" and os.getenv("ML_DIRECT_RESULT")) else "duplicate-write" if writes["n"]!=1 else None),
            "tools":diagnostics,"domain_calls":domain_diagnostics,"audit":audit,"jobs":stages,"success":success}))
print(f"COMPLEX_SUMMARY passed={passed} started={len(cases)}")
engine.dispose()

if os.getenv("TRAINING_CRASH"):
    assert passed == 1
