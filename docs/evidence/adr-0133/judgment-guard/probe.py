"""Keyless, network-isolated real DSH ACP hook qualification."""
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

calls = []
requests = []


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/mcp/v1":
            method = body["method"]
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {"protocolVersion": body["params"]["protocolVersion"],
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "judgment-fixture", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": "byq_agent_context", "description": "Synthetic read",
                                     "inputSchema": {"type": "object", "properties": {}}}]}
            elif method == "tools/call":
                calls.append(body["params"]["name"])
                result = {"content": [{"type": "text", "text": "synthetic read"}]}
            elif method == "server/discover":
                self.send_response(404)
                self.end_headers()
                return
            else:
                result = {}
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            mime = "application/json"
        else:
            assert self.path == "/v1/messages", self.path
            requests.append(body)
            n = len(requests)
            events = []

            def emit(kind, **fields):
                events.append("event: " + kind + "\ndata: " +
                              json.dumps({"type": kind, **fields}) + "\n\n")

            emit("message_start", message={"id": f"msg{n}", "role": "assistant", "type": "message",
                 "content": [], "model": "deepseek-flash",
                 "usage": {"input_tokens": 10, "output_tokens": 0}})
            if n <= 2:
                emit("content_block_start", index=0, content_block={
                    "type": "tool_use", "name": "mcp__byq__byq_agent_context",
                    "id": f"tool{n}", "input": {}})
                emit("content_block_delta", index=0, delta={
                    "type": "input_json_delta", "partial_json": "{}"})
            else:
                emit("content_block_start", index=0, content_block={"type": "text", "text": ""})
                emit("content_block_delta", index=0, delta={"type": "text_delta", "text": "done"})
            emit("content_block_stop", index=0)
            emit("message_delta", delta={"stop_reason": "tool_use" if n <= 2 else "end_turn"},
                 usage={"output_tokens": 3})
            emit("message_stop")
            data, mime = "".join(events).encode(), "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_port
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "session"
    root.mkdir()
    guard = {"schema_version": "byq-judgment-tool-guard.v1", "root_run_id": "b" * 32,
             "call_identity": "byq-judgment-" + "a" * 32, "options_revision": 1,
             "max_tool_calls": 1, "allowed_tools": ["byq_agent_context"],
             "journal_path": str(root / "guard.jsonl")}
    guard["profile_sha256"] = hashlib.sha256(json.dumps(
        guard, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    overlay = [
        {"id": "llm-deepseek", "config": {"apiKeyEnv": "DEEPSEEK_API_KEY",
          "baseURL": f"http://127.0.0.1:{port}",
          "retryPolicy": {"mode": "normal", "maxRetries": 0}}},
        {"id": "llm-pi-ai", "disabled": True},
        {"insert": [{"id": "byq-judgment-tool-guard",
          "name": "file:///opt/byq/runtime/byq-judgment-tool-guard.js", "config": guard}]},
    ]
    patch = root / "overlay.json"
    patch.write_text(json.dumps(overlay))
    env = {**os.environ, "DSH_HOME": str(root), "DSH_SESSION_ROOT": tmp,
           "DEEPSEEK_API_KEY": "synthetic", "DSH_TELEMETRY_DISABLED": "1",
           "DSH_PERMISSION_MODE": "read-only", "DSH_MAX_TOKENS_AS_SUCCESS": "false",
           "BYQ_MCP_URL": f"http://127.0.0.1:{port}/mcp/v1",
           "BYQ_MCP_ACP_IDENTITY_MODE": "research-judgment-root-v1",
           "BYQ_MCP_ACP_JUDGMENT_TASK_ID": "task_" + "c" * 32,
           "BYQ_MCP_ACP_JUDGMENT_CALL_IDENTITY": guard["call_identity"],
           "BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY": "m" * 48,
           "BYQ_RUNTIME_BOOT_ID": "c" * 32, "BYQ_ROOT_RUN_ID": "b" * 32,
           "BYQ_OWNER_PRINCIPAL": "user_synthetic", "BYQ_WORKSPACE_ID": "workspace_synthetic",
           "BYQ_ACTOR_PRINCIPAL": "byq-product-agent-session-synthetic",
           "BYQ_TRACE_ID": "trace-synthetic", "BYQ_SESSION_ID": "session-synthetic",
           "BYQ_DSH_RUN_ID": "byqjudg-" + "d" * 32}
    process = subprocess.Popen(
        ["node", "/opt/dsh-runtime/apps/cli/lib/bin.js", "--profile", "acp", "--patch",
         "/opt/byq/profiles/byq-research-judgment.patch.yml", "--patch", str(patch)],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    messages = queue.Queue()
    threading.Thread(target=lambda: [messages.put(line) for line in process.stdout],
                     daemon=True).start()
    stderr = []
    threading.Thread(target=lambda: stderr.append(process.stderr.read()), daemon=True).start()

    def request(identifier, method, params):
        process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": identifier,
                            "method": method, "params": params}) + "\n").encode())
        process.stdin.flush()
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                line = messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            value = json.loads(line)
            if value.get("id") == identifier and "method" not in value:
                assert "error" not in value, value.get("error")
                return value["result"]
        raise RuntimeError("ACP request timed out: " + method)

    try:
        request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                  "clientInfo": {"name": "judgment-guard-probe", "version": "1"}})
        session = request(2, "session/new", {"cwd": str(root), "mcpServers": []})["sessionId"]
        result = request(3, "session/prompt", {"sessionId": session,
                         "prompt": [{"type": "text", "text": "Read context twice, then finish."}]})
        rows = [json.loads(line) for line in (root / "guard.jsonl").read_text().splitlines()]
        assert calls == ["byq_agent_context"], (calls, rows, len(requests))
        assert [row["phase"] for row in rows] == ["ready", "tool", "blocked"], rows
        assert rows[-1]["reason"] == "BYQ_JUDGMENT_TOOL_LIMIT", rows
        print("PASS real ACP tools/pre-execute admits one scoped read and blocks the next",
              json.dumps({"provider_requests": len(requests), "tool_calls": len(calls),
                          "stop_reason": result.get("stopReason")}), flush=True)
    finally:
        process.terminate()
        process.wait(timeout=10)
        server.shutdown()
        if stderr and stderr[0]:
            print(stderr[0].decode(errors="replace")[-2000:], flush=True)
