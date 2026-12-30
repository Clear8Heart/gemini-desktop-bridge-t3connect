"""Real loopback Web → Bridge requests with a temporary ledger and a fake AX device."""
from pathlib import Path
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'bridge'))
from api_grants import Voter
from api_http import make_server
from api_mesh import Mesh
from api_store import Store
from api_web import WebRouter
from test_api_service import FakeDesktop


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        models = [{'id':'gemini-neon-task', 'thinking_levels':['high','low']}, {'id':'gemini-video'}]
        self.wfile.write(json.dumps({'data':models}).encode())

    def do_POST(self):
        self.server.calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        if self.server.failure == 'wait':
            self.server.blocked.set()
            self.server.release.wait(3)
            return
        if self.server.failure == 'auth':
            self.send_error(403, 'No account is ready (private test marker)')
            return
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.end_headers()
        for delta in ({'reasoning_content':'progress'}, {'content':'**hello**'}):
            self.wfile.write(('data: '+json.dumps({'choices':[{'delta':delta}]})+'\n\n').encode())
        if self.server.failure != 'cut':
            self.wfile.write(b'data: [DONE]\n\n')


class Device(FakeDesktop):
    available = True

    def ready(self):
        return self.available


class WebTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.backend = ThreadingHTTPServer(('127.0.0.1',0), Backend)
        self.backend.blocked = threading.Event()
        self.backend.release = threading.Event()
        self.addCleanup(self.backend.release.set)
        self.backend.calls = []
        self.backend.failure = ''
        self.start(self.backend)
        self.device = Device()
        self.web = WebRouter({'url':f'http://127.0.0.1:{self.backend.server_port}'})
        self.mesh = Mesh(Voter('local',root/'votes'),[],Store(root/'turns'),self.device,
                         {'local':{'role':'primary','account_group':'local','capacity':1,'max_capacity':2}},web=self.web)
        self.addCleanup(self.mesh.close)
        self.http = make_server(0,self.mesh,lambda token:'client' if token=='test' else None,poll_interval=.01)
        self.start(self.http)

    def start(self, server):
        threading.Thread(target=server.serve_forever,args=(.01,),daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, path='/v1/chat/completions', *, token='test', key='key', **params):
        conn = http.client.HTTPConnection('127.0.0.1',self.http.server_port,timeout=5)
        body = dict(messages=[{'role':'user','content':'hi'}],**params) if path.endswith('/completions') else None
        try:
            conn.request('POST' if body else 'GET',path,json.dumps(body) if body else None,
                         {'Authorization':'Bearer '+token,'Content-Type':'application/json','Idempotency-Key':key})
            res = conn.getresponse()
            data = res.read().decode()
            return res.status, res.getheader('X-Bridge-Driver'), data if data.startswith('data:') else json.loads(data)
        finally:
            conn.close()

    def test_text_http_and_idempotency_without_ax(self):
        self.device.available = False
        self.assertEqual(self.call('/ready')[2]['active_driver'],'web2api_gemini')
        self.assertEqual([x['id'] for x in self.call('/v1/models')[2]['data']],['gemini-neon-task'])
        opts = dict(model='gemini-neon-task@think=high')
        status,driver,result = self.call(**opts)
        self.assertEqual((status,driver),(200,'web2api_gemini'))
        message = result['choices'][0]['message']
        self.assertEqual((message['content'],message['reasoning_content']),('**hello**','progress'))
        self.assertEqual(self.call(**opts)[2]['id'],result['id'])
        self.assertEqual(len(self.backend.calls),1)
        self.assertEqual(self.backend.calls[0]['reasoning_effort'],'high')
        self.assertEqual(self.device.requests,[])

    def test_web_selection_reports_model_and_effort_separately(self):
        self.assertEqual(
            self.web.selection_reason({
                "model": "gemini-helium-task",
                "effort": "low",
                "parts": [{"type": "text", "text": "hi"}],
                "web_chat": True,
            }),
            "web_model_unavailable",
        )
        self.assertEqual(
            self.web.selection_reason({
                "model": "gemini-neon-task",
                "effort": "ultra",
                "parts": [{"type": "text", "text": "hi"}],
                "web_chat": True,
            }),
            "web_effort_unavailable",
        )

    def test_stream_and_midstream_cut_never_replay(self):
        status,driver,frames = self.call(stream=True,model='gemini-neon-task(low)')
        self.assertEqual((status,driver),(200,'web2api_gemini'))
        self.assertIn('reasoning_content',frames)
        self.assertEqual(frames.count('**hello**'),1)
        self.assertIn('[DONE]',frames)
        self.backend.failure='cut'
        frames = self.call(stream=True,key='cut')[2]
        self.assertIn('web_stream_interrupted',frames)
        self.assertEqual(self.device.requests,[])
        self.assertFalse(self.mesh.local.store.open_turns())

    def test_auth_fallback_is_redacted_and_replay_is_native(self):
        self.backend.failure='auth'
        status,driver,result = self.call(model='gemini-neon-task',reasoning={'effort':'high'})
        self.assertEqual((status,driver),(200,'macos_gemini'))
        self.assertEqual(self.device.requests[0]['effort'],'high')
        self.assertEqual(self.call(model='gemini-neon-task',reasoning={'effort':'high'})[2]['id'],result['id'])
        self.assertEqual(len(self.device.requests),1)
        health=self.call('/health')[2]
        self.assertTrue(health['last_fallback_alert']['cookie_alert'])
        self.assertNotIn('private test marker',json.dumps(health))
        self.assertTrue(self.call('/ready')[2]['fallback_active'])

    def test_permissions_drain_and_native_binding(self):
        self.assertEqual(self.call(token='bad')[0],401)
        self.assertEqual(self.call(session_id='bound')[1],'macos_gemini')
        self.mesh.set_intake({'draining':True})
        self.assertEqual(self.call(key='new')[0],503)
        self.assertEqual(self.call('/ready')[0],503)
        self.assertFalse(self.backend.calls)

    def test_disabled_fallback_rejects_auth_failure(self):
        self.web.fallback = False
        self.backend.failure='auth'
        self.assertEqual(self.call()[0],502)
        self.assertFalse(self.device.requests)

    def test_mcp_uses_the_same_authenticated_driver(self):
        from api_cli import Client
        client = Client(self.http.server_port,'test')
        self.assertEqual(client.call('bridge_health',{})['active_driver'],'web2api_gemini')
        result = client.rpc(dict(id=1,method='tools/call',params=dict(name='bridge_submit_task',arguments={'message':'test'})))
        task = result['result']['structuredContent']
        self.assertEqual(task['reply'],'**hello**')
        self.assertEqual(client.call('bridge_get_result',{'task_id':task['task_id']})['driver'],'web2api_gemini')
        with self.assertRaises(ValueError):
            Client(self.http.server_port,'bad').call('bridge_list_models',{})

    def test_cancellation_closes_web_without_invoking_ax(self):
        from concurrent.futures import ThreadPoolExecutor
        self.backend.failure='wait'
        with ThreadPoolExecutor(1) as executor:
            response = executor.submit(self.call)
            self.assertTrue(self.backend.blocked.wait(2))
            turn, = self.mesh.local.store.open_turns()
            self.mesh.control('client',turn['turn_id'],'cancel',{})
            self.assertEqual(response.result(timeout=2)[0],409)
        self.assertEqual(self.mesh.get('client',turn['turn_id'])['status'],'cancelled')
        self.assertFalse(self.device.requests)

    def test_absent_backend_falls_back_and_explicit_ax_skips_http(self):
        self.backend.shutdown()
        self.backend.server_close()
        self.assertEqual(self.call()[1],'macos_gemini')
        self.assertTrue(self.call('/ready')[2]['fallback_active'])
        self.assertFalse(self.call('/health')[2]['last_fallback_alert']['cookie_alert'])
        self.web.primary='macos_gemini'
        self.assertEqual(self.call(key='next')[1],'macos_gemini')
        self.assertEqual(len(self.device.requests),2)

    def test_reject_remote_target(self):
        with self.assertRaises(ValueError):
            WebRouter({'url':'http://example.com:18007'})
