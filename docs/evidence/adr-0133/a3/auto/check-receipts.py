"""Verify isolated Gateway submissions against the same Adapter's access log."""
import re
import subprocess
import sys
from urllib.parse import unquote

def logs(container):
    if not re.fullmatch("[a-f0-9]{64}", container):
        raise ValueError("expected disposable container ID")
    return subprocess.check_output(["docker", "logs", container], stderr=subprocess.STDOUT, text=True)

gateway, adapter, count = sys.argv[1:]
requests = logs(gateway)
responses = logs(adapter)
keys = re.findall(r"^PROBE_SUBMIT (\S+)$", requests, re.M)
replies = re.findall(r"^PROBE_REPLY (\S+)$", requests, re.M)
accepted = re.findall(r'POST /internal/runtime/sessions/[^/ ]+/prompt HTTP/1.1" 202 Accepted', responses)
reconciled = {unquote(key) for key in re.findall(
    r'GET /internal/runtime/sessions/[^/ ]+/prompts/reconcile\?idempotency_key=([^& ]+)'
    r'&content_sha256=[0-9a-f]{64} HTTP/1.1" 200 OK', responses)}
if (len(accepted) != int(count) or len(keys) != int(count) or len(set(keys)) != len(keys)
        or len(set(replies)) != len(replies) or not set(replies) <= set(keys)
        or not set(keys) - set(replies) <= reconciled):
    raise RuntimeError("missing, duplicate or unreconciled Gateway request")
print("PASS distinct submissions", len(keys), "direct replies", len(replies),
      "lost replies reconciled by original key", len(keys) - len(replies))
