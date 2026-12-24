"""Offline HTTP-over-Unix smoke fixture. Never invokes a model."""
import http.server
import json
import os
import socketserver
import sys


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/chat/completions" or body.get("model") != "deepseek-v4.1-flash":
            self.send_error(400)
            return
        print("STUB_REQUEST", flush=True)
        parts = [
            {"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
            {"choices":[{"index":0,"delta":{"content":"离线链路测试。"},"finish_reason":None}]},
            {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],
             "usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}},
        ]
        data = b"".join(("data: "+json.dumps(p,ensure_ascii=False)+"\n\n").encode()
                        for p in parts) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


if __name__ == "__main__":
    with Server(sys.argv[1], Handler) as server:
        os.chmod(sys.argv[1], 0o666)
        server.serve_forever()
