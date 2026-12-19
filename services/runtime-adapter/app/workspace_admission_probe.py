"""Operator-only, GET-only check of the configured Backend admission path.

Run inside the Adapter with a verified owner and workspace. This does not
reserve a slot, start a process or attempt isolation.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx

from .acp_product_slot_client import ProductRunnerClient, ProductSlotRegistry
from .runtime import RuntimeAdapter, SessionConflict, prebind_digest
from .session_isolation import key


@dataclass(frozen=True)
class _Probe:
    boot_id: str
    _backend_url: str
    _acp_product_slots = True
    # Reuse the same request and response validation without creating an Adapter.
    require_current_backend_authority = RuntimeAdapter.require_current_backend_authority
    _require_group_admission = RuntimeAdapter._require_group_admission


def check(owner: str, workspace: str) -> dict:
    slots = ProductSlotRegistry.from_environment()
    qualified = slots.requires_prebind(workspace)
    reply = httpx.get("http://127.0.0.1:8400/internal/runtime/authority", timeout=2, trust_env=False)
    reply.raise_for_status()
    authority = reply.json()
    if (authority.get("schema_version") != "byq-runtime-adapter-authority.v1"
            or authority.get("status") != "ready"):
        raise ValueError("Adapter unavailable")
    probe = _Probe(authority["boot_id"], os.environ["BYQ_BACKEND_URL"])
    epoch = probe.require_current_backend_authority()
    candidate = SimpleNamespace(owner_principal=owner, workspace_id=workspace,
                                session_id="probe-" + uuid4().hex, trace_id="probe-" + uuid4().hex,
                                authority_epoch=epoch)
    root = uuid4().hex
    options = {}
    if qualified:
        instance = ProductRunnerClient._read_current_instance(slots._resolved(workspace))
        options["runner_identity"] = {
            **{k: instance[k] for k in ("runner_instance_id", "runner_boot_id", "state_generation")},
            "signed_instance_sha256": prebind_digest(instance),
        }
        options["operator_scope"] = dict(
            workspace_id=workspace, owner_principal=owner, session_id=candidate.session_id,
            trace_id=candidate.trace_id, root_run_id=root, runtime_boot_id=probe.boot_id,
            generation_id="generation-" + uuid4().hex, cwd_leaf="root-" + root)
    try:
        probe._require_group_admission(candidate, root, **options)
        status = "allowed"
    except SessionConflict:
        status = "blocked"
    if epoch != probe.require_current_backend_authority():
        raise ValueError("authority changed")
    return {"admission": status, "version": 2 if qualified else 1,
            "isolation_key_configured": key() is not None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--owner", required=True)
    args = parser.parse_args()
    try:
        result = check(args.owner, args.workspace)
    except (KeyError, ValueError, AttributeError, TypeError, OSError, RuntimeError, httpx.HTTPError):
        print(json.dumps({"admission": "unverified"}))
        return 2
    print(json.dumps(result))
    return 0 if result["admission"] == "allowed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
