"""Exercise the trusted Gateway control plane in the disposable namespace."""
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from app.research import ResearchStore

def control(path, body=None, headers=None):
    request = Request("http://127.0.0.1:" + path,
                      json.dumps(body).encode() if body is not None else None,
                      {"Content-Type": "application/json", **(headers or {})})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def await_adapter():
    for _ in range(60):
        try:
            identity = control("8400/internal/runtime/authority")
            assert identity["status"] == "ready"
            return identity["boot_id"]
        except OSError:
            time.sleep(0.25)
    raise TimeoutError("Adapter authority unavailable")


def assignment(ctx, run, task, role, resource, action="assign", credential=None, denied=None):
    headers = {key: value for key, value in ctx.items() if key.startswith("x-byq-")}
    if credential is None:
        credential = os.environ["BYQ_GATEWAY_SERVICE_TOKEN"]
    headers["Authorization"] = "Bearer " + credential
    try:
        reply = control("8000/internal/acp/task-assignments/" + run, {
            "boot_id": ctx["x-byq-runtime-boot-id"], "task_id": task, "role_id": role,
            "resource": resource, "action": action}, headers)
    except HTTPError as error:
        assert error.code == denied, (error.code, error.read()[:140])
    else:
        assert not denied and reply == {"run_id": run, "status": "assigned" if action != "withdraw" else "withdrawn"}


def exercise(store, setup, sign, allowed, fenced, read, expect_denial, child_run, role, call):
    state = Path("/tmp/probe-state.json")
    from resources import seed

    def specialist(token, resource, permit):
        tool, args = resource
        response = call(token, tool, **args)
        if not permit:
            expect_denial(response, "acp_ingress_observation_unavailable")
            return
        error, data = response
        assert not error, response
        if tool == "byq_market_daily":
            assert len(data["data"]) == 1 and data["data"][0]["close"] == 10.5, data
            assert data["provenance"]["live_provider_called"] is False
        else:
            target = args.get("job_id") or args.get("training_run_id") or args["entity_id"]
            assert target in json.dumps(data), data
        print("PASS assigned resource", role, tool, sys.argv[1])

    boot = await_adapter()
    gateway = {"Authorization": "Bearer " + os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]}
    prefix = "8000/internal/runtime-authority/"
    if sys.argv[1] == "cancelled":
        a, child, task, *_, resource = json.loads(state.read_text())
        current = sign({**a, "x-byq-runtime-boot-id": boot}, {**child, "runtime_boot_id": boot})
        allowed(current, task, a)
        specialist(current, resource, True)
        research = ResearchStore()
        try:
            research.transition("research_task", task, "cancelled", "cancel-adapter-task")
        finally:
            research.close()
        fenced(current, task)
        specialist(current, resource, False)
        print("PASS research cancellation blocks access and automatically revokes the task grant")
        return
    receipt = control(prefix + "boot", {
        "schema_version": "byq-runtime-authority-boot.v1", "boot_id": boot}, gateway)["receipt"]
    epoch = receipt["authority_epoch"]
    assert receipt["boot_id"] == boot

    def bearer(ctx, identity):
        return sign({**ctx, "x-byq-runtime-boot-id": boot}, {**identity, "runtime_boot_id": boot})

    if sys.argv[1] == "first":
        a, child, task = setup("adapter-a")
        b, other, foreign = setup("adapter-b")
        peer = child_run(store, a, child["root_run_id"], child["native_root_session_id"], uuid4().hex)
        denied = child_run(store, a, child["root_run_id"], child["native_root_session_id"], uuid4().hex)
        wrong_role = child_run(store, a, child["root_run_id"], child["native_root_session_id"], uuid4().hex)
        other_role = "strategy_researcher" if role != "strategy_researcher" else "market_researcher"
        assigned = seed(role, a, task)
        other_assigned = seed(role, b, foreign)
        fenced(bearer(a, child), task)
        specialist(bearer(a, child), assigned, False)
        for who, target, assigned_role in [(denied, foreign, role), (wrong_role, task, other_role)]:
            assignment(a, who["agent_run_id"], target, assigned_role, assigned, denied=401)
        assignment(a, child["agent_run_id"], task, role, assigned, credential="", denied=401)
        for ctx, who, resource in [(a, child, task), (a, peer, task), (b, other, foreign)]:
            assignment(ctx, who["agent_run_id"], resource, role, assigned if resource == task else other_assigned)
            allowed(bearer(ctx, who), resource, ctx)
        specialist(bearer(a, child), assigned, True)
        if role != "market_researcher":
            specialist(bearer(a, child), other_assigned, False)
        fenced(bearer(a, wrong_role), task)
        fenced(bearer(a, denied), foreign)
        fenced(bearer(a, child), foreign)
        research = ResearchStore()
        try:
            extra = research.create_task({"owner_principal": a["x-byq-owner-principal"],
                "title": "Other task in same conversation", "objective": "Check task isolation",
                "trace_id": a["x-byq-trace-id"], "idempotency_key": "second-task"},
                trusted_context={k.removeprefix("x-byq-").replace("-", "_"): v
                                 for k, v in a.items()})["task_id"]
        finally:
            research.close()
        assert extra != task
        fenced(bearer(a, child), extra)
        assignment(a, child["agent_run_id"], extra, role, assigned, denied=409)
        assignment(a, peer["agent_run_id"], task, role, assigned, action="withdraw")
        assignment(a, peer["agent_run_id"], task, role, assigned, denied=401)
        fenced(bearer(a, peer), task)
        allowed(bearer(a, child), task, a)
        specialist(bearer(a, peer), assigned, False)
        state.write_text(json.dumps([a, child, task, peer, b, other, foreign, epoch, extra, role, wrong_role, assigned]))
        print("PASS real Adapter boot, automatic activation, foreign assignment denied, peer revoked")
        return

    a, child, task, peer, b, other, foreign, previous_epoch, extra, saved_role, wrong_role, assigned = json.loads(state.read_text())
    assert role == saved_role
    old_boot = child["runtime_boot_id"]
    assert old_boot != boot and previous_epoch < epoch
    assignment(a, child["agent_run_id"], task, role, assigned, denied=401)
    root = child["root_run_id"]
    old = sign(a, child)
    fenced(old, task)
    fenced(bearer(a, child), task)
    scope = {k: a[k] for k in ("x-byq-owner-principal", "x-byq-workspace-id",
                               "x-byq-session-id", "x-byq-trace-id")}
    result = control(prefix + f"roots/{root}/transfer", {
        "schema_version": "byq-runtime-root-authority-transfer.v1",
        "previous_boot_id": old_boot, "previous_authority_epoch": previous_epoch,
        "boot_id": boot, "authority_epoch": epoch}, {**gateway, **scope})["receipt"]
    assert result["status"] == "transferred"
    specialist(bearer(a, child), assigned, True)
    specialist(bearer(a, peer), assigned, False)
    specialist(old, assigned, False)
    allowed(bearer(a, child), task, a)
    fenced(bearer(a, child), extra)
    fenced(bearer(a, wrong_role), task)
    fenced(old, task)
    fenced(bearer(a, peer), task)
    fenced(bearer(b, other), foreign)
    print("PASS Adapter restart, explicit transfer, automatic recovery without reviving revoked grant", role)
