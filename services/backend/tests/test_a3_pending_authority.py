"""A3 persisted ACP authority transfer with an in-flight business operation."""
import json
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from app.agent_research import AgentConflict, AgentResearchStore
from app.conversation_catalog import ConversationCatalogStore
from app.db import execute
from app.research import ResearchStore
from tests.test_acp_domain_call_proof import (
    _assign_validation, _bind, _child, _context, _create_task, _open_root, _scope,
)

pytestmark = pytest.mark.skipif(not os.environ.get("BYQ_DATABASE_URL"), reason="isolated PostgreSQL required")

CHILD = """
import json, sys
from app.agent_research import AgentResearchStore, AgentConflict
from tests.test_acp_domain_call_proof import _scope
args = json.load(sys.stdin)
store = AgentResearchStore()
try:
    ctx, root = args['ctx'], args['root']
    if args['op'] == 'transfer':
        new = store.rotate_runtime_authority(args['new_boot'])
        old = args['old']
        receipt = store.transfer_runtime_root_authority(root,
            previous_boot_id=old['boot_id'], previous_authority_epoch=old['authority_epoch'],
            boot_id=new['boot_id'], authority_epoch=new['authority_epoch'],
            owner_principal=ctx['x-byq-owner-principal'], workspace_id=ctx['x-byq-workspace-id'],
            session_id=ctx['x-byq-session-id'], trace_id=ctx['x-byq-trace-id'])
        result = {'new': new, 'receipt': receipt}
    else:
        old_observation = args['observation']
        try:
            store.observe_acp_domain_call(old_observation,
                trusted_scope=_scope(ctx, root, boot_id=args['old_boot']))
        except AgentConflict:
            old_fenced = True
        else:
            old_fenced = False
        observation = {**old_observation, 'mcp_request_id': args['new_request'],
                       'runtime_boot_id': ctx['x-byq-runtime-boot-id']}
        receipt = store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root))
        claim = store.claim_domain_call(observation['action'], observation['arguments'],
            **args['claim_scope'], trusted_acp_observation_id=receipt['mcp_request_id'])
        result = {'old_fenced': old_fenced, 'claim': claim}
    print(json.dumps(result, default=str))
finally:
    store.close()
"""


def invoke(**payload):
    process = subprocess.run([sys.executable, "-c", CHILD], input=json.dumps(payload),
                             capture_output=True, text=True, timeout=45, check=True)
    return json.loads(process.stdout)


def test_rotated_authority_fences_late_old_identity_and_keeps_unknown_write():
    ctx = _context("a3-pending")
    catalog, research, store = ConversationCatalogStore(), ResearchStore(), AgentResearchStore()
    try:
        old = store.rotate_runtime_authority(uuid4().hex)
        ctx["x-byq-runtime-boot-id"] = old["boot_id"]
        native = str(uuid4())
        root, identity = _open_root(store, ctx, "a3-pending-" + uuid4().hex, native)
        _bind(store, ctx, identity)
        child = _child(store, ctx, root, native, "a3-child-" + uuid4().hex)
        _bind(store, ctx, child)
        task = _create_task(ctx, catalog, research, "a3-pending-" + uuid4().hex)
        _assign_validation(store, ctx, child, task["task_id"])
        arguments = {"task_id": task["task_id"], "agent_run_id": child["agent_run_id"],
                     "idempotency_key": "a3-unknown-write", "strategy": {"code": "synthetic"}}
        observation = {"schema_version": "byq-acp-domain-call-observe.v1",
            "mcp_request_id": uuid4().hex, "root_run_id": root, "runtime_boot_id": old["boot_id"],
            "native_agent_session_id": child["native_agent_session_id"],
            "action": "byq_strategy_validate", "arguments": arguments}
        receipt = store.observe_acp_domain_call(observation, trusted_scope=_scope(ctx, root))
        claim_scope = {"trusted_owner": ctx["x-byq-owner-principal"],
            "trusted_workspace": ctx["x-byq-workspace-id"], "trusted_session_id": ctx["x-byq-session-id"],
            "trusted_trace_id": ctx["x-byq-trace-id"], "trusted_generation": ctx["x-byq-dsh-run-id"],
            "trusted_root": root, "trusted_boot_id": old["boot_id"]}
        claim = store.claim_domain_call("byq_strategy_validate", arguments, **claim_scope,
            trusted_acp_observation_id=receipt["mcp_request_id"])
        assert claim["state"] == "claimed"
        with store._transaction() as connection:
            execute(connection, "UPDATE agent_domain_call_claims SET status='executing' WHERE claim_id=:id",
                    {"id": claim["claim_id"]})
        # Each invoke runs in a fresh process, sharing only PostgreSQL state.
        store.close()
        transfer = invoke(op="transfer", ctx=ctx, root=root, old=old, new_boot=uuid4().hex)
        assert transfer["receipt"]["status"] == "transferred"
        assert transfer["new"]["authority_epoch"] > old["authority_epoch"]
        new_boot = transfer["new"]["boot_id"]
        new_ctx = {**ctx, "x-byq-runtime-boot-id": new_boot}
        recovered = invoke(op="recover", ctx=new_ctx, root=root, observation=observation,
            old_boot=old["boot_id"], new_request=uuid4().hex,
            claim_scope={**claim_scope, "trusted_boot_id": new_boot})
        assert recovered == {"old_fenced": True, "claim": {"state": "unknown"}}
        reopened = AgentResearchStore()
        try:
            count = reopened._fetch_one("""SELECT count(*) AS count FROM agent_domain_call_claims
                WHERE root_run_id=:root AND task_id=:task AND idempotency_key='a3-unknown-write'
                  AND status='executing'""", {"root": root, "task": task["task_id"]})
            assert count["count"] == 1
        finally:
            reopened.close()
    finally:
        store.close()
        research.close()
        catalog.close()
