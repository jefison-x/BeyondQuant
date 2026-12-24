"""Exercise native automatic compaction across the isolated rc2 -> rc4 transition."""
import json
import sys
from pathlib import Path
import subprocess
import re

if not __debug__:
    raise RuntimeError("Assertions required")

here = Path(__file__).resolve().parent
base = here.parent
old = "sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684"
new = "sha256:c09a0d0b323b295c959e9c4e878d9d425ddba2e317f22da07dea39db9a441174"


if sys.argv[1:] == ["--unified"]:
    new = "sha256:601b58302205d3afd6f37022141af2a96aa36aa0e17876ac69ce6947a3aae0ed"
elif len(sys.argv) == 3 and sys.argv[1] == "--release" and re.fullmatch(r"sha256:[a-f0-9]{64}", sys.argv[2]):
    new = sys.argv[2]
elif sys.argv[1:]:
    raise ValueError("expected --release sha256:<image>, --unified or no arguments")


def docker(*args, data=None):
    return subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE,
                          check=True, timeout=180).stdout


state = None
for turn in (1, 2, 3):
    image = old if turn == 1 else new
    family = "dsh-v0.2.0-rc.2-acp" if turn == 1 else "dsh-v0.3.0-rc.4-acp"
    root = f"/var/lib/byq/dsh-sessions/{family}/workspace_a3"
    cid = docker("run", "--pull", "never", "-d", "--network", "none", "--read-only",
        "--tmpfs", root+":rw,noexec,nosuid,nodev,uid=10002,gid=10002,mode=700,size=128m",
        "--user", "10002:10002", "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=128m", "-e", "HOME=/tmp",
        "-e", "NARB_DISABLE_NATIVE_CACHE=1",
        "-v", f"{base}/acp-session-probe.mjs:/probe.mjs:ro",
        "-v", f"{base}/forward-adapter.py:/forward-adapter.py:ro",
        "-v", f"{here}/loopback.mjs:/loopback.mjs:ro",
        "--entrypoint", "sleep", image, "210").decode().strip()
    try:
        patch = docker("exec", cid, "cat", "/opt/byq/profiles/byq-product.patch.yml").decode()
        # Both release profiles contain the public route. Redirect only
        # this disposable patch, inside a network-disabled container.
        patch = patch.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
        if turn == 1:
            patch += "\n- id: acp\n  config:\n    provider: opencode-go-chat\n    model: deepseek-v4-flash\n"
        else:
            docker("exec", "-i", cid, "tar", "-C", root, "-xf", "-", data=state)
        marker = root+"/research/.byq-acp-root-binding.json"
        if turn > 1:
            docker("exec",cid,"chmod","700",root+"/research")
        cwd = root+"/research"
        index = "research/sessions/--"+cwd.strip("/").replace("/", "-")+"--"
        if turn == 2:
            before = json.loads(docker("exec",cid,"cat",marker))
            assert before == saved
            # Only in this detached synthetic copy. Never rewrite an event or an authority record.
            docker("exec", cid, "node", "-e", """
              const fs = require('node:fs'), z = require('node:zlib'), assert = require('node:assert/strict');
              const [path, id, oldCwd, nextCwd] = process.argv.slice(1);
              const original = fs.readFileSync(path);
              const frame = original.indexOf(Buffer.from("28b52ffd","hex"),4);
              assert.ok(frame>0);
              const bytes = z.zstdDecompressSync(original, {maxOutputLength:16*1024*1024});
              const split = bytes.indexOf(10);
              assert.ok(split>0);
              const header = JSON.parse(bytes.subarray(0,split));
              assert.equal(header.type,'session');
              assert.equal(header.version,4);
              assert.equal(header.id,id);
              assert.equal(header.cwd,oldCwd);
              assert.equal(header.delegationDepth,0);
              assert.ok(z.zstdDecompressSync(original.subarray(0,frame)).equals(bytes.subarray(0,split+1)));
              const events = bytes.subarray(split);
              assert.ok(!events.includes(oldCwd));
              header.cwd = nextCwd;
              const relocated = Buffer.concat([Buffer.from(JSON.stringify(header)), events]);
              const first = z.zstdCompressSync(Buffer.concat([Buffer.from(JSON.stringify(header)),Buffer.from([10])]));
              fs.writeFileSync(path,Buffer.concat([first,original.subarray(frame)]));
              const after = fs.readFileSync(path);
              assert.ok(after.subarray(first.length).equals(original.subarray(frame)));
              assert.ok(z.zstdDecompressSync(after).equals(relocated));
            """,root+"/"+previous_index+"/"+native+"/session.v4.jsonl.zstd",native,before["cwd"],cwd)
            docker("exec",cid,"mv", root+"/"+previous_index, root+"/"+index)
            docker("exec","-i",cid,"sh","-c",'cat > "$1"',"sh",marker,
                   data=json.dumps(dict(before, cwd=cwd),separators=(",",":")).encode())
        patch += ("\n- id: compaction-basic\n  disabled: false\n  config:\n"
                  "    thresholdRatio: 0.02\n    retainTokens: 1000\n"
                  "    headroomTokens: 1024\n    maxTokens: 1024\n")
        recipe = {"patch": patch, "forwardTurn": turn, "adapter": True, "versioned": True, "crash": False, "context": []}
        result = docker("exec", "-i", cid, "node", "/probe.mjs", "/opt/dsh-runtime", "product", "presets",
                        data=json.dumps(recipe).encode())
        stats, session = map(json.loads, result.splitlines())
        assert session["created"] == (turn == 1) and session["bound"]
        assert session["family"] == ("dsh-v0.2.0-rc.2-acp" if turn == 1 else "dsh-v0.3.0-rc.4-acp")
        print("PASS", session["family"], stats, flush=True)
        saved = json.loads(docker("exec",cid,"cat",marker))
        assert saved["cwd"] == cwd
        if turn == 1:
            native = saved["native_root_session_id"]
            assert re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", native)
        assert saved["native_root_session_id"] == native
        previous_index = index
        state = docker("exec",cid,"tar","-C",root,"-cf","-",
                       "research/.byq-acp-root-binding.json", index+"/"+native+"/session.v4.jsonl.zstd")
    finally:
        docker("rm", "-f", cid)
