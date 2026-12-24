"""Verify browser results against persisted conversation and real MCP ingress."""
import json
import os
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
        # Include auxiliary reads, even when the model never requested
        # authorization. Starting from the audit table alone misses those.
        if tool_evidence:
            gaps = fetch_one(conn, """WITH roots AS (
                SELECT DISTINCT t.root_run_id FROM agent_runtime_turns t
                JOIN product_conversations c ON c.runtime_session_id=t.session_id
                  AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
                  AND c.trace_id=t.trace_id WHERE c.conversation_id=:cid
            ), reads AS (
                SELECT i.root_run_id, i.tool_name AS action, count(*) AS n,
                  count(*) FILTER (WHERE i.status='settled'
                    AND i.settlement_json->>'outcome'='settled') AS settled
                FROM agent_acp_tool_ingress_observations i JOIN roots USING(root_run_id)
                WHERE starts_with(i.tool_name, 'byq_market_')
                GROUP BY i.root_run_id, i.tool_name
            ), receipts AS (
                SELECT r.root_run_id, a.action,
                  count(*) FILTER (WHERE a.outcome='authorized') AS authorized,
                  count(*) FILTER (WHERE a.outcome='success') AS successes
                FROM agent_runs r JOIN roots USING(root_run_id)
                JOIN agent_audit a ON a.run_id=r.run_id
                WHERE starts_with(a.action, 'byq_market_')
                GROUP BY r.root_run_id, a.action
            )
            SELECT count(*) AS n FROM reads FULL JOIN receipts USING(root_run_id, action)
            WHERE n IS DISTINCT FROM settled OR n IS DISTINCT FROM authorized
               OR n IS DISTINCT FROM successes""", {"cid": result["conversation"]})
            negative = funds and result["id"] == "nav" and os.getenv("BYQ_TEST_CATALOG_GAP") == "1"
            if negative or (funds and os.getenv("BYQ_TEST_METADATA") == "1"):
                # The negative stub independently requires a 403 with no data.
                # Do not count that transport settlement as a successful read.
                metadata = fetch_one(conn, """SELECT count(*) AS calls,
                    count(*) FILTER (WHERE i.status='settled'
                        AND i.settlement_json->>'outcome'='settled') AS settled,
                    count(a.audit_id) AS verified
                    FROM agent_acp_tool_ingress_observations i
                    JOIN agent_runtime_turns t ON t.root_run_id=i.root_run_id
                    JOIN product_conversations c ON c.runtime_session_id=t.session_id
                      AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
                      AND c.trace_id=t.trace_id
                    LEFT JOIN agent_audit a ON a.run_id=i.agent_run_id AND a.action=i.tool_name
                      AND a.detail_json->'acp_verified_read'->>'mcp_request_id'=i.mcp_request_id
                      AND a.outcome='success'
                    WHERE c.conversation_id=:cid AND i.tool_name=:tool""",
                    {"cid": result["conversation"], "tool": "byq_market_data_capabilities"
                     if result["id"] == "nav" else "byq_market_session_context"})
                print("METADATA_RECEIPT", result["id"], metadata)
                assert metadata == {"calls": 1, "settled": 1, "verified": 0 if negative else 1}
            tool_evidence = gaps == {"n": 1 if negative else 0}
            print("MARKET_RECEIPT_DIFFERENCES", result["id"], gaps["n"], "expected_denials", int(negative))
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
