"""Offline process probe. Run only through run.sh in a networkless container."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error

ROOT = Path('/state')
SESSION = 'probe-session'
APPROVAL = 'agent_approval_' + 'a' * 32
CTX = dict(conversation_id='probe-conversation', session_id=SESSION, trace_id='probe-trace',
           owner='alice', workspace_id='workspace_alice')
KEY = 'approval-continuation-' + APPROVAL


def request(url, data=None):
    req = urllib.request.Request(url, None if data is None else json.dumps(data).encode(),
                                 {'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def db():
    c = sqlite3.connect(ROOT / 'backend.sqlite', timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init():
    ROOT.mkdir(exist_ok=True)
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS approval (status TEXT, attempt INTEGER, root TEXT)')
        if not c.execute('SELECT count(*) FROM approval').fetchone()[0]:
            c.execute("INSERT INTO approval VALUES ('submitting', 1, NULL)")


def state():
    with db() as c:
        return dict(c.execute('SELECT * FROM approval').fetchone())


def adapter():
    import pytest
    import uvicorn
    from fastapi import FastAPI
    from app.runtime import RuntimeAdapter, SessionConflict
    from tests.test_business_recovery import _root_scoped_adapter
    from tests.test_process_cleanup import FakeHarness
    from tests.conftest import _stable_executor_identity
    mp = pytest.MonkeyPatch()
    root = ROOT / 'adapter'
    root.mkdir(exist_ok=True)
    class TempFactory:
        def mktemp(self, name):
            p = root / name
            p.mkdir(exist_ok=True)
            return p
    identity = _stable_executor_identity.__wrapped__(TempFactory())
    mp.setenv('BYQ_DSH_RELEASE_IDENTITY', str(identity))
    mp.setenv('BYQ_APPROVAL_RECEIPT_ROOT', str(ROOT / 'receipts'))
    FakeHarness.reset()
    FakeHarness.allow_run.set()
    original = FakeHarness.run
    def counted(self, content, **kwargs):
        with (ROOT / 'calls').open('a') as f:
            f.write('model-call\n')
            f.flush()
            os.fsync(f.fileno())
        return original(self, content, **kwargs)
    mp.setattr(FakeHarness, 'run', counted)
    rt = _root_scoped_adapter(root, mp)
    rt.create_session(SESSION, CTX['trace_id'], CTX['owner'], CTX['workspace_id'])
    api = FastAPI()
    @api.get('/ready')
    def ready():
        return {'ready': True}
    @api.get('/internal/runtime/sessions/{session}/prompts/reconcile')
    def inspect(session: str, idempotency_key: str, content_sha256: str):
        (ROOT / 'inspected').touch()
        return rt.reconcile_prompt(session, idempotency_key, content_sha256)
    @api.post('/internal/runtime/sessions/{session}/prompts/reconcile')
    def prepare(session: str, idempotency_key: str, content_sha256: str):
        return rt.prepare_approval_prompt(session, idempotency_key, content_sha256)
    @api.post('/internal/runtime/sessions/{session}/prompt')
    def prompt(session: str, body: dict):
        run = rt.submit_prompt(session, **body)
        return {'accepted': True, 'run_id': run}
    uvicorn.run(api, host='127.0.0.1', port=18765, log_level='warning')


def backend():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/reconcile':
                s = state()
                result = {'pending': False, 'training_receipts': (
                    [{'approval_id': APPROVAL, 'continuation_attempt': s['attempt']}]
                    if s['status'] in ('queued', 'submitting') else [])}
            elif self.path == '/mark':
                # Simulate loss of Gateway after Adapter ACK, before Backend ACK.
                if data.get('status') == 'submitted' and (ROOT / 'hold-submit').exists():
                    (ROOT / 'submit-observed').write_text(data['continuation_root_id'])
                    while (ROOT / 'hold-submit').exists():
                        time.sleep(.05)
                with db() as c:
                    c.execute('BEGIN IMMEDIATE')
                    s = dict(c.execute('SELECT * FROM approval').fetchone())
                    if (data['status'] == 'submitted' and s['status'] == 'submitting'
                            and data['expected_attempt'] == s['attempt']):
                        c.execute("UPDATE approval SET status='submitted', root=?", (data['continuation_root_id'],))
                        result = {'approval': {'continuation_changed': True}}
                    else:
                        result = {'approval': {'continuation_changed': False, 'continuation_attempt': s['attempt']}}
            else:
                self.send_error(404)
                return
            payload = json.dumps(result).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            try:
                self.wfile.write(payload)
            except BrokenPipeError:
                pass
    ThreadingHTTPServer(('127.0.0.1', 18766), Handler).serve_forever()


def gateway():
    from app import main
    from app.auth import Principal
    import httpx
    main.RUNTIME_ADAPTER_URL = 'http://127.0.0.1:18765'
    main.product_api if hasattr(main, 'product_api') else None
    from app import product_api
    product_api.GATEWAY_SERVICE_TOKEN = 'synthetic-gateway-service-' + 'x' * 40
    main.require_runtime_authority = lambda: None
    main._require_session_runtime_authority = lambda s: None
    main._runtime_conversation_payload = lambda s: {'conversation_context': []}
    session = main.ProductSession(CTX['conversation_id'], SESSION, CTX['trace_id'],
                                  Principal(subject=CTX['owner']), CTX['workspace_id'], 'a' * 32)
    main._owned_product_session = lambda *a: session
    def catalog(method, path, principal, workspace_id, *, payload):
        assert principal.subject == CTX['owner'] and workspace_id == CTX['workspace_id']
        return request('http://127.0.0.1:18766/reconcile', payload)
    def mark(method, path, payload, *, headers):
        assert headers['authorization'] == 'Bearer ' + product_api.GATEWAY_SERVICE_TOKEN
        return request('http://127.0.0.1:18766/' + ('reconcile' if path.endswith('/reconcile') else 'mark'), payload)
    main._catalog_request = catalog
    main._backend_request = mark
    delivery = main.TaskContinuationDelivery(ROOT / 'gateway', lambda context: False,
                                              reconcile=main._reconcile_research_receipts)
    delivery.register(session)
    delivery.start()
    while True:
        time.sleep(1)


def wait_until(fn, label, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (OSError, urllib.error.URLError, sqlite3.OperationalError):
            pass
        time.sleep(.1)
    raise AssertionError('timeout: ' + label)


def orchestrate():
    import hashlib
    from app import main
    # This imports Gateway code only when orchestrator is started with its path.
    instruction = main._approval_instruction(APPROVAL, 'approved', 'byq_ml_training_create')
    digest = hashlib.sha256(instruction.encode()).hexdigest()
    query = '?idempotency_key=' + KEY + '&content_sha256=' + digest
    children = []
    def launch(role):
        env = os.environ.copy()
        env['PYTHONPATH'] = ('/adapter:/repo' if role == 'adapter' else '/gateway:/repo')
        p = subprocess.Popen([sys.executable, __file__, role], env=env)
        children.append(p)
        return p
    def kill(p):
        p.kill()
        p.wait(timeout=10)
    def ready():
        return request('http://127.0.0.1:18765/ready')['ready']
    def receipt():
        return request('http://127.0.0.1:18765/internal/runtime/sessions/' + SESSION + '/prompts/reconcile' + query)
    def calls():
        return len((ROOT / 'calls').read_text().splitlines()) if (ROOT / 'calls').exists() else 0
    init()
    b = launch('backend')
    try:
        a = launch('adapter')
        wait_until(ready, 'adapter startup')
        base = 'http://127.0.0.1:18765/internal/runtime/sessions/' + SESSION
        assert request(base + '/prompts/reconcile' + query, {})['state'] == 'prepared'
        g = launch('gateway')
        wait_until(lambda: (ROOT / 'inspected').exists(), 'timer inspected original claim')
        time.sleep(1)
        assert state()['status'] == 'submitting' and calls() == 0
        print('PASS no replay of pre-upgrade claimed model turn', flush=True)
        kill(g)
        # Simulate the original in-flight sender reaching the Adapter.
        original = request(base + '/prompt', {'content': instruction, 'require_model_key': True,
                            'idempotency_key': KEY, 'conversation_context': []})['run_id']
        (ROOT / 'hold-submit').touch()
        g = launch('gateway')
        wait_until(lambda: (ROOT / 'submit-observed').exists(), 'accepted before backend write')
        wait_until(lambda: calls() == 1, 'original model call')
        assert original == (ROOT / 'submit-observed').read_text()
        assert receipt()['run_id'] == original
        kill(g)
        kill(a)
        (ROOT / 'hold-submit').unlink()
        a = launch('adapter')
        wait_until(ready, 'adapter second restart')
        assert receipt()['run_id'] == original
        g = launch('gateway')
        wait_until(lambda: state()['status'] == 'submitted', 'accepted receipt backfill')
        assert state()['root'] == original
        time.sleep(1)
        assert calls() == 1
        print('PASS accepted before acknowledgement, both processes restarted, original root backfilled, zero extra model calls', flush=True)
    finally:
        for p in children:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)


if __name__ == '__main__':
    role = sys.argv[1]
    {'adapter': adapter, 'backend': backend, 'gateway': gateway, 'run': orchestrate}[role]()
