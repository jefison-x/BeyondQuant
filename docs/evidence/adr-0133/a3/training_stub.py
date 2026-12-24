"""Local scripted model hop for the synthetic ML approval restart probe."""
import http.server
import json
import os
import re
import sys
import time
from live_stub import Server

starts = 0
steps = 0
frozen = None
approval = None


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        global starts, steps, frozen, approval
        assert self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body["messages"]
        users = [str(m["content"]) for m in messages if m["role"]=="user"]
        results = [str(m["content"]) for m in messages if m["role"]=="tool"]
        last = results[-1] if results else ""
        if starts == 0 or (starts == 1 and steps == 4):
            starts += 1
            steps = 0
            text=" ".join(users)
            if starts == 1:
                frozen = {key: re.findall(pattern,text)[-1] for key,pattern in {
                    "task_id":r"task_[0-9a-f]{32}", "ml_strategy_artifact_id":r"artifact_[0-9a-f]{32}",
                    "stock_pool_snapshot_id":r"stock_pool_snapshot_[0-9a-f]{64}",
                }.items() if re.search(pattern,text)}
                frozen["idempotency_key"]="complex-ml"
            else:
                approval = re.findall(r"agent_approval_[0-9a-f]{32}",text)[-1]
        steps += 1
        print("HOP", starts, steps, flush=True)
        name = None
        if steps == 1:
            name, args = "agent_run_start", {"role_id":"ml_researcher","idempotency_key":f"training-root-{starts}"}
        elif starts == 1 and steps == 2:
            self.server.run_id = re.search(r"agent_run_[0-9a-f]{32}", last)[0]
            name, args = "ml_training_create", {**frozen, "prepare_only":True}
        elif starts == 1 and steps == 3:
            name = "agent_approval_request"
            args = dict(run_id=self.server.run_id, action="byq_ml_training_create",
                resource_type="ml_training_submission", resource_id=re.search(r"mlwatch_[0-9a-f]{32}", last)[0],
                idempotency_key="training-request", reason="One synthetic training")
        elif starts == 1:
            assert "agent_approval_" in last
            answer = "等待训练审批。"
        elif steps == 2:
            assert "agent_run_" in last
            name, args = "agent_approval_get", {"approval_id":approval}
        elif steps == 3:
            assert approval in last
            name, args = "ml_training_create", {**frozen,"agent_approval_id":approval}
        elif "completed" in last and "mlrun_" in last:
            answer = "研究结果已确认\n\n训练已完成。"
        else:
            assert steps < 25 and "mlrun_" in last, last[:120]
            time.sleep(1)
            name, args = "ml_training_get", {"idempotency_key":frozen["idempotency_key"]}
        if name:
            delta = {"tool_calls":[{"index":0,"id":f"call-{starts}-{steps}","type":"function",
                "function":{"name":"mcp__byq__byq_"+name,"arguments":json.dumps(args)}}]}
        else:
            delta = {"content":answer}
        parts = [{"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
            {"choices":[{"index":0,"delta":delta,"finish_reason":None}]},
            {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls" if name else "stop"}],
             "usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"prompt_tokens_details":{"cached_tokens":2}}}]
        data = b"".join(("data: "+json.dumps(p,ensure_ascii=False)+"\n\n").encode() for p in parts)+b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


with Server(sys.argv[1], Handler) as server:
    os.chmod(sys.argv[1],0o666)
    server.serve_forever()
