"""A3 durable task recovery across independent Backend clients/processes.

The version labels identify the qualification phases. No DSH process is launched
by these database tests. All state is synthetic in an isolated PostgreSQL DB.
"""
import json
import os
import subprocess
import sys

import pytest

from app.research import ResearchStore
from tests.test_continuation_budget_ledger import setup_granted, close_fixture
from tests.continuation_request_fixtures import confirmed_request_usage

pytestmark = pytest.mark.skipif(not os.environ.get("BYQ_DATABASE_URL"), reason="isolated PostgreSQL required")

# Use separate Python processes so connection pools and in-memory state cannot
# carry the old request across a restart.
CHILD = """
import json, sys
from app.research import ResearchStore
args = json.load(sys.stdin)
store = ResearchStore()
try:
    op = args['op']
    ctx = args['context']
    if op == 'claim':
        result = store.claim_conversation_continuation(args['conversation'], trusted_context=ctx)
    elif op == 'dispatch':
        result = store.claim_continuation_dispatch(args['task'], args['rid'], trusted_context=ctx)
    elif op == 'view':
        result = store.get_continuation_permission(args['task'], trusted_context=ctx)
    elif op == 'complete_job':
        store._execute("UPDATE signal_producer_jobs SET status='completed', result_artifact_id=:artifact, updated_at=now() WHERE job_id=:job",
            {'artifact': args['artifact'], 'job': args['job']})
        result = {'completed': True}
    elif op == 'accept':
        result = store.record_continuation_receipt(args['task'], trusted_context=ctx,
            reservation_id=args['rid'], status='accepted', run_id=args['run'])
    elif op == 'settle':
        result = store.record_continuation_receipt(args['task'], trusted_context=ctx,
            reservation_id=args['rid'], status='settled', request_usage=args['usage'],
            settlement_sha256=args['digest'], outcome='completed')
    else:
        raise ValueError(op)
    print(json.dumps(result, default=str))
finally:
    store.close()
"""


def invoke(fixture, op, **kwargs):
    payload = {"op": op, "context": fixture["context"], "conversation": fixture["conversation"],
               "task": fixture["payload"]["task_id"], **kwargs}
    child = subprocess.run([sys.executable, "-c", CHILD], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=45, check=True)
    return json.loads(child.stdout)


def test_ready_job_after_restart_reserves_once_and_unknown_never_replays(monkeypatch, tmp_path):
    fixture = setup_granted(monkeypatch, tmp_path)
    store, task, ctx = fixture["store"], fixture["payload"]["task_id"], fixture["context"]
    try:
        # Same job identity is still running when the old process disappears.
        fixture["jobs"]._execute("UPDATE signal_producer_jobs SET status='running', result_artifact_id=NULL WHERE job_id=:job",
                                 {"job": fixture["job_id"]})
        assert store.get_task_handoff(task, trusted_context=ctx)["state"] == "waiting_job"
        store.close()
        assert invoke(fixture, "complete_job", job=fixture["job_id"], artifact=fixture["artifact_id"]) == {"completed": True}
        first = invoke(fixture, "claim")
        second = invoke(fixture, "claim")
        rid = first["receipt"]["reservation_id"]
        assert second["receipt"]["reservation_id"] == rid
        assert first["receipt"]["event_key"] == second["receipt"]["event_key"]
        assert invoke(fixture, "dispatch", rid=rid) == {"dispatch": True, "attempt": 1}
        # Simulate lost response after dispatch. A new process must only
        # reconcile this identity and must never submit it again.
        assert invoke(fixture, "dispatch", rid=rid) == {"dispatch": False}
        identity = invoke(fixture, "view")["request_state"]["request_identity"]
        assert identity["reservation_id"] == rid
        assert identity["status"] == "outcome_unknown"
        assert identity["dispatch_attempts"] == 1
        assert invoke(fixture, "dispatch", rid=rid) == {"dispatch": False}
    finally:
        close_fixture(fixture)


def test_late_exact_receipt_settles_once_after_process_restart(monkeypatch, tmp_path):
    fixture = setup_granted(monkeypatch, tmp_path)
    try:
        intent = invoke(fixture, "claim")
        rid = intent["receipt"]["reservation_id"]
        assert invoke(fixture, "dispatch", rid=rid)["dispatch"]
        accepted = invoke(fixture, "accept", rid=rid, run="a" * 32)
        assert accepted["run_id"] == "a" * 32
        assert invoke(fixture, "accept", rid=rid, run="a" * 32) == accepted
        args = dict(rid=rid, usage=confirmed_request_usage(provider_attempts=1), digest="c" * 64)
        settled = invoke(fixture, "settle", **args)
        assert settled["status"] == "settled"
        assert invoke(fixture, "settle", **args) == settled
        assert invoke(fixture, "dispatch", rid=rid) == {"dispatch": False}
        identity = invoke(fixture, "view")["request_state"]["request_identity"]
        assert identity["run_id"] == "a" * 32
        assert identity["dispatch_attempts"] == 1
        assert identity["status"] == "settled"
    finally:
        close_fixture(fixture)
