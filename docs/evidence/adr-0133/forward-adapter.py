"""Use the installed BYQ ACP transport and its actual resume/route checks."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, "/app")
from app.compat.dsh_acp import AcpHarness, DshAcpCompatibility, _AcpProcess

from packages.contracts.conversation_rehydration import normalize_conversation_context, rehydrated_prompt

spec = json.load(sys.stdin)
pairs = spec["pairs"]
context = normalize_conversation_context(spec["context"])
capture = list(context)
crash = spec["kill"]
after_close = spec.get("afterClose", False)
cwd = Path.cwd()
patch = Path("/tmp/patch.yml")
env = dict(os.environ)
prior = env.get("BYQ_NATIVE_ROOT_SESSION_ID")
command = ("node", "/opt/dsh-runtime/apps/cli/lib/bin.js", "--profile", "acp", "--patch", str(patch))
transport = _AcpProcess(command, cwd, env)
compat = DshAcpCompatibility()
harness = AcpHarness("opencode-go-chat", "deepseek-v4-flash", patch, cwd, command,
                     env, process=transport)
try:
    transport.start()
    if prior:
        session = compat.resume_session(harness, prior, cwd=cwd)
        assert session == prior
    else:
        session = compat.create_session(harness, cwd=cwd)
    assert not (prior and context)
    for index, (question, answer) in enumerate(pairs):
        events = []
        prompt = rehydrated_prompt(context, question)
        status = compat.prompt(harness, session, prompt, events.append)
        if crash and index == len(pairs) - 1:
            transport.process.kill()
        assert status == "completed"
        replies = [e.params["text"] for e in events if e.method == "byq/assistant_message"]
        assert replies == [answer], "expected exactly one normalized answer"
        if crash or after_close:
            capture.extend([{"role":"user","content":question},
                            {"role":"assistant","content":replies[0]}])
    if not crash:
        compat.close_session(harness, session)
        if after_close:
            transport.process.kill()
finally:
    compat.close(harness)
assert transport.process.returncode == (-9 if crash or after_close else 0)
if after_close:
    assert harness.clean_process_exit is False
print(json.dumps({"answer":replies[0],"session":session,"family":compat.family,"status":status,"capture":capture[-20:]}))
