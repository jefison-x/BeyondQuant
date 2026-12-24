"""Install qualification-only files inside the candidate build."""
import hashlib
import json
from pathlib import Path

base = Path("/opt/byq/profiles")
for name in ("byq-product", "byq-research-judgment"):
    patch = base / (name + ".patch.yml")
    identity = base / (name + ".identity.json")
    descriptor = json.loads(identity.read_text())
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()
    if descriptor["patch_sha256"] != digest:
        raise RuntimeError("candidate profile digest mismatch")
    descriptor.update(profile=name + "-acp-0.3.0-rc.4-qualification",
                      composition_hash="sha256:" + digest)
    identity.write_text(json.dumps(descriptor, indent=2) + "\n")
runtime = Path("/opt/byq/runtime/byq-pdf-read.js")
source = runtime.read_text()
old = 'load("@deepseek-ai/dsh-web-fetch-http/src/network.ts")'
if source.count(old) != 1:
    raise RuntimeError("PDF import drift")
runtime.write_text(source.replace(old, 'import("./pdf-network.mjs")'))
# Qualification copy of the Adapter and runner code uses a separate family.
# The production source and its authoritative validation remain untouched.
files = {
    Path("/opt/byq/acp_product_runner/server.py"): [
        ("639ed015397290b3745d163aafe02ffee4aa3f84", "22a53e17f6b4c38096bfa655da76c46f2f9887b3"),
        ("dsh-v0.2.0-rc.2-acp", "dsh-v0.3.0-rc.4-acp")],
    Path("/opt/byq/acp_judgment_runner/server.py"): [
        ("639ed015397290b3745d163aafe02ffee4aa3f84", "22a53e17f6b4c38096bfa655da76c46f2f9887b3")],
    Path("/app/app/runtime.py"): [
        ("dsh-v0.2.0-rc.2", "dsh-v0.3.0-rc.4"),
        ("639ed015397290b3745d163aafe02ffee4aa3f84", "22a53e17f6b4c38096bfa655da76c46f2f9887b3")],
    Path("/app/app/compat/__init__.py"): [("dsh-v0.2.0-rc.2-acp", "dsh-v0.3.0-rc.4-acp")],
    Path("/app/app/compat/dsh_acp.py"): [("dsh-v0.2.0-rc.2-acp", "dsh-v0.3.0-rc.4-acp")],
}
for path, changes in files.items():
    source = path.read_text()
    for before, after in changes:
        if before not in source:
            raise RuntimeError(f"qualification source drift: {path.name}")
        source = source.replace(before, after)
    path.write_text(source)

# Keep native addon extraction out of non-executable temporary directories.
for name, end in (
    ("acp_product_runner", "\n\nclass ProductSlotServer"),
    ("acp_judgment_runner", "\n\n_CLEANUP_RECEIPT_SCHEMA"),
):
    path = Path("/opt/byq") / name / "server.py"
    source = path.read_text()
    start = source.index("def _minimal_child_environment(")
    stop = source.index(end, start)
    block = source[start:stop]
    if block.count("    return result") != 1:
        raise RuntimeError("child environment source drift")
    block = block.replace("    return result", '    result["NARB_DISABLE_NATIVE_CACHE"] = "1"\n    return result')
    path.write_text(source[:start] + block + source[stop:])
