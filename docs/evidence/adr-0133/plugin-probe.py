"""Build upstream Typert artifacts and test the candidate PDF overlay in a disposable offline container."""
import json
from pathlib import Path
import runpy
import subprocess

if not __debug__:
    raise RuntimeError("qualification requires assertions")

HERE = Path(__file__).resolve().parent
probe = runpy.run_path(str(HERE / "requalify-acp.py"))
preset = runpy.run_path(str(HERE / "preset_probe.py"))
recipe = preset["patch_for"](preset["candidate_roles"](), "delegate-market-research")
patch = recipe["patch"]
old = "file:///opt/byq/runtime/byq-pdf-read.js"
if patch.count(old) != 1:
    raise ValueError("PDF plugin source drift")
patch = patch.replace(old, "file:///tmp/byq-runtime/byq-pdf-read.js")
recipe["patch"] = patch
judgment_source = (probe["PROFILES"] / "byq-research-judgment.patch.yml").read_text()
judgment = probe["candidate"](judgment_source, "judgment")
mounts = [(probe["BYQ"] / "runtime", "/opt/byq/runtime"),
          (probe["BYQ"] / "skills", "/opt/dsh/bundles/dsh-byq/skills"),
          (HERE / "acp-session-probe.mjs", "/probe.mjs"),
          (HERE / "probe-policy.mjs", "/probe-policy.mjs"),
          (HERE / "loopback.mjs", "/loopback.mjs"),
          (HERE / "pdf-network.mjs", "/evidence/pdf-network.mjs"),
          (HERE / "pdf-plugin.test.mjs", "/evidence/pdf-plugin.test.mjs"),
          (HERE / "plugin-build.sh", "/evidence/plugin-build.sh")]
cmd = ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none",
       "--cap-drop", "ALL", "--cap-add", "SETUID", "--cap-add", "SETGID", "--security-opt", "no-new-privileges", "--user", "0",
       "-e", "DSH_HOME=/tmp/dsh", "-e", "HOME=/tmp", "-e", "BYQ_PROBE_POLICY=/probe-policy.mjs"]
for path, target in mounts:
    cmd.extend(["-v", f"{path.resolve(strict=True)}:{target}:ro"])
result = subprocess.run([*cmd, "--entrypoint", "sh", probe["NEW"], "/evidence/plugin-build.sh"],
                        input=json.dumps({"recipe": recipe, "judgment": judgment}), text=True, capture_output=True, timeout=180)
if result.returncode:
    print(result.stderr[-4000:])
    print(result.stdout[-2000:])
    raise SystemExit(result.returncode)
lines = result.stdout.splitlines()
sessions = [json.loads(line) for line in lines if line.startswith("{")]
if len(sessions) != 6:
    raise AssertionError("unexpected probe output count")
for item, role, mode in zip(sessions[:4], ("product", "product", "judgment", "judgment"),
                            ("valid", "invalid", "valid", "invalid")):
    invalid = mode == "invalid"
    assert (item["role"], item["mode"]) == (role, mode)
    assert item["initialized"] and item["created"]
    assert item["bound"] is not invalid and item["identityRejected"] is invalid
    assert item["failures"] == (["byq-acp-mcp-identity"] if invalid else [])
    assert not item["rejectedPersonas"] and not item["missingNetwork"]
    assert ("signed/tools/list" in item["calls"]) is not invalid
    if invalid:
        assert not any(call.startswith("signed/") for call in item["calls"])
summary, session = sessions[4:]
assert summary["entry"] == "delegate-market-research"
assert summary["executed"] == ["byq_market_daily"]
assert summary["denied"] and summary["received"]
assert (session["role"], session["mode"]) == ("product", "presets")
assert session["bound"] and not session["identityRejected"]
assert not session["failures"] and not session["rejectedPersonas"] and not session["missingNetwork"]
assert "signed/tools/call" in session["calls"]
for line in lines:
    if line.startswith("{") or line.startswith("PDF plugin") or line.startswith("generate-typert:"):
        print(line)
