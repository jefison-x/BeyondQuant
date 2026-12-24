"""Exercise the immutable rc4 image through the real Adapter and Product slot.

All provider and MCP traffic terminates inside the disposable network namespace.
The injected provider returns synthetic events and never forwards credentials.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from app import runtime as runtime_module
from app import research_request_gate as request_gate
from app.runtime import RuntimeAdapter, SessionStatus
from packages.contracts.agent_run_lifecycle import project_lifecycle_event

CASE = sys.argv[1]
CONTROL = ["byq_agent_run_start", "byq_agent_authorize", "byq_market_daily", "byq_agent_audit"]
CASES = {
    "control", "lost-control",
    'cancel', 'write', 'lost-write', 'storage', 'timeout', 'legacy-key', 'corrected-tool', 'normal', 'max-truncated',
    "recover", "exhaust", "non-object", "prior-read", "round-cap", "mixed",
    "empty", "missing-usage", "truncated", "rate-limit", "server-error",
    "network-drop", "provider-limit", "max-tokens", "tool-limit",
}
assert CASE in CASES, CASE
BAD_MARKER = "BYQ_PRIVATE_ARGUMENT_SENTINEL_6f8c"
OWNER = "slot-owner"
TRACE = "trace-" + CASE
SESSION = "native-retry-" + CASE
WORKSPACE = os.environ["A3_WORKSPACE"]
TOKEN = os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]

backend = httpx.Client(
    transport=httpx.HTTPTransport(uds="/api/backend.sock"),
    base_url="http://backend:8000",
)


def backend_post(url, *, headers, json, timeout):
    if url.endswith("/internal/credentials/model-resolution"):
        return httpx.Response(200, json={"resolution": {
            "provider": "deepseek-official", "model": "deepseek-flash",
            "api_key": "offline-test-credential", "profile_id": "test-profile",
            "profile_version": 1, "credential_id": "test-credential",
            "credential_version": 1, "binding_version": 1,
        }}, request=httpx.Request("POST", url))
    if url.endswith("/internal/credentials/search-resolution"):
        return httpx.Response(404, json={"detail": {"code": "search_credential_not_configured"}},
                              request=httpx.Request("POST", url))
    if url.startswith("http://backend:8000/"):
        return backend.post(url, headers=headers, json=json, timeout=timeout)
    raise AssertionError("unexpected provider destination")


httpx.get, httpx.post = backend.get, backend_post

# Observe the real overlay without modifying its bytes or contents.
real_overlay = runtime_module.create_acp_product_execution_overlay
policy_observations = []


def observe_overlay(**kwargs):
    raw = real_overlay(**kwargs)
    overlay = json.loads(raw)
    route = overlay[0]["config"]
    actual = route["retryPolicy"]
    expected = {"mode": "normal", "maxRetries": 3,
                "retryableCodes": ["INVALID_TOOL_ARGUMENTS"]}
    if CASE == "legacy-key":
        expected = {"mode": "normal", "maxRetries": 0}
    assert actual == expected, actual
    assert kwargs["provider"] == "deepseek-official"
    policy_observations.append(actual)
    return raw


runtime_module.create_acp_product_execution_overlay = observe_overlay

registered_opener = request_gate._registered_upstream_opener


def offline_opener(proxy):
    opener, connections = registered_opener(proxy)
    send = opener.open

    def redirect(request, timeout):
        assert request.full_url == "https://api.deepseek.com/anthropic/v1/messages"
        request.full_url = "http://127.0.0.1:18774/v1/messages"
        return send(request, timeout=0.4 if CASE == "timeout" else timeout)

    opener.open = redirect
    return opener, connections


request_gate._registered_upstream_opener = offline_opener


if CASE == "storage":
    write_journal = request_gate.ResearchRequestGate._write_journal

    def fail_completion(self, row):
        if row["phase"] == "completed":
            raise request_gate.RequestGateBlocked("storage_failed")
        write_journal(self, row)

    request_gate.ResearchRequestGate._write_journal = fail_completion


def sse(kind: str, **fields) -> bytes:
    return ("event: " + kind + "\ndata: " + json.dumps(
        {"type": kind, **fields}, separators=(",", ":")) + "\n\n").encode()


def usage_start(number: int) -> bytes:
    return sse("message_start", message={
        "id": f"msg-{number}", "role": "assistant", "type": "message", "content": [],
        "model": "deepseek-flash", "usage": {
            "input_tokens": 10 + number, "cache_read_input_tokens": 2,
            "cache_creation_input_tokens": 1, "output_tokens": 0,
        },
    })


def usage_end(number: int, *, tokens: int | None = None) -> bytes:
    values = {} if tokens is None else {"output_tokens": tokens}
    return sse("message_delta", delta={"stop_reason": "tool_use"}, usage=values)


def tool_block(index: int, tool_id: str, name: str, raw_args: str) -> bytes:
    pieces = [
        sse("content_block_start", index=index, content_block={
            "type": "tool_use", "name": name, "id": tool_id, "input": {},
        }),
    ]
    split = max(1, len(raw_args) // 2)
    for part in (raw_args[:split], raw_args[split:]):
        if part:
            pieces.append(sse("content_block_delta", index=index,
                              delta={"type": "input_json_delta", "partial_json": part}))
    pieces.append(sse("content_block_stop", index=index))
    return b"".join(pieces)


def good_tool(number: int) -> bytes:
    day = {1: 19, 3: 21, 5: 22, 7: 25}.get(number, 20)
    return tool_block(0, f"read-{number}", "mcp__byq__byq_market_daily",
                      json.dumps({"ts_code": "600036.SH", "trade_date": f"2024-11-{day:02}"}))


def bad_tool(number: int, *, non_object: bool = False, index: int = 0) -> bytes:
    args = "[\"" + BAD_MARKER + "\"]" if non_object else '{"ts_code":"600036.SH","private":"' + BAD_MARKER + '",}'
    # This is a real BYQ research tool name. Translation fails before dispatch.
    return tool_block(index, f"bad-{number}", "mcp__byq__byq_market_daily", args)


def text_blocks(number: int) -> bytes:
    # Exercise ordinary streamed text deltas as well as retry recovery.
    return b"".join([
        sse("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        sse("content_block_delta", index=0,
            delta={"type": "text_delta", "text": "REC"}),
        sse("content_block_delta", index=0,
            delta={"type": "text_delta", "text": "OVERED"}),
        sse("content_block_stop", index=0),
    ])


class SyntheticServices(BaseHTTPRequestHandler):
    requests: list[dict] = []
    provider_http_status: list[int] = []
    tools: list[str] = []
    args: list[dict] = []

    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        if self.path == "/mcp/v1":
            method = payload["method"]
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "server/discover":
                result = {"jsonrpc": "2.0", "id": payload["id"],
                          "error": {"code": -32601, "message": "not found"}}
            elif method == "tools/call":
                params = payload["params"]
                self.tools.append(params["name"])
                self.args.append(params.get("arguments", {}))
                if CASE == "lost-write" or (CASE == "lost-control" and len(self.tools) == 4):
                    self.close_connection = True
                    return
                result = {"jsonrpc": "2.0", "id": payload["id"],
                          "result": {"content": [{"type": "text", "text": "WRITE_OK" if CASE == "write" else "READ_OK"}]}}
            else:
                assert method in ("initialize", "tools/list", "ping"), method
                result_data = (
                    {"protocolVersion": payload.get("params", {}).get("protocolVersion"),
                     "capabilities": {"tools": {}},
                     "serverInfo": {"name": "offline-fixture", "version": "1"}}
                    if method == "initialize" else
                    {"tools": [{"name": "byq_market_daily", "description": "read synthetic row",
                                "inputSchema": {"type": "object", "properties": {
                                    "ts_code": {"type": "string"},
                                    "trade_date": {"type": "string"},
                                }}}]} if method == "tools/list" else {}
                )
                if method == "tools/list" and CASE in {"control", "lost-control"}:
                    result_data["tools"].extend(
                        {"name": name, "description": "control receipt", "inputSchema": {"type": "object"}}
                        for name in CONTROL if name != "byq_market_daily")
                if method == "tools/list" and CASE in {"write", "lost-write"}:
                    result_data["tools"].append({
                        "name": "byq_backtest_task_execute", "description": "synthetic write",
                        "inputSchema": {"type": "object", "properties": {
                            "idempotency_key": {"type": "string"}}},
                    })
                result = {"jsonrpc": "2.0", "id": payload["id"], "result": result_data}
            body = json.dumps(result, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        assert self.path == "/v1/messages", self.path
        self.requests.append(payload)
        number = len(self.requests)
        scenario = CASE
        status = {"rate-limit": 429, "server-error": 503}.get(scenario)
        if status is not None:
            self.provider_http_status.append(status)
            body = json.dumps({"type": "error", "error": {
                "type": "api_error", "message": "synthetic HTTP refusal",
            }}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if scenario == "network-drop":
            self.provider_http_status.append(0)
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()
            return

        if scenario == "timeout":
            time.sleep(1.5)
            self.close_connection = True
            return
        if scenario in {"write", "lost-write"}:
            kind = "write" if number == 1 else "bad"
        elif scenario in {"cancel", "legacy-key", "storage"}:
            kind = "text" if number == 3 else "bad"
        elif scenario == "corrected-tool":
            kind = {1: "bad", 2: "tool", 3: "text"}.get(number, "unexpected")
        elif scenario in {"control", "lost-control"}:
            kind = {1: "control", 2: "control", 3: "tool", 4: "control",
                    5: "bad", 6: "text"}.get(number, "unexpected")
        elif scenario == "normal":
            kind = "tool" if number == 1 else "text"
        elif scenario == "max-truncated":
            kind = "bad"
        elif scenario == "round-cap":
            kinds = {1: "tool", 2: "bad", 3: "tool", 4: "bad",
                     5: "tool", 6: "bad", 7: "tool", 8: "bad"}
            kind = kinds.get(number, "unexpected")
        elif scenario == "prior-read":
            kind = {1: "tool", 2: "bad", 3: "text"}.get(number, "unexpected")
        elif scenario == "recover":
            kind = "bad" if number == 1 else "text"
        elif scenario == "non-object":
            kind = "non-object" if number == 1 else "text"
        elif scenario == "exhaust":
            kind = "bad"
        elif scenario == "mixed":
            kind = "mixed" if number == 1 else "text"
        elif scenario == "empty":
            kind = "empty"
        elif scenario == "missing-usage":
            kind = "bad"
        elif scenario == "truncated":
            kind = "truncated"
        elif scenario in {"provider-limit", "max-tokens"}:
            kind = "bad" if scenario == "provider-limit" else "text"
        elif scenario == "tool-limit":
            kind = "tool"
        else:
            kind = "unexpected"
        assert kind != "unexpected", (scenario, number)

        blocks = b""
        if kind == "write":
            blocks = tool_block(0, "write-1", "mcp__byq__byq_backtest_task_execute",
                                '{"idempotency_key":"same-test-key"}')
        elif kind == "control":
            args = ({"role_id": "quant_orchestrator", "idempotency_key": "control-start"}
                    if number == 1 else {"tool_name": "byq_market_daily"})
            if number == 4:
                args["outcome"] = "success"
            blocks = tool_block(0, f"control-{number}", "mcp__byq__" + CONTROL[number-1],
                                json.dumps(args))
        elif kind == "tool":
            blocks = good_tool(number)
        elif kind == "bad":
            blocks = bad_tool(number)
        elif kind == "non-object":
            blocks = bad_tool(number, non_object=True)
        elif kind == "mixed":
            blocks = good_tool(number) + bad_tool(number + 100, non_object=True, index=1)
        elif kind == "text":
            blocks = text_blocks(number)
        elif kind == "truncated":
            blocks = (sse("content_block_start", index=0,
                          content_block={"type": "text", "text": ""})
                      + sse("content_block_delta", index=0,
                            delta={"type": "text_delta", "text": "PARTIAL_"}))

        body = usage_start(number)
        if kind != "empty":
            body += blocks
        output_tokens = (3 + number) if kind not in {"empty", "truncated"} else 0
        final_usage = None if scenario == "missing-usage" else output_tokens
        body += sse("message_delta", delta={"stop_reason": "max_tokens" if CASE == "max-truncated" else "end_turn" if kind in {
            "text", "empty"} else "tool_use"},
            usage={} if final_usage is None else {"output_tokens": final_usage})
        if kind != "truncated":
            body += sse("message_stop")

        if kind == "truncated":
            self.provider_http_status.append(200)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            return

        self.provider_http_status.append(200)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


mcp_http = ThreadingHTTPServer(("127.0.0.1", 18775), SyntheticServices)
provider_http = ThreadingHTTPServer(("127.0.0.1", 18774), SyntheticServices)
threading.Thread(target=mcp_http.serve_forever, daemon=True).start()
threading.Thread(target=provider_http.serve_forever, daemon=True).start()

runtime = RuntimeAdapter()
internal = {"Authorization": "Bearer " + TOKEN}
identity = {
    "X-BYQ-Workspace-ID": WORKSPACE, "X-BYQ-Owner-Principal": OWNER,
    "X-BYQ-Actor-Principal": OWNER, "X-BYQ-Runtime-Boot-ID": runtime.boot_id,
}
backend.post("/internal/runtime-authority/boot", headers=internal,
             json={"schema_version": "byq-runtime-authority-boot.v1",
                   "boot_id": runtime.boot_id}).raise_for_status()
runtime.create_session(SESSION, TRACE, OWNER, WORKSPACE)
conversation = backend.post("/v1/product/conversations", headers=identity,
    json={"runtime_session_id": SESSION, "trace_id": TRACE}).raise_for_status().json()["conversation"]
url = "/v1/product/conversations/" + conversation["conversation_id"]
message = backend.post(url + "/messages", headers=identity,
                       json={"role": "user", "content": "isolated native retry qualification"})
message.raise_for_status()


def submit(saved, content):
    key = "unknown-source" if CASE == "legacy-key" else saved["message"]["message_id"]
    kwargs = dict(conversation_context=[], idempotency_key=key, require_model_key=True)
    run = runtime.submit_prompt(SESSION, content, **kwargs)
    # A second delivery of the original saved message must not launch a new root.
    assert runtime.submit_prompt(SESSION, content, **kwargs) == run
    return run


def wait_for_terminal(record):
    deadline = time.monotonic() + 90
    while record.status not in (SessionStatus.IDLE, SessionStatus.FAILED):
        assert time.monotonic() < deadline, record.status
        time.sleep(0.025)


root_run = submit(message.json(), "isolated native retry qualification")
record = runtime._get(SESSION)
if CASE == "cancel":
    until = time.monotonic() + 40
    while not any(row["phase"] == "completed" for row in record.continuation_request_gate.receipts()):
        assert time.monotonic() < until
        time.sleep(.01)
    time.sleep(.12)
    assert runtime.cancel_session(SESSION, "soft", root_run)["cancelled_root_run_id"] == root_run
wait_for_terminal(record)
assert len(policy_observations) == 1
history = list(record.history)
public_trace = json.dumps(history, ensure_ascii=False, sort_keys=True)
assert BAD_MARKER not in json.dumps(runtime.operations_snapshot())
assert BAD_MARKER not in public_trace, "invalid arguments leaked into the public runtime trace"
answers = [event["payload"]["delta"] for event in history
           if event["kind"] == "agent.output.delta"]
answer = "".join(answers)
requests = SyntheticServices.requests
calls = SyntheticServices.tools
usage = runtime.operations_snapshot().get("usage")
assert isinstance(usage, dict), usage
print("USAGE", json.dumps(usage, sort_keys=True), flush=True)

expected_requests = {
    "control": 6, "lost-control": 5,
    "cancel": 1, "write": 2, "lost-write": 2, "storage": 1, "timeout": 1,
    "legacy-key": 1, "corrected-tool": 3, "normal": 2, "max-truncated": 1,
    "recover": 2, "exhaust": 4, "non-object": 2, "prior-read": 3,
    "round-cap": 8, "mixed": 2, "empty": 1, "missing-usage": 1,
    "truncated": 1, "rate-limit": 1, "server-error": 1,
    "network-drop": 1, "provider-limit": 1, "max-tokens": 1,
    "tool-limit": 2,
}
assert len(requests) == expected_requests[CASE], (CASE, len(requests))
assert usage.get("model_calls") == len(requests), (CASE, usage, len(requests))

expected_success = {"recover", "non-object", "prior-read"}
if CASE in {"control", "lost-control"}:
    assert calls == CONTROL, calls
    if CASE == "control":
        assert record.status == SessionStatus.IDLE and answer == "RECOVERED"
    else:
        assert record.status == SessionStatus.FAILED and not answer
elif CASE in {"corrected-tool", "normal"}:
    assert record.status == SessionStatus.IDLE and answer == "RECOVERED"
    assert calls == ["byq_market_daily"]
elif CASE in {"write", "lost-write"}:
    assert record.status == SessionStatus.FAILED and not answer
    assert calls == ["byq_backtest_task_execute"]
    assert SyntheticServices.args == [{"idempotency_key": "same-test-key"}]
elif CASE == "cancel":
    assert record.status == SessionStatus.IDLE and not answer and not calls
elif CASE in {"storage", "timeout", "legacy-key", "max-truncated"}:
    assert record.status == SessionStatus.FAILED and not answer and not calls
    if CASE == "storage":
        assert record.continuation_request_gate.journal_failed and usage["unverified_usage_roots"] == 1
    if CASE in {"storage", "timeout"}:
        assert record.continuation_request_gate.has_unknown_outcome()
    if CASE == "timeout":
        assert usage["unknown_usage_calls"] == 1
elif CASE in expected_success:
    assert record.status == SessionStatus.IDLE and answer == "RECOVERED", (record.status, answer)
    if CASE == "recover":
        assert calls == [], calls
        assert usage.get("input_tokens") == 23 and usage.get("output_tokens") == 9
        assert usage.get("model_calls") == 2
    if CASE == "non-object":
        assert calls == [], calls
    if CASE == "prior-read":
        assert calls == ["byq_market_daily"], calls
        assert len(set(calls)) == 1
        assert [arguments["trade_date"] for arguments in SyntheticServices.args] == ["2024-11-19"]
        assert usage.get("model_calls") == 3
elif CASE == "round-cap":
    assert record.status == SessionStatus.FAILED and answer == "", (record.status, answer)
    assert calls == ["byq_market_daily"] * 4, calls
    dates = [arguments["trade_date"] for arguments in SyntheticServices.args]
    assert dates == ["2024-11-19", "2024-11-21", "2024-11-22", "2024-11-25"], dates
    assert len(set(dates)) == 4, "round-cap reads must be four distinct daily requests"
    assert len(requests) == 8, "root retry cap must be three across the turn"
    assert usage.get("model_calls") == 8 and usage.get("input_tokens") == 116
    assert usage.get("output_tokens") == 60
elif CASE == "mixed":
    assert record.status == SessionStatus.IDLE and answer == "RECOVERED", (record.status, answer)
    assert calls == [], "a tool from a batch containing invalid arguments was dispatched"
elif CASE == "exhaust":
    assert record.status == SessionStatus.FAILED and answer == "", (record.status, answer)
    assert calls == []
elif CASE == "tool-limit":
    assert record.status == SessionStatus.FAILED and answer == "", (record.status, answer)
    assert calls == ["byq_market_daily"], calls
    journal = record.continuation_request_gate._journal.parent / (
        f"product-turn-tool-guard-{root_run}.jsonl")
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    assert rows[-1]["blocked_reason"] == "BYQ_PRODUCT_TOOL_LIMIT", rows[-1]
elif CASE == "provider-limit":
    assert record.status == SessionStatus.IDLE and not answer
    assert history[-1]["kind"] == "session.failed"
    assert history[-1]["payload"]["code"] == "budget-exhausted"
    assert usage.get("model_calls") == 1
    assert any(row.get("reason") == "product_provider_call_limit"
               for row in record.continuation_request_gate.receipts())
elif CASE in {"empty", "missing-usage", "truncated", "rate-limit", "server-error", "network-drop"}:
    assert record.status == SessionStatus.FAILED and answer == "", (record.status, answer)
    assert len(requests) == 1, "non-argument error was retried"
    if CASE == "empty":
        assert usage.get("unknown_usage_calls") == 0
    if CASE in {"missing-usage", "truncated", "network-drop"}:
        assert usage.get("completeness") in {"partial", "unknown"}, usage
        assert usage.get("unknown_usage_calls", 0) >= 1, usage
    if CASE == "rate-limit":
        assert SyntheticServices.provider_http_status == [429]
    if CASE == "server-error":
        assert SyntheticServices.provider_http_status == [503]
elif CASE == "max-tokens":
    assert record.status == SessionStatus.FAILED and answer == "", (record.status, answer)
    body = requests[0]
    declared = body.get("max_tokens", body.get("max_output_tokens"))
    assert declared == 2, body
    assert usage.get("model_calls") == 1
else:
    raise AssertionError(CASE)

request_gate_instance = record.continuation_request_gate
assert request_gate_instance is not None
receipt_rows = request_gate_instance.receipts()
disk_rows = [json.loads(row) for row in request_gate_instance._journal.read_text().splitlines()]
assert disk_rows == (receipt_rows[:1] if CASE == "storage" else receipt_rows)
assert BAD_MARKER not in json.dumps(disk_rows)
completed = [row for row in receipt_rows if row.get("phase") == "completed"]
assert len(completed) == len(requests)
assert all(row["attempt"] == row["call"] == i for i, row in enumerate(completed, 1))
if usage["completeness"] == "known":
    for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        assert usage[field] == sum(row["actual_" + field] for row in completed), field


def settle(history, root_run, outcome):
    receipt = record.terminal_receipts[root_run]
    assert receipt["root_run_id"] == root_run
    assert sum(event["kind"] in {"session.result", "session.failed", "session.cancelled"}
               for event in history) == 1
    for event in history:
        if event["kind"] in {"session.started", "agent.run.registration"}:
            backend.post("/internal/agent-lifecycle/" + conversation["conversation_id"],
                headers=identity, json={"session_id": SESSION, "trace_id": TRACE,
                    "event": project_lifecycle_event(event, SESSION, TRACE)}).raise_for_status()
    closed = backend.post("/internal/runtime-authority/roots/" + root_run + "/close",
        headers=internal, json={"schema_version": "byq-runtime-root-close.v1",
            "boot_id": runtime.boot_id, "sequence": receipt["sequence"],
            "outcome": outcome, "event_sha256": receipt["event_sha256"]})
    assert closed.raise_for_status().json() == {"receipt": receipt}
    runtime.acknowledge_terminal(SESSION, receipt)


settle(history, root_run, "cancelled" if CASE == "cancel" else "completed" if answer else "failed")
if CASE == "cancel":
    before = len(record.history)
    follow = backend.post(url + "/messages", headers=identity,
                          json={"role": "user", "content": "new question"}).raise_for_status().json()
    second = submit(follow, "new question")
    assert root_run != second
    wait_for_terminal(record)
    current = list(record.history)[before:]
    assert len(requests) == 3 and not calls and record.status == SessionStatus.IDLE
    assert len(policy_observations) == 2
    assert "".join(e["payload"]["delta"] for e in current if e["kind"] == "agent.output.delta") == "RECOVERED"
    assert runtime.operations_snapshot()["usage"]["model_calls"] == 3
    settle(current, second, "completed")
    print("PASS cancelled after one request, next prompt recovered on its second request")
runtime.release_session(SESSION, preserve_conversation=True)
runtime.close()
provider_http.shutdown()
provider_http.server_close()
mcp_http.shutdown()
mcp_http.server_close()
print("PASS", CASE, "policy", policy_observations[0],
      "requests", len(requests), "tool_calls", len(calls), "trace_redacted", True, flush=True)
