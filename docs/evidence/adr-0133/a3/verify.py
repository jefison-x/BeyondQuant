"""Check Backend HTTP attestations without exporting synthetic identifiers."""
import os
import re
import sys

log = sys.stdin.read()
task = sys.argv[1]
repair = task == "repair"
assert __debug__ and (repair or re.fullmatch(r"task_[a-f0-9]{32}", task))
assert "Traceback" not in log
extra = [
    ("POST /v1/agent/data-demands", 1, "202"),
    ("POST /v1/data/research/daily", 1, "200"),
    (r"POST /internal/research-data-continuation/conversation_[a-f0-9]{32}/claim", 1, "200"),
    (r"POST /internal/research-data-continuation/rdcontinuation_[a-f0-9]{32}/bind", 1, "200"),
] if repair else [
    (r"POST /internal/task-continuation/continuation_[0-9a-f]{32}/authorize-tool", 4, "200"),
]
common = [
    ("POST /v1/agents/runs", 1, "201"),
    ("POST /internal/acp/agent-bind", 1, "200"),
    ("POST /internal/acp/tool-ingress-observe", 3, "200"),
    ("POST /internal/acp/agent-authorize", 1, "200"),
    ("POST /v1/agents/audit", 1, "200"),
    ("POST /internal/acp/tool-ingress-settle", 3, "200"),
]
for endpoint, count, status in extra + [(e, n * (2 if repair else 1), s) for e, n, s in common]:
    statuses = re.findall(endpoint + r' HTTP/1\.1" (\d+)', log)
    if endpoint == "POST /v1/agents/runs" and os.getenv("A3_SLOW_ROOT"):
        assert repair and log.count("SLOW_ROOT four pre-effect refusals, same root and key") == 1
        assert statuses == ["201", "409", "409", "409", "409", "201"], statuses
        print("PASS four actual registration refusals followed by one successful registration")
    else:
        assert statuses == [status] * count, (endpoint, statuses)
assert "/internal/acp/tool-ingress-abort" not in log
if repair:
    print("PASS one submission, claim, bind and daily read; two AgentRuns, authorizations and audits, six settled ingresses")
    sys.exit(0)
assert re.findall(r'GET /v1/research/tasks/([^ ]+) HTTP/1\.1" (\d+)', log) == [(task, "200")]
print("PASS Backend scope checks 4, ingress/settlement 3/3, AgentRun, bind, authorize, original task read and audit once")
