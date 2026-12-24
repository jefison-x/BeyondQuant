"""Isolated live-model Adapter. Only the supplied Unix socket receives model traffic."""
import os
import select
import socket
import socketserver
import threading
import traceback

import httpx
import uvicorn
from app import main, research_request_gate as gate

SOCKET = os.environ["LIVE_SOCKET"]
assert os.path.exists(SOCKET) and __debug__


class Bridge(socketserver.BaseRequestHandler):
    target = SOCKET
    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.connect(self.target)
            peers = [self.request, upstream]
            while True:
                readable, _, _ = select.select(peers, [], [], 300)
                if not readable:
                    return
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is self.request else self.request).sendall(data)


class BackendBridge(Bridge):
    target = "/api/backend.sock"


class McpBridge(Bridge):
    target = "/relay/mcp.sock"


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


# No production key is present in the isolated container.
main.adapter._resolve_model = lambda **_: {
    "source": "user_binding", "provider": "opencode-go-chat",
    "model": "deepseek-v4.1-flash", "api_key": "isolated-socket-bridge-" + "x" * 32,
}
# The isolated benchmark has no search credential or search service.
main.adapter._resolve_search_credential = lambda **_: None
submit = main.adapter.submit_prompt


def observed_submit(*args, **kwargs):
    try:
        return submit(*args, **kwargs)
    except Exception as error:
        print("LIVE_ADAPTER_FAILURE", type(error).__name__,
              [(os.path.basename(f.filename), f.name, f.lineno)
               for f in traceback.extract_tb(error.__traceback__)], flush=True)
        raise


main.adapter.submit_prompt = observed_submit
if os.getenv("TRAINING_CRASH"):
    import json
    original_record = main.adapter._record_provider_usage

    def observe_usage(generation):
        recorded = generation.provider_usage_recorded
        original_record(generation)
        if not recorded and generation.provider_usage_recorded:
            print("TRAINING_USAGE", json.dumps(dict(main.adapter._usage_totals)), flush=True)

    main.adapter._record_provider_usage = observe_usage
registered = gate._registered_upstream_opener


def redirect(proxy):
    opener, connections = registered(proxy)
    original = opener.open

    def send(request, timeout):
        if request.full_url != "https://opencode.ai/zen/go/v1/chat/completions":
            raise ValueError("unexpected upstream")
        request.full_url = "http://127.0.0.1:18774/v1/chat/completions"
        return original(request, timeout=timeout)

    opener.open = send
    return opener, connections


gate._registered_upstream_opener = redirect
# Register the actual Adapter boot with the isolated Backend before admission.
with httpx.Client(transport=httpx.HTTPTransport(uds="/api/backend.sock"),
                  base_url="http://backend:8000") as client:
    client.post("/internal/runtime-authority/boot",
        headers={"Authorization":"Bearer "+os.environ["BYQ_RUNTIME_AUTHORITY_TOKEN"]},
        json={"schema_version":"byq-runtime-authority-boot.v1",
              "boot_id":main.adapter.boot_id}).raise_for_status()
with Server(("127.0.0.1", 8000), BackendBridge) as backend, \
        Server(("127.0.0.1", 18775), McpBridge) as mcp, \
        Server(("127.0.0.1", 18774), Bridge) as server:
    threading.Thread(target=mcp.serve_forever, daemon=True).start()
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    uvicorn.run(main.app, uds="/rt/adapter.sock", access_log=False)
