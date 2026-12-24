"""Exercise the three resolved ACP services with isolated volumes and no egress."""
import json
import re
import runpy
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))
module = runpy.run_path(str(root / "tests/architecture/test_dsh_authoritative_build.py"))
tests = module["DshAuthoritativeBuildTests"]()
image = sys.argv[1]
if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or not __debug__:
    raise ValueError("immutable image and enabled assertions required")
project = "byq-rc4-test-" + secrets.token_hex(6)
env = tests._compose_test_environment()
env["COMPOSE_PROJECT_NAME"] = project
env["BYQ_SESSION_ISOLATION_KEY"] = secrets.token_hex(32)
for name in tuple(env):
    if name.endswith(("_SECRET", "_TOKEN", "_KEY")):
        env[name] = secrets.token_hex(32)
env = module["command_environment"](module["load_authoritative_version"](root), env)
config = json.loads(subprocess.check_output(tests._compose_config_command("docker"), env=env))
roles = ("acp-product-runner", "acp-judgment-runner", "runtime-adapter")
services = {name: config["services"][name] for name in roles}
assert len({s["image"] for s in services.values()}) == 1
for service in services.values():
    service.pop("build", None)
    service.pop("depends_on", None)
    service.update(image=image, restart="no")
    assert not service.get("ports") and all(v["type"] == "volume" for v in service["volumes"])
volumes = {v["source"]: config["volumes"][v["source"]] for s in services.values() for v in s["volumes"]}
assert all(v == {"name": v["name"]} and v["name"].startswith(project + "-") for v in volumes.values())
old = project + "-acp-product-sessions"
assert volumes["byq_acp_product_sessions"]["name"] == old
assert volumes["byq_acp_product_sessions_rc4"]["name"] == old + "-rc4"
networks = {name: {"internal": True} for s in services.values() for name in s["networks"]}
with tempfile.TemporaryDirectory() as directory:
    file = Path(directory) / "compose.json"
    file.write_text(json.dumps(dict(services=services, volumes=volumes, networks=networks)))
    def compose(*args, check=True):
        return subprocess.run(["docker","compose","--env-file","/dev/null","-p",project,"-f",str(file),*args],
                              env=env, check=check)
    try:
        subprocess.run(["docker", "volume", "create", "--label", "com.docker.compose.project=" + project,
                        "--label", "com.docker.compose.volume=byq_acp_product_sessions", old], check=True, env=env)
        subprocess.run(["docker", "run", "--rm", "--pull", "never", "--network", "none", "--user", "0:0",
                        "-v", old + ":/retired", "--entrypoint", "touch", image, "/retired/rc2-marker"],
                       check=True, env=env)
        compose("up","-d","--no-build","--pull","never","--wait","--wait-timeout","80",*roles[:2])
        compose("up","-d","--no-build","--pull","never","--wait","--wait-timeout","80",roles[2])
        compose("exec","-T",roles[2],"env","BYQ_ACP_PRODUCT_WORKSPACE_ID="+env["BYQ_ACP_PRODUCT_WORKSPACE_ID"],"sh","-ec", """
test "$(id -u)" = 10002
test -w /var/lib/byq/approval-prompt-receipts
test -w "$DSH_SESSION_ROOT/$BYQ_ACP_PRODUCT_WORKSPACE_ID"
old=/var/lib/byq/dsh-sessions/dsh-v0.2.0-rc.2-acp/$BYQ_ACP_PRODUCT_WORKSPACE_ID
test -f "$old/rc2-marker"
test ! -w "$old"
test ! -e "$DSH_SESSION_ROOT/$BYQ_ACP_PRODUCT_WORKSPACE_ID/rc2-marker"
""")
        print("PASS three healthy ACP roles and separated mounts")
    except Exception:
        compose("logs","--tail","8",check=False)
        raise
    finally:
        compose("down","-v","--timeout","5")
