"""Synthetic Adapter transport for browser/Gateway integration only. Optional isolated loopback ACP only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from threading import Condition
import json, hashlib, time, re, os
from urllib.request import Request, urlopen

BOOT = 'a' * 32
sessions = {}
condition = Condition()

def receipt(root, sequence, outcome):
    event = {'schema_version':'agent-run-lifecycle.v1','root_run_id':root,'sequence':sequence,'outcome':outcome}
    return {'schema_version':'agent-run-lifecycle-receipt.v1','sequence':sequence,'root_run_id':root,
        'event_sha256':hashlib.sha256(json.dumps(event,sort_keys=True,separators=(',',':')).encode()).hexdigest()}

class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *args): pass
    def respond(self, code, data):
        body=json.dumps(data).encode(); self.send_response(code); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        path=urlsplit(self.path).path
        if path == '/internal/runtime/authority':
            return self.respond(200,{'schema_version':'byq-runtime-adapter-authority.v1','boot_id':BOOT,'status':'ready'})
        if path == '/fixture/observed':
            return self.respond(200,{key:val['prompts'] for key,val in sessions.items()})
        match=re.fullmatch(r'/internal/runtime/sessions/([^/]+)/(events|terminal-evidence|recovery-binding)',path)
        if not match or match[1] not in sessions: return self.respond(404,{})
        sid, action=match.groups(); session=sessions[sid]
        if action == 'recovery-binding': return self.respond(404,{})
        if action == 'terminal-evidence':
            root=parse_qs(urlsplit(self.path).query)['root_run_id'][0]
            for e in session['events']:
                if e['kind']=='session.result' and e['payload']['run_id']==root:
                    seq=e['sequence']; return self.respond(200,{'schema_version':'byq-runtime-terminal-evidence.v1',
                        'session_id':sid,'boot_id':BOOT,'root_run_id':root,'sequence':seq,'outcome':'completed',
                        'receipt':receipt(root,seq,'completed')})
            return self.respond(404,{})
        self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.send_header('Connection','close'); self.end_headers()
        cursor=0
        try:
            while True:
                with condition:
                    while cursor == len(session['events']): condition.wait(1)
                    event=session['events'][cursor]; cursor+=1
                self.wfile.write(('data: '+json.dumps(event)+'\n\n').encode()); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError): pass
    def do_POST(self):
        path=urlsplit(self.path).path
        body=json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))) or b'{}')
        if path=='/internal/runtime/sessions':
            sid=body['session_id']
            if body.get('attach_live_only') and sid not in sessions: return self.respond(404,{})
            sessions.setdefault(sid,{'trace':body['trace_id'],'events':[],'prompts':[]})
            return self.respond(200,{'status':'ready','boot_id':BOOT,'sequence':len(sessions[sid]['events'])})
        match=re.fullmatch(r'/internal/runtime/sessions/([^/]+)/(prompt|terminal-receipt|release)',path)
        if not match or match[1] not in sessions: return self.respond(404,{})
        sid, action=match.groups(); session=sessions[sid]
        if action=='terminal-receipt': return self.respond(200,body)
        if action=='release': return self.respond(200,{'status':'released'})
        with condition:
            session['prompts'].append(body)
            answer = '记录基准值 387.25，版本 R17。' if len(session['prompts']) == 1 else '第二期合成值 399.71，版本 R18。'
            if os.environ.get('BYQ_BROWSER_ACP') == '1':
                host = 'old-acp' if len(session['prompts']) == 1 else 'new-acp'
                req = Request('http://'+host+':8800/', json.dumps(body).encode(), {'Content-Type':'application/json'})
                with urlopen(req, timeout=120) as response: answer = json.load(response)['answer']
            root=hashlib.sha256(body['idempotency_key'].encode()).hexdigest()[:32]
            def emit(kind,payload):
                session['events'].append({'session_id':sid,'trace_id':session['trace'],'source':'runtime-adapter',
                    'sequence':len(session['events'])+1,'timestamp':'2026-12-20T00:00:00+00:00','kind':kind,'payload':payload})
            emit('session.started',{'run_id':root})
            emit('session.prompt.accepted',{'run_id':root,'message_id':body['idempotency_key'],
                'content_sha256':hashlib.sha256(body['content'].encode()).hexdigest()})
            emit('agent.output.delta',{'schema_version':'workflow-answer.v1','channel':'answer','truncated':False,
                'delta':answer})
            emit('session.result',{'run_id':root})
            condition.notify_all()
        return self.respond(202,{'accepted':True,'run_id':root})

ThreadingHTTPServer(('0.0.0.0',8400),Handler).serve_forever()
