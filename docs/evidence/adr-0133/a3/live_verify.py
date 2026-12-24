"""Verify browser results against persisted conversation and real MCP ingress."""
import json
import sys
from app.db import connect, create_db_engine, fetch_one

results = json.loads(sys.argv[1])
funds = sys.argv[2:] == ["1"]
assert [r["id"] for r in results] == (["nav", "etf"] if funds else ["close", "compare", "compare-symbols"])
ids = [r["conversation"] for r in results if r["conversation"]]
assert len(ids) == len(set(ids)), "benchmark cases must use distinct conversations"
passed = 0
with connect(create_db_engine()) as conn:
    for result in results:
        row = None
        if result["conversation"]:
            row = fetch_one(conn, """SELECT count(*) AS n
                FROM agent_acp_tool_ingress_observations i
                JOIN agent_runtime_turns t ON t.root_run_id=i.root_run_id
                JOIN product_conversations c ON c.runtime_session_id=t.session_id
                  AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
                  AND c.trace_id=t.trace_id
                WHERE c.conversation_id=:cid AND i.tool_name=:tool
                  AND i.status='settled'
                  AND i.settlement_json->>'outcome'='settled'""",
                {"cid": result["conversation"], "tool": "byq_market_fund_research" if funds else "byq_market_daily"})
        minimum = 1
        tool_count = row["n"] if row else 0
        if result["id"] == "compare-symbols":
            minimum = 2
        tool_evidence = tool_count == 1 if funds else tool_count >= minimum
        success = bool(result["submitted"] and result["correct"] and tool_evidence)
        if funds:
            identity = {"cid": result["conversation"]}
            messages = fetch_one(conn, """SELECT count(*) AS n,
                count(*) FILTER (WHERE role='user') AS prompts,
                count(*) FILTER (WHERE role='assistant') AS answers
                FROM product_conversation_messages WHERE conversation_id=:cid""", identity)
            audit = fetch_one(conn, """SELECT count(DISTINCT r.run_id) AS runs,
                count(*) FILTER (WHERE a.outcome='authorized') AS authorized,
                count(*) FILTER (WHERE a.outcome='success') AS successes
                FROM agent_runs r JOIN product_conversations c
                  ON c.runtime_session_id=r.session_id AND c.workspace_id=r.workspace_id
                  AND c.owner_principal=r.owner_principal AND c.trace_id=r.trace_id
                LEFT JOIN agent_audit a ON a.run_id=r.run_id
                  AND a.action='byq_market_fund_research'
                WHERE c.conversation_id=:cid""", identity)
            print("FUND_EVIDENCE", result["id"], dict(messages), dict(audit))
            assert messages == {"n": 2, "prompts": 1, "answers": 1}
            assert audit == {"runs": 1, "authorized": 1, "successes": 1}
        passed += success
        print("LIVE_VERIFIED "+json.dumps({
            "id":result["id"], "submitted":result["submitted"],
            "answer_matches":result["correct"], "tool_evidence":tool_evidence,
            "tool_count":tool_count, "elapsed_ms":result["elapsed_ms"],
            "failure":result["failure"] or (None if tool_evidence else "missing-tool-evidence"),
            "success":success,
        }))
print(f"LIVE_SUMMARY passed={passed} started={len(results)}")
if funds:
    assert passed == 2
