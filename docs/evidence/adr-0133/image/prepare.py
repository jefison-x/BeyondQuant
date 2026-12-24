"""Generate isolated qualification profiles. Never alters the authoritative manifests."""
import hashlib
import json
from pathlib import Path
import runpy
import sys

HERE = Path(__file__).resolve().parent
EVIDENCE = HERE.parent
sys.path.insert(0, str(EVIDENCE))
probe = runpy.run_path(str(EVIDENCE / "requalify-acp.py"))
preset = runpy.run_path(str(EVIDENCE / "preset_probe.py"))
roles = preset["candidate_roles"]()
product = preset["patch_for"](roles, "parallel", product_slot="--product-slot" in sys.argv, five="--five" in sys.argv)["patch"]
product = product.replace("file:///probe-policy.mjs", "file:///opt/byq/qualification/continuation-policy.mjs" if "--product-slot" in sys.argv else "file:///opt/byq/qualification/probe-policy.mjs")
judgment = probe["candidate"]((probe["PROFILES"] / "byq-research-judgment.patch.yml").read_text(), "judgment")
if "--five" not in sys.argv:
    judgment = judgment.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
out = HERE / "generated"
out.mkdir(exist_ok=True)
for name, patch in [("byq-product", product), ("byq-research-judgment", judgment)]:
    data = patch.encode()
    (out / (name + ".patch.yml")).write_bytes(data)
    original = json.loads((probe["PROFILES"] / (name + ".identity.json")).read_text())
    enabled = set(original.get("enabled_plugin_ids", []))
    groups = probe["read"](patch)
    for group in groups:
        if group.get("disabled") == "true":
            enabled.discard(group["id"])
        for row in group.get("insert", []):
            if row.get("disabled") != "true":
                enabled.add(row["id"])
    # This is the selected configured list. Runtime default plugins are not enumerated.
    descriptor = {"schema_version": "byq-qualification-profile.v1", "profile": name,
                  "release_id": "dsh-v0.3.0-rc.4",
                  "source_commit": "22a53e17f6b4c38096bfa655da76c46f2f9887b3",
                  "patch_sha256": hashlib.sha256(data).hexdigest(),
                  "enabled_plugin_ids": sorted(enabled),
                  "enabled_plugin_ids_scope": "selected-configured-plugins-not-complete-runtime-graph",
                  "scope": "offline-qualification-only"}
    (out / (name + ".identity.json")).write_text(json.dumps(descriptor, indent=2) + "\n")
(out / "deployment.identity.json").write_text(json.dumps({
    "schema_version": "dsh-acp-deployment-identity.v1", "release_id": "dsh-v0.3.0-rc.4",
    "source_commit": "22a53e17f6b4c38096bfa655da76c46f2f9887b3",
    "pnpm_lock_sha256": "e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62"
}, indent=2) + "\n")
