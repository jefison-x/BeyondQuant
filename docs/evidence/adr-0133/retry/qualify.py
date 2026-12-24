"""Real rc4 ACP and BYQ provider gate, synthetic Messages and MCP endpoints."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from app import research_request_gate as gates
from app.compat.dsh_acp import AcpTransportError, _write_continuation_guard
from app.continuation_budget import create_acp_product_execution_overlay
from packages.contracts.agent_execution_options import default_agent_execution_options
from packages.contracts.product_turn_request import official_product_turn_execution_profile


def stream(n, bad, name):
    events = []
    def emit(kind, **values):
        events.append(f"event: {kind}\ndata: " + json.dumps(dict(type=kind, **values)) + "\n\n")
    emit("message_start", message=dict(id=f"msg{n}", role="assistant", type="message", content=[],
         model="deepseek-flash", usage=dict(input_tokens=10+n, cache_read_input_tokens=2, output_tokens=0)))
    read = name in ("steps", "step-limit", "tool-limit") and n in (4, 8)
    if name == "long":
        read = n <= 17
    index = 0
    if name == "mixed" and bad:
        emit("content_block_start", index=0, content_block=dict(type="tool_use", name="mcp__byq__byq_market_daily",
                                                               id="earlier", input={}))
        emit("content_block_delta", index=0, delta=dict(type="input_json_delta", partial_json='{"ts_code":"600036.SH"}'))
        emit("content_block_stop", index=0)
        index = 1
    if bad or read:
        emit("content_block_start", index=index, content_block=dict(type="tool_use", name="mcp__byq__byq_market_daily",
                                                                id=f"tool{n}", input={}))
        for part in ['{"ts_code":', '"600036.SH"}'] if read else ['{"q":', '"sample",}']:
            emit("content_block_delta", index=index, delta=dict(type="input_json_delta", partial_json=part))
    else:
        emit("content_block_start", index=index, content_block=dict(type="text", text=""))
        emit("content_block_delta", index=index, delta=dict(type="text_delta", text="RECOVERED"))
    emit("content_block_stop", index=index)
    emit("message_delta", delta=dict(stop_reason="tool_use" if bad or read else "end_turn"), usage={} if name=="unknown" else dict(output_tokens=3+n))
    emit("message_stop")
    return "".join(events).encode()


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/mcp":
            method = payload["method"]
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            assert method in ("tools/call", "initialize", "tools/list", "ping", "server/discover"), method
            result = {"tools": [dict(name="byq_market_daily", description="offline read",
                      inputSchema={"type":"object","properties":{"ts_code":{"type":"string"}}})]} if method == "tools/list" else {}
            if method == "tools/call":
                self.server.calls.append(payload["params"])
                result = {"content":[{"type":"text","text":"READ_OK"}]}
            if method == "initialize":
                result = dict(protocolVersion=payload["params"]["protocolVersion"], capabilities={"tools": {}},
                              serverInfo={"name": "offline", "version": "1"})
            data = json.dumps(dict(jsonrpc="2.0", id=payload["id"], result=result)).encode()
            mime = "application/json"
        else:
            assert self.path == "/v1/messages"
            self.server.requests.append(payload)
            n = len(self.server.requests)
            if self.server.case == "cancel":
                self.server.gate.cancel()
            data = stream(n, n in self.server.bad, self.server.case)
            mime = "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        if self.path != "/mcp" and self.server.case == "acp-cancel" and n == 1:
            threading.Timer(0.12, self.server.cancel).start()


def acp(home, url, profile, overlay):
    base = Path("/opt/byq/profiles/byq-product.patch.yml").read_text()
    base = base.replace("    provider: opencode-go-chat\n    model: deepseek-v4.1-flash",
                        "    provider: deepseek-official\n    model: deepseek-flash")
    (home/"patch.yml").write_text(base + "\n" + "".join("- "+json.dumps(item)+"\n" for item in overlay))
    env = dict(NARB_DISABLE_NATIVE_CACHE="1", PATH=os.environ["PATH"], HOME=str(home), DSH_HOME=str(home), DSH_SESSION_ROOT=str(home.parent),
        DSH_TELEMETRY_DISABLED="1", DSH_PERMISSION_MODE="read-only", BYQ_DSH_RUNTIME_ROOT="/opt/dsh-runtime",
        BYQ_MCP_URL=url+"/mcp", BYQ_ROOT_RUN_ID=profile["root_run_id"], BYQ_RUNTIME_BOOT_ID=profile["runtime_boot_id"],
        BYQ_OWNER_PRINCIPAL="researcher", BYQ_ACTOR_PRINCIPAL="byq-product-agent-probe", BYQ_WORKSPACE_ID="fixture",
        BYQ_TRACE_ID="trace", BYQ_SESSION_ID="probe", BYQ_DSH_RUN_ID=profile["runtime_generation"],
        BYQ_PROVIDER_SESSION_ID=str(uuid4()), BYQ_MCP_ACP_SIGNING_KEY=os.urandom(32).hex(),
        BYQ_MCP_ACP_DISCOVERY_TOKEN=os.urandom(32).hex(), DEEPSEEK_API_KEY="offline-test-only")
    cmd = ["node", "/opt/dsh-runtime/apps/cli/lib/bin.js", "--profile", "acp", "--patch", str(home/"patch.yml")]
    with subprocess.Popen(cmd, env=env, cwd=home, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        timer = threading.Timer(35, child.kill)
        timer.start()
        chunks = []
        def invoke(i, method, **params):
            print(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)), file=child.stdin, flush=True)
            for line in child.stdout:
                reply = json.loads(line)
                if reply.get("method") == "session/update":
                    update = reply["params"]["update"]
                    if update["sessionUpdate"] == "agent_message_chunk":
                        chunks.append(update["content"]["text"])
                if reply.get("id") == i:
                    return reply
            raise AssertionError("unexpected ACP exit")
        try:
            assert invoke(1,"initialize",protocolVersion=1,clientCapabilities={})["result"]["protocolVersion"] == 1
            session = invoke(2,"session/new",cwd=str(home),mcpServers=[])["result"]["sessionId"]
            def cancel():
                print(json.dumps(dict(jsonrpc="2.0", method="session/cancel", params=dict(sessionId=session))),
                      file=child.stdin, flush=True)
            server.cancel = cancel
            reply = invoke(3,"session/prompt",sessionId=session,prompt=[dict(type="text", text="fixture")])
            return reply, "".join(chunks)
        finally:
            child.stdin.close()
            assert child.wait(timeout=10) == 0
            timer.cancel()


def run(name, server):
    server.requests = []
    server.calls = []
    server.case = name
    server.bad = set() if name=="long" else {1}
    if name == "exhaust":
        server.bad = set(range(1, 6))
    if name in ("steps", "step-limit", "tool-limit"):
        server.bad = {1, 2, 3, 5, 6, 7}
    options = default_agent_execution_options()
    assert options["auto_continue"] and all(v is None for k,v in options.items() if k != "auto_continue")
    options.update(CASES[name])
    profile = official_product_turn_execution_profile(options, revision=1, owner_principal="researcher",
        session_id="probe", trace_id="trace", root_run_id=uuid4().hex, runtime_boot_id=uuid4().hex,
        runtime_generation="generation-"+uuid4().hex)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        gate = gates.build_product_turn_request_gate(request_id=profile["root_run_id"], execution_profile=profile,
                                                    journal=home/"requests.jsonl")
        server.gate = gate
        with gates.RequestGateProxy(gate, profile["upstream_base_url"]) as proxy:
            overlay = json.loads(create_acp_product_execution_overlay(proxy_base_url=proxy.base_url,
                provider_session_id=str(uuid4()), provider=profile["provider"], model=profile["model"],
                execution_profile=profile))
            def validate_current():
                _write_continuation_guard(home, base64.b64encode(json.dumps(overlay).encode()).decode(),
                                          root_run_id=profile["root_run_id"])

            policy = overlay[0]["config"]["retryPolicy"]
            assert policy == {"mode":"normal", "maxRetries":0}
            if name == "baseline":
                validate_current()
            else:
                policy.update(maxRetries=3, retryableCodes=["INVALID_TOOL_ARGUMENTS"])
                try:
                    validate_current()
                except AcpTransportError as exc:
                    assert str(exc) == "ACP official ordinary provider overlay is invalid"
                else:
                    raise AssertionError("current adapter unexpectedly accepted candidate retries")
            # Only the offline CLI sample receives the candidate policy.
            overlay[2]["insert"][0]["config"]["journalPath"] = str(home/"tools.jsonl")
            result, answer = acp(home, url, profile, overlay)
        rows = [json.loads(line) for line in (home/"requests.jsonl").read_text().splitlines()]
        assert rows == gate.receipts()
        tools = [json.loads(line) for line in (home/"tools.jsonl").read_text().splitlines()]
        completed = [row for row in rows if row["phase"] == "completed"]
        expected, reads, stop, refusal = EXPECTED[name]
        assert len(server.requests) == len(completed) == expected, name
        assert [r["phase"] for r in rows] == ["admitted", "completed"] * expected + (
            ["rejected"] if refusal else []), name
        if refusal:
            assert rows[-1]["reason"] == refusal
        state = gates.UNKNOWN_OR_UNPAIRED if name == "unknown" else (
            gates.KNOWN_BLOCKED if refusal else gates.SETTLED_OK)
        assert gate.settlement_state() == state
        assert all(row["request_id"] == profile["root_run_id"] for row in rows)
        for n, row in enumerate(completed, 1):
            assert row["call"] == row["attempt"] == n and row["status"] == 200 and row["forwarded"] == (name != "unknown")
            if name == "unknown":
                assert row["reason"] == "provider_outcome_unknown"
                assert all(row[k] == gates.UNKNOWN for k in ("actual_input_tokens", "actual_cache_read_tokens", "actual_output_tokens"))
            else:
                assert row["usage_source"] == "provider_response"
                assert row["actual_input_tokens"] == 10+n and row["actual_cache_read_tokens"] == 2
                assert row["actual_output_tokens"] == 3+n
            if name == "output":
                assert row["declared_max_output_tokens"] == 512
        assert tools[0]["execution_profile"] == profile
        assert len(server.calls) == reads
        for call in server.calls:
            assert call["name"] == "byq_market_daily" and call["arguments"] == {"ts_code":"600036.SH"}
        assert [row["phase"] for row in tools[1:]] == ["tool"]*reads + (
            ["blocked"] if name == "tool-limit" else [])
        if name == "tool-limit":
            assert tools[-1]["blocked_reason"] == "BYQ_PRODUCT_TOOL_LIMIT"
        if stop == "error":
            assert "error" in result
        else:
            assert result["result"]["stopReason"] == stop
        success = name in ("recover", "steps", "mixed", "long")
        assert answer == ("RECOVERED" if success else "")
        assert "sample" not in answer
        totals = "unknown" if name == "unknown" else "/".join(str(sum(r[k] for r in completed))
            for k in ("actual_input_tokens", "actual_cache_read_tokens", "actual_output_tokens"))
        print(f"PASS {name} ACP={stop} answer={success} calls={expected} tools={reads} "
              f"in/cache/out={totals} gate={state} block={refusal or tools[-1].get('blocked_reason', '-')}")


EXPECTED = {
    "long": (18, 17, "end_turn", None),
    "mixed": (2, 0, "end_turn", None),
    "acp-cancel": (1, 0, "cancelled", None),
    "baseline": (1, 0, "error", None),
    "recover": (2, 0, "end_turn", None),
    "exhaust": (4, 0, "error", None),
    "cancel": (1, 0, "error", "cancelled"),
    "unknown": (1, 0, "error", None),
    "calls": (1, 0, "error", "product_provider_call_limit"),
    "attempts": (1, 0, "error", "product_attempt_limit"),
    "input": (0, 0, "error", "input_bytes_limit"),
    "output": (1, 0, "error", "product_total_output_tokens_limit"),
    "payload": (0, 0, "error", "product_tool_payload_limit"),
    "steps": (9, 2, "end_turn", None),
    "step-limit": (5, 1, "error", "product_provider_call_limit"),
    "tool-limit": (8, 1, "end_turn", None),
}


CASES = {
    "long": {}, "mixed": {}, "acp-cancel": {}, "baseline": {}, "recover": {}, "exhaust": {}, "cancel": {}, "unknown": {},
    "calls": {"max_provider_calls": 1}, "attempts": {"max_provider_attempts": 1},
    "input": {"max_input_bytes_per_call": 100},
    "output": {"max_output_tokens_per_call": 512, "max_output_tokens_total": 900},
    "payload": {"max_tool_payload_bytes_per_call": 1},
    "steps": {}, "step-limit": {"max_provider_calls": 5}, "tool-limit": {"max_tool_calls": 1},
}


assert __debug__ and CASES.keys() == EXPECTED.keys()
registered = gates._registered_upstream_opener
def offline(proxy):
    opener, connections = registered(proxy)
    original = opener.open
    def send(request, timeout):
        assert request.full_url == "https://api.deepseek.com/anthropic/v1/messages"
        request.full_url = url+"/v1/messages"
        return original(request, timeout=timeout)
    opener.open = send
    return opener, connections


gates._registered_upstream_opener = offline
with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
    url = "http://127.0.0.1:"+str(server.server_port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for case in sys.argv[1:] or CASES:
        run(case, server)
