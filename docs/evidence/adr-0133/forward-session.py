"""Single-direction native ACP history check using disposable offline homes."""
import argparse
import json
from pathlib import Path
import runpy
import re
import subprocess

here = Path(__file__).resolve().parent
old = runpy.run_path(str(here / "requalify-acp.py"))["OLD"]

parser = argparse.ArgumentParser()
parser.add_argument("image")
parser.add_argument("--adapter", action="store_true")
parser.add_argument("--long", action="store_true")
parser.add_argument("--crash", action="store_true")
parser.add_argument("--kill-after-close", action="store_true",
                    help="also kill rc4 after session/close ACK and check a second fresh start")
options = parser.parse_args()
new = options.image
options.crash = options.crash or options.kill_after_close
adapter = options.adapter or options.long or options.crash
extra = 24 if options.long else 0
if not re.fullmatch(r"sha256:[a-f0-9]{64}", new) or new == old:
    raise ValueError("pass the immutable rc4 candidate image ID")
if not __debug__:
    raise RuntimeError("assertions required")


def docker(*args, data=None):
    return subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE,
                          check=True, timeout=180).stdout


def stage(turn, state):
    recover = (options.crash and turn == 2) or (options.kill_after_close and turn == 3)
    image = old if turn == 1 else new
    cid = docker("run", "--pull", "never", "-d", "--network", "none", "--read-only",
        "--user", "10002:10002", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=64m", "-e", "HOME=/tmp", "-e", "NARB_DISABLE_NATIVE_CACHE=1",
        "-v", f"{here}/acp-session-probe.mjs:/probe.mjs:ro",
        "-v", f"{here}/forward-adapter.py:/forward-adapter.py:ro",
        "-v", f"{here}/loopback.mjs:/loopback.mjs:ro",
        "--entrypoint", "sleep", image, "210").decode().strip()
    try:
        patch = docker("exec", cid, "cat", "/opt/byq/profiles/byq-product.patch.yml").decode()
        if turn == 1:
            patch = patch.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
            patch += "\n- id: acp\n  config:\n    provider: opencode-go-chat\n    model: deepseek-v4-flash\n"
        elif not recover:
            docker("exec", "-i", cid, "tar", "-C", "/tmp", "-xf", "-", data=state)
        recipe = {"patch": patch, "forwardTurn": turn, "adapter": adapter, "extra": extra,
                  "crash": options.crash, "postClose": options.kill_after_close,
                  "context": state if recover else []}
        result = docker("exec", "-i", cid, "node", "/probe.mjs", "/opt/dsh-runtime", "product", "presets",
                        data=json.dumps(recipe).encode())
        stats, session = map(json.loads, result.splitlines())
        assert session["created"] == (turn == 1 or recover)
        assert session["bound"]
        if adapter:
            assert session["family"] == ("dsh-v0.2.0-rc.2-acp" if turn == 1 else "dsh-v0.3.0-rc.4-acp")
        else:
            assert not session["identityRejected"]
            assert session["failures"] == (["typert","typert-gateway"] if turn == 1 else []), session["failures"]
        prior = extra + turn - 1
        if recover:
            prior = min(10, prior)
        elif options.crash and turn == 3:
            prior = min(10, extra + 1) + 1
        assert stats == {"turn": turn, "requests": 1 + (extra if turn == 1 else 0),
                         "priorPairs": 0 if turn == 1 else prior}
        print("PASS", "rc2" if turn == 1 else "rc4", stats, flush=True)
        if (options.crash and turn == 1) or (options.kill_after_close and turn == 2):
            assert len(session["capture"]) == min(20, (extra+turn)*2)
            return session["capture"]
        return docker("exec", cid, "tar", "-C", "/tmp", "-cf", "-", "sessions")
    finally:
        docker("rm", "-f", cid)


snapshot = None
for number in range(1, 4):
    snapshot = stage(number, snapshot)
