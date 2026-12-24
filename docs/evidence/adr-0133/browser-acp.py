"""One synthetic browser turn per image. Only reachable on the test network."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys

turn = int(sys.argv[1])
patch = Path("/opt/byq/profiles/byq-product.patch.yml").read_text()
if turn == 1:
    patch = patch.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
    patch += "\n- id: acp\n  config:\n    provider: opencode-go-chat\n    model: deepseek-v4-flash\n"


class Probe(BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path == "/"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        context = body.get("conversation_context") or []
        assert len(context) == (turn - 1) * 2
        recipe = {"patch": patch, "forwardTurn": turn, "adapter": True, "browser": True,
                  "content": body["content"], "crash": True, "context": context}
        output = subprocess.check_output(
            ["node", "/probe.mjs", "/opt/dsh-runtime", "product", "presets"],
            input=json.dumps(recipe).encode(), timeout=40)
        stats, session = map(json.loads, output.splitlines())
        assert stats == {"turn": turn, "requests": 1, "priorPairs": turn - 1}
        assert session["created"] and session["bound"]
        assert session["family"] == ("dsh-v0.2.0-rc.2-acp" if turn == 1 else "dsh-v0.3.0-rc.4-acp")
        reply = json.dumps({"answer": session["answer"]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)
        print("PASS", session["family"], stats, flush=True)


HTTPServer(("0.0.0.0", 8800), Probe).handle_request()
