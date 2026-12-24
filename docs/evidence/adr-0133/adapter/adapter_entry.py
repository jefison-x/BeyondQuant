"""Isolated A2 entry point. Keep the actual Adapter app, boot and shutdown hooks."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os

import httpx
from app.main import app, adapter
from app.runtime import RuntimeAuthorityUnavailable

if os.environ.get("PROBE_REQUIRE_RC4"):
    identity = adapter.readiness()
    if (adapter._compatibility.family != "dsh-v0.3.0-rc.4-acp"
            or identity["release_id"] != "dsh-v0.3.0-rc.4"
            or identity["runtime_adapter"] != "ready"):
        raise RuntimeError("wrong Adapter qualification identity")
original = app.router.lifespan_context


def reconcile():
    # This capability has no boot rotation, root transfer, or assignment privilege.
    epoch = adapter.require_current_backend_authority()
    payload = {"boot_id": adapter.boot_id, "authority_epoch": epoch}
    response = httpx.post("http://127.0.0.1:8000/internal/qualification/task-grants",
                          headers={"Authorization": "Bearer " + os.environ["PROBE_SYNC_TOKEN"]},
                          json=payload, timeout=2, trust_env=False)
    response.raise_for_status()
    if response.json() != {**payload, "status": "synchronized"}:
        raise ValueError("invalid grant synchronization receipt")


async def run():
    while True:
        try:
            await asyncio.to_thread(reconcile)
        except RuntimeAuthorityUnavailable:
            pass  # New process must wait for Backend authority publication.
        except (httpx.HTTPError, ValueError):
            logging.warning("Task grant synchronization unavailable")
        await asyncio.sleep(0.35)


@asynccontextmanager
async def lifespan(application):
    async with original(application):
        worker = asyncio.create_task(run())
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


app.router.lifespan_context = lifespan
