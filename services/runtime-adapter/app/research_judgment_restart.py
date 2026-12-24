"""Reconcile interrupted dedicated judgments at Adapter startup, without admission."""
from contextlib import contextmanager
import logging
import os
import re
import threading

import httpx

from .research_judgment_entry import judgment_acp_lifecycle_enabled, recover_acp_judgment_root

log = logging.getLogger(__name__)


def _page(adapter, after):
    base = os.environ.get("BYQ_BACKEND_URL", "http://backend:8000").rstrip("/")
    response = httpx.get(
        base + "/internal/research-judgment/recovery-candidates", params={"after": after},
        headers={"authorization": "Bearer " + os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"],
                 "x-byq-runtime-boot-id": adapter.boot_id},
        timeout=5, follow_redirects=False)
    rows = response.raise_for_status().json()["roots"]
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("invalid judgment recovery page")
    return rows


def _recover(adapter, row):
    if (not re.fullmatch("task_[0-9a-f]{32}", row["task_id"])
            or not re.fullmatch("byq-judgment-[0-9a-f]{32}", row["call_identity"])
            or not re.fullmatch("[0-9a-f]{32}", row["runtime_boot_id"])
            or row["runtime_boot_id"] == adapter.boot_id
            or not re.fullmatch("[a-zA-Z0-9_-]+", row["workspace_id"])):
        raise ValueError("invalid prior judgment identity")
    identity = {key: row[key] for key in ("owner_principal", "workspace_id", "actor_principal",
                                          "session_id", "trace_id", "dsh_run_id")}
    headers = {"x-byq-" + key.replace("_", "-"): value for key, value in identity.items()}
    headers.update({"authorization": "Bearer " + os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"],
                    "x-byq-runtime-boot-id": adapter.boot_id})
    adapter.require_current_backend_authority()
    result = recover_acp_judgment_root(
        task_id=row["task_id"], call_identity=row["call_identity"], identity=identity,
        trusted_headers=headers, environment=dict(os.environ), expected_binding=row)
    if not result.get("terminal"):
        raise ValueError("judgment terminal receipt unavailable")


def reconcile_previous_boot(adapter, stop):
    # Advance past unresolved rows so a missing journal cannot block other tenants.
    after = ""
    complete = True
    while not stop.is_set():
        rows = _page(adapter, after)
        if not rows:
            return complete
        for row in rows:
            if stop.is_set():
                return False
            root = row["root_run_id"]
            if not re.fullmatch("[0-9a-f]{32}", root) or root <= after:
                raise ValueError("invalid judgment recovery cursor")
            after = root
            try:
                _recover(adapter, row)
            except Exception:
                complete = False
                log.warning("Prior judgment still awaits verified closure")
    return False


def _startup(adapter, stop):
    # Gateway registers the boot after HTTP startup. Back off while authority,
    # Backend or the old Runner's signed cleanup is not yet available.
    delay = 1
    while not stop.is_set():
        try:
            adapter.require_current_backend_authority()
            # Admission and rotation take the same authority lock. No new
            # previous-boot roots can appear after this boot is registered.
            # Even rows awaiting a cleanup proof are included in the page.
            if reconcile_previous_boot(adapter, stop):
                return
        except Exception:
            log.warning("Judgment restart reconciliation pending")
        stop.wait(delay)
        delay = min(60, delay * 2)


@contextmanager
def restart_reconciliation(adapter):
    if not (judgment_acp_lifecycle_enabled() and os.getenv("BYQ_RUNTIME_JUDGMENT_TOKEN")
            and os.getenv("BYQ_RUNTIME_AUTHORITY_TOKEN")):
        yield
        return
    stop = threading.Event()
    worker = threading.Thread(target=_startup, args=(adapter, stop), daemon=True,
                              name="judgment-reconciliation")
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
