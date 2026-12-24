"""Disposable A3 synthetic market data. No external provider calls.

The actual Agent/MCP submits the demand between seed and complete. Only the
upstream market import is simulated here. Readiness and settlement use the
ordinary Backend stores and persisted rows.
"""
import json
from pathlib import Path
import sys

from app.conversation_catalog import ConversationCatalogStore
from app.market_readiness import MarketReadinessStore
from tests.workspace_helpers import trusted_agent_context
from tests.test_market_scoped_data import _import_calendar

path = Path("/ledger/job.json")
symbol, day = "600036.SH", "20241118"
if sys.argv[1] == "seed":
    ctx = trusted_agent_context("slot-owner", session_id="slot-a3", trace_id="trace-a3")
    catalog = ConversationCatalogStore()
    readiness = MarketReadinessStore()
    calendar = _import_calendar([day])
    try:
        conv = ({"conversation_id": "new"} if sys.argv[2:] == ["browser"] else
                catalog.create("slot-owner", "slot-a3", "trace-a3"))
        readiness._execute("""INSERT INTO security_master_snapshots
            (snapshot_id,provider,endpoint,dataset_id,request_fingerprint,statuses_json,row_count,
             retrieved_at,requested_by) VALUES ('sms_a3','tushare','stock_basic','dataset',
             'request','["L"]',1,now(),'a3-fixture')""")
        readiness._execute("""INSERT INTO security_master_snapshot_members
            (snapshot_id,symbol,local_symbol,name,exchange,list_status,list_date,asset_type,content_sha256)
            VALUES ('sms_a3',:symbol,'600036','合成标的','SSE','L','20230101','stock',:sha)""",
            {"symbol": symbol, "sha": "a" * 64})
        data = {"session_id":"slot-a3", "trace_id":"trace-a3", "owner_principal":"slot-owner",
                "workspace_id":ctx["x-byq-workspace-id"], "conversation":conv["conversation_id"]}
        path.write_text(json.dumps(data))
        print(data["workspace_id"])
    finally:
        catalog.close()
        readiness.close()
        calendar.close()
elif sys.argv[1] == "complete":
    from repair_worker import complete
    complete()
elif sys.argv[1] == "verify":
    from app.data_demand import DataDemandStore
    store = DataDemandStore()
    try:
        row, = store._execute("""SELECT status,reason,source_root_id,dispatch_root_id
            FROM research_data_continuations""", {})
        assert row["status"] == "succeeded" and row["reason"] == "verified_answer_persisted", row
        assert row["source_root_id"] != row["dispatch_root_id"]
        print("PASS one verified answer persisted for the original data demand")
    finally:
        store.close()
else:
    raise ValueError("expected seed, complete or verify")
