"""Route private Gateway HTTP to the disposable service sockets."""
import os
import asyncio
import uvicorn
import threading
from app import main
from app.main import app


# Observe the caller without triggering a tick or changing scheduling decisions.
post = main._adapter_post


backend_request = main._backend_request


def observed_backend_request(method, path, *args, **kwargs):
    if os.getenv("DIRECT_TRAINING") and path == "/internal/acp/approved-training/dispatch":
        if not os.path.exists("/traces/cut"):
            with open("/traces/cut", "x"):
                pass
            threading.Event().wait(120)
            raise TimeoutError("fault injection did not terminate Gateway")
        os.write(1, b"DIRECT_TRAINING_DISPATCH\n")
    return backend_request(method, path, *args, **kwargs)


main._backend_request = observed_backend_request


def observed_post(path, *args, **kwargs):
    # Count submissions before transport. The rc2 upgrade sample may resolve
    # a lost HTTP reply through prompts/reconcile. Completion is independently
    # attested by the Adapter receipt, slot, persisted answer and Gateway trace.
    if (os.getenv("TRAINING_CRASH") and not os.getenv("DIRECT_TRAINING") and path.endswith("/prompt")
            and kwargs["payload"]["idempotency_key"].startswith("approval-continuation-")
            and not os.path.exists("/traces/cut")):
        with open("/traces/cut", "x"):
            pass
        threading.Event().wait(120)
        raise TimeoutError("fault injection did not terminate Gateway")
    if path.endswith("/prompt"):
        timer = threading.current_thread() is main.task_continuation_delivery.thread
        if os.getenv("A3_REPAIR") or os.getenv("A3_VERIFY_SUBMISSIONS"):
            key = kwargs["payload"]["idempotency_key"]
            os.write(1, f"PROBE_SUBMIT {key}\n".encode())
        os.write(1, b"PROMPT_ATTEMPT timer\n" if timer else b"PROMPT_ATTEMPT other\n")
    reply = post(path, *args, **kwargs)
    if path.endswith("/prompt"):
        if os.getenv("A3_REPAIR") or os.getenv("A3_VERIFY_SUBMISSIONS"):
            os.write(1, f"PROBE_REPLY {key}\n".encode())
        os.write(1, b"AUTO_PROMPT timer\n" if timer else b"AUTO_PROMPT other\n")
    return reply


main._adapter_post = observed_post


async def forward(reader, writer, target):
    try:
        upstream, peer = await asyncio.open_unix_connection(target)
    except OSError:
        writer.close()
        return

    async def pump(source, dest):
        try:
            while data := await source.read(65536):
                dest.write(data)
                await dest.drain()
        finally:
            dest.close()
    await asyncio.gather(pump(reader, peer), pump(upstream, writer), return_exceptions=True)


def restore_registered():
    # Qualification-only startup for the registered migrated conversations.
    # Resolve the Gateway's durable registration, not the synthetic job file.
    delivery = main.task_continuation_delivery
    paths = sorted(delivery.root.glob("*.continuation.json"))
    assert paths
    for path in paths:
        restore_one(delivery._read_context(path))
    print("COLD_RESTORE_OK", len(paths), flush=True)


def restore_one(context):
    main.require_runtime_authority()
    session = main._restore_product_session(context["conversation_id"],
        main.Principal(subject=context["owner"]), context["workspace_id"],
        # Ordinary opener performs the authenticated first migration. The
        # settled-only reconciliation path requires an existing rc4 binding.
        force_recovery=True)
    assert session.session_id == context["session_id"] and session.trace_id == context["trace_id"]
    events = main.trace_store.read(session.session_id)
    assert events[-1]["kind"] == "session.reattached"
    assert events[-2]["kind"] == "session.closed"
    assert events[-1]["sequence"] == events[-2]["sequence"] + 1


async def start():
    api = await asyncio.start_server(lambda r,w: forward(r,w,"/api/backend.sock"), "127.0.0.1", 8000)
    runtime = await asyncio.start_server(lambda r,w: forward(r,w,"/rt/adapter.sock"), "127.0.0.1", 8400)
    async with api, runtime:
        if not os.getenv("A3_REPAIR"):
            await asyncio.to_thread(restore_registered)
        await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8100)).serve()


asyncio.run(start())
