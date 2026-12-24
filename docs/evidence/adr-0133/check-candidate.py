"""Use only the installed rc4 image for DSH, profiles, plugins and skills."""
from pathlib import Path
import hashlib
import json
import re
import subprocess
import sys

from preset_probe import patch_for, candidate_roles, probe

HERE = Path(__file__).resolve().parent
image = sys.argv[1]
release = sys.argv[2:] == ["--release"]
profiles = probe["BYQ"] / "profiles/acp-0.3.0-rc.4"
if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
    raise ValueError("immutable candidate ID required")


def run(entry, *args, data=""):
    cmd = ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none",
           "--user", "10002:10002", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=32m", "-e", "HOME=/tmp",
           "-e", "BYQ_DSH_RUNTIME_ROOT=/opt/dsh-runtime"]
    for script in ("acp-session-probe.mjs", "loopback.mjs"):
        cmd.extend(["-v", f"{HERE / script}:/{script}:ro"])
    result = subprocess.run([*cmd, "--entrypoint", entry, image, *args], timeout=45,
                            text=True, input=data, capture_output=True)
    if result.returncode or result.stderr.strip():
        raise RuntimeError(f"{entry} failed: {result.stderr[-650:]} {result.stdout[-400:]}")
    return result.stdout


if not __debug__:
    raise RuntimeError("qualification requires assertions")
expected_release = {
    "schema_version": "dsh-acp-deployment-identity.v1",
    "release_id": "dsh-v0.3.0-rc.4",
    "source_commit": "22a53e17f6b4c38096bfa655da76c46f2f9887b3",
    "pnpm_lock_sha256": "e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62",
}
assert json.loads(run("cat", "/opt/byq/releases/deployment.identity.json")) == expected_release
assert run("cat", "/opt/dsh-runtime/.byq-source-commit").strip() == expected_release["source_commit"]
assert run("node", "-v").strip() == "v24.24.0"
run("/usr/bin/python3", "-c", """
import os, runpy, sys
from pathlib import Path
assert os.environ["NARB_DISABLE_NATIVE_CACHE"] == "1"
assert os.environ["NODE_VERSION"] == "24.24.0"
assert os.environ["BYQ_DSH_COMPATIBILITY_RELEASE"] == "dsh-v0.3.0-rc.4-acp"
for name in ("product", "judgment"):
    directory = "/opt/byq/acp_" + name + "_runner"
    sys.path.insert(0, directory)
    runner = runpy.run_path(directory + "/server.py")
    extra = ("OPENCODE_API_KEY", "dummy") if name == "judgment" else ()
    child = runner["_minimal_child_environment"](
        {"NARB_DISABLE_NATIVE_CACHE":"0","BYQ_RUNTIME_AUTHORITY_TOKEN":"dummy"},
        *extra, Path("/tmp/home"), Path("/tmp"), Path("/opt/dsh-runtime"))
    assert child["NARB_DISABLE_NATIVE_CACHE"] == "1"
    assert "BYQ_RUNTIME_AUTHORITY_TOKEN" not in child
""")
files = {
    "/opt/byq/runtime/pdf-network.mjs": HERE / "pdf-network.mjs",
    "/opt/byq/qualification/probe-policy.mjs": HERE / "probe-policy.mjs",
    "/app/adapter_entry.py": HERE / "adapter/adapter_entry.py",
    "/opt/byq/runtime/byq-acp-mcp-identity.js": probe["BYQ"] / "runtime/byq-acp-mcp-identity.js",
}
if release:
    files = {"/opt/byq/runtime/" + name: probe["BYQ"] / "runtime" / name for name in (
        "byq-acp-mcp-identity.js", "byq-product-policy.mjs", "byq-continuation-budget.js",
        "byq-judgment-tool-guard.js", "byq-pdf-read.js", "byq-pdf-extract.js", "pdf-network.mjs",
        "byq-runtime-time-context.js", "package.json")}
    for skill in sorted((probe["BYQ"] / "skills").glob("*/SKILL.md")):
        files[f"/opt/dsh/bundles/dsh-byq/skills/{skill.parent.name}/SKILL.md"] = skill
    for role in ("byq-product", "byq-research-judgment"):
        for suffix in (".patch.yml", ".identity.json"):
            files["/opt/byq/profiles/" + role + suffix] = profiles / (role + suffix)
    for file in ("main.py", "runtime.py", "continuation_budget.py", "session_rc4_migration.py", "compat/dsh_acp.py", "compat/__init__.py"):
        files["/app/app/" + file] = HERE.parents[2] / "services/runtime-adapter/app" / file
    for runner in ("acp_product_runner", "acp_judgment_runner"):
        files[f"/opt/byq/{runner}/server.py"] = HERE.parents[2] / "services" / runner / "server.py"
digests = run("sha256sum", "/opt/dsh-runtime/pnpm-lock.yaml", *files).splitlines()
assert [line.split()[0] for line in digests] == [
    expected_release["pnpm_lock_sha256"], *(hashlib.sha256(p.read_bytes()).hexdigest() for p in files.values())]
for role in ("product", "judgment"):
    source = run("cat", f"/opt/byq/acp_{role}_runner/server.py")
    assert f'PINNED_DSH_COMMIT = "{expected_release["source_commit"]}"' in source
    if role == "product":
        assert "/var/lib/byq/dsh-sessions/dsh-v0.3.0-rc.4-acp" in source
