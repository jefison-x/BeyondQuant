"""Drive synthetic tasks from a private test socket outside DSH and MCP."""
import json
import os
import socketserver
from urllib.parse import urlparse
from fixture import create, request

url = urlparse(os.environ["BYQ_DATABASE_URL"])
assert url.hostname == "127.0.0.1" and url.path == "/byq_domain_test"
tasks = {}


class Control(socketserver.StreamRequestHandler):
    def handle(self):
        action, key = json.loads(self.rfile.readline(1024))
        if action == "create":
            assert key not in tasks
            result = tasks[key] = create()
        elif action == "ledger":
            from app.research import ResearchStore
            store = ResearchStore()
            try:
                result = store._fetch_one("""SELECT p.plan_version, p.stage, p.plan,
                    c.status, c.result_json, c.call_index,
                    (SELECT count(*) FROM research_judgment_stage_calls WHERE task_id=p.task_id) AS calls
                    FROM research_execution_plans p JOIN research_judgment_stage_calls c USING(task_id)
                    WHERE p.task_id=:task AND c.call_identity=:identity""",
                    {"task": tasks[key]["task_id"], "identity": tasks[key]["call_identity"]})
            finally:
                store.close()
        else:
            assert action in ("verify", "status", "cancel", "revoke")
            result = request(action, tasks[key])
        self.wfile.write(json.dumps(result, default=str).encode())


with socketserver.UnixStreamServer("/control/test.sock", Control) as server:
    os.chmod("/control/test.sock", 0o666)
    server.serve_forever()