print("PASS installed release, Node, lock, runner pins and BYQ module hashes", flush=True)
if not release and sys.argv[2:] not in ([], ["--product-slot"], ["--unified"], ["--five"]):
    raise ValueError("unexpected profile selection")
five = release or "--five" in sys.argv
unified = five or "--unified" in sys.argv
slot = unified or "--product-slot" in sys.argv
if slot and not release:
    from a3.candidate import guard_bytes
    policy = ((HERE / "a4/policy.mjs").read_text().replace("../probe-policy.mjs", "./probe-policy.mjs")
              if unified else (HERE / "a3/continuation-policy.mjs").read_text())
    assert run("cat", "/opt/byq/qualification/continuation-policy.mjs") == policy
    assert run("cat", "/opt/byq/runtime/byq-continuation-budget.js").encode() == guard_bytes()
    print("PASS installed rc4 continuation guard", flush=True)
recipe = patch_for(candidate_roles(), "parallel", product_slot=slot, five=five)
recipe["patch"] = recipe["patch"].replace("file:///probe-policy.mjs",
    "file:///opt/byq/qualification/continuation-policy.mjs" if slot
    else "file:///opt/byq/qualification/probe-policy.mjs")
judgment = probe["candidate"]((probe["PROFILES"] / "byq-research-judgment.patch.yml").read_text(),
                              "judgment")
if not five:
    judgment = judgment.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
if release:
    recipe["patch"] = (profiles / "byq-product.patch.yml").read_text()
    judgment = (profiles / "byq-research-judgment.patch.yml").read_text()
for role, name, expected in (("product", "byq-product", recipe["patch"]),
                             ("judgment", "byq-research-judgment", judgment)):
    installed = run("cat", "/opt/byq/profiles/" + name + ".patch.yml")
    assert installed == expected, "installed profile differs from qualification input"
    descriptor = json.loads(run("cat", "/opt/byq/profiles/" + name + ".identity.json"))
    assert descriptor["release_id"] == expected_release["release_id"]
    assert descriptor["source_commit"] == expected_release["source_commit"]
    digest = hashlib.sha256(installed.encode()).hexdigest()
    if not release:
        assert descriptor["patch_sha256"] == digest
    assert descriptor["composition_hash"] == "sha256:" + digest
    assert "byq-acp-mcp-identity" in descriptor["enabled_plugin_ids"]
    for mode in (["valid", "invalid", "presets"] if role == "product" else ["valid", "invalid"]):
        data = installed
        if mode == "presets":
            # In this standalone ACP test only, redirect the model transport.
            offline = installed.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
            data = json.dumps({**recipe, "patch": offline, "five": five})
        lines = run("node", "/acp-session-probe.mjs", "/opt/dsh-runtime", role, mode, data=data).splitlines()
        session = json.loads(lines.pop())
        invalid = mode == "invalid"
        assert session["initialized"] and session["created"]
        assert session["identityRejected"] is invalid and session["bound"] is not invalid
        assert session["failures"] == (["byq-acp-mcp-identity"] if invalid else []), session["failures"]
        assert not session["missingNetwork"] and not session["rejectedPersonas"]
        if mode == "presets":
            result = json.loads(lines.pop())
            assert result["signedChildren"] == 2 and result["overlap"] and result["received"]
            assert result["denied"] == 2
        assert not lines
        print("PASS installed ACP", role, mode, flush=True)
run("node", "--input-type=module", "-e", """
import assert from 'node:assert/strict';
import {readdirSync} from 'node:fs';
import {apply, loadPdfSdk} from '/opt/byq/runtime/byq-pdf-read.js';
assert.ok(readdirSync('/opt/dsh/bundles/dsh-byq/skills').length);
const sdk = await loadPdfSdk();
let registered;
await apply({tools:{register(tool){registered=tool;}}});
assert.equal(registered.name,'pdf_read');
await assert.rejects(sdk.network.resolvePublicAddresses('127.0.0.1', AbortSignal.timeout(1000)));
""")
print("PASS installed PDF registration, address guard and skills directory")

if unified:
    from preset_probe import TASKS, READS
    if five and not release:
        assert run("cat", "/opt/byq/qualification/five-policy.mjs") == (HERE / "adapter/five-policy.mjs").read_text()

    # Exercise each narrowly scoped recipe separately. Never union task grants.
    # The on-disk profile remains unchanged and is audited independently below.
    installed_policy = "file:///opt/byq/qualification/continuation-policy.mjs"
    for entry in TASKS:
        single = patch_for(candidate_roles(), entry, product_slot=True, five=five)
        single["patch"] = single["patch"].replace("file:///probe-policy.mjs", installed_policy)
        if five:
            if not release:
                assert single["patch"] == recipe["patch"]
            single.update(patch=offline, five=True, boundRole=candidate_roles()[entry]["role"])
        output = run("node", "/acp-session-probe.mjs", "/opt/dsh-runtime", "product", "presets",
                     data=json.dumps(single))
        result, session = map(json.loads, output.splitlines())
        assert session["bound"] and not session["failures"] and not session["rejectedPersonas"]
        assert result["entry"] == entry and result["received"] and result["denied"]
        expected_tools = {"byq_agent_run_start", "byq_research_get", *READS[entry]} if five else TASKS[entry]
        assert set(result["executed"]) == expected_tools and len(result["executed"]) == len(expected_tools)
        print("PASS isolated ACP recipe", entry, flush=True)
