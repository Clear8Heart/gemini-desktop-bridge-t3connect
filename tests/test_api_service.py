import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
from api_http import make_server
from api_service import NativeDesktop, TaskService
from api_store import Store
from model_identity import TIERS


class FakeDesktop:
    def __init__(self):
        self.requests = []
        self.answers = []
        self.outcome = {'status': 'completed', 'reply': 'confirmed'}
        self.finished = threading.Event()

    def catalog(self):
        return [{'available': True, 'label': '深度、Neon', 'efforts': [{'value': 'high'}]},
                {'available': True, 'label': '日常、Helium'}]

    def submit(self, args):
        self.requests.append(args)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def query(self, tid):
        return {'status':'completed', 'reply':'confirmed'} if self.finished.is_set() else self.outcome

    def stop(self, tid):
        return {'status':'task_failed', 'code':'gemini_turn_stopped'}

    def answer(self, tid, question, answers):
        self.answers.append(answers)
        self.finished.set()
        return {'status':'input_submitted'}


class NativeServerStub:
    def __init__(self, root):
        self.SUPPORT = root
        self.calls = []
        self.stop_ids = []
        self.answer_ids = []
        self.health = {'status': 'ready'}
        self.probe = {'status': 'ready', 'submission_probe': True, 'pid': 7}
        self.admission = {'status': 'ready', 'pid': 7}
        self.legacy_task_id = None

    def call(self, name, args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name == 'gemini_submit_task':
            return {'status': 'running'}
        if name == 'gemini_health':
            return self.health
        if name == 'gemini_get_result':
            if self.legacy_task_id and args['task_id'] != self.legacy_task_id:
                return {'task_id': args['task_id'], 'status': 'unknown_task'}
            return {'task_id': args['task_id'], 'status': 'completed',
                    'reply_markdown': '# 已交付', 'reply': '已交付'}
        return {'status': 'ready'}

    def stop_task(self, task_id):
        self.stop_ids.append(task_id)
        if self.legacy_task_id and task_id != self.legacy_task_id:
            return {'task_id': task_id, 'status': 'unknown_task'}
        return {'task_id': task_id, 'status': 'task_failed', 'code': 'gemini_turn_stopped'}

    def answer_task_input(self, task_id, question, options, answers, *, cancelled):
        self.answer_ids.append((task_id, question, options, answers, cancelled))
        if self.legacy_task_id and task_id != self.legacy_task_id:
            return {'task_id': task_id, 'status': 'unknown_task'}
        return {'task_id': task_id, 'status': 'input_submitted'}

    def daemon_ping(self, *, timeout):
        return self.probe

    def invoke_daemon(self, action, budget):
        self.calls.append((action, budget, {}))
        return self.admission


class NativeDesktopAdapterTests(unittest.TestCase):
    def test_capture_session_and_markdown_are_isolated_from_real_server(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = NativeDesktop(NativeServerStub(root))
            first = {'task_id': NativeDesktop.task_id('turn-one'), 'message': 'hello'}
            native.submit(first)
            submit = native.server.calls[0]
            self.assertEqual(submit[2], {'acp_session': first['task_id']})

            continuation = {'task_id': NativeDesktop.task_id('turn-two'),
                            'continue_from_task_id': NativeDesktop.task_id('turn-one'),
                            'message': 'again'}
            native.submit(continuation)
            self.assertEqual(native.server.calls[1][2], {'acp_session': None})
            result = native.query('turn-one')
            self.assertEqual(result['reply_markdown'], '# 已交付')
            self.assertEqual(result['reply'], '已交付')

    def test_legacy_task_ids_are_used_for_query_controls_and_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = NativeServerStub(root)
            server.legacy_task_id = 'turn-legacy'
            native = NativeDesktop(server)
            question = {'text': '选择', 'options': ['是']}
            self.assertEqual(native.query('turn-legacy')['task_id'], 'turn-legacy')
            self.assertEqual(native.stop('turn-legacy')['task_id'], 'turn-legacy')
            self.assertEqual(native.answer('turn-legacy', question, ['是'])['task_id'], 'turn-legacy')
            payload = b'generated'
            output = root/'outputs'/'turn-legacy'
            output.mkdir(parents=True)
            artifact = output/'note.md'
            artifact.write_bytes(payload)
            result = {'media': [{'name': 'note.md', 'path': str(artifact), 'mime_type': 'text/markdown',
                                 'bytes': len(payload), 'digest': hashlib.sha256(payload).hexdigest()}]}
            self.assertEqual(list(native.artifacts('turn-legacy', result)),
                             [('note.md', 'text/markdown', payload)])

    def test_ready_checks_existing_submission_readiness_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            server = NativeServerStub(Path(directory))
            native = NativeDesktop(server)
            self.assertTrue(native.ready())
            self.assertEqual(server.calls[-1][0], 'submit-readiness')
            server.admission = {'status': 'login_required', 'pid': 7}
            self.assertFalse(native.ready())


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.desktop = FakeDesktop()
        self.store = Store(self.root/'api.sqlite')
        self.service = TaskService(self.store, self.desktop, 'lamac', poll=0.02)
        self.addCleanup(self.service.close)
        self.http = make_server(0, self.service, lambda key: {'a':'alice', 'b':'bob'}.get(key))
        th = threading.Thread(target=lambda: self.http.serve_forever(0.02), daemon=True)
        th.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def request(self, path='/v1/turns', body=None, client='a', key=None):
        conn = HTTPConnection('127.0.0.1', self.http.server_port, timeout=4)
        headers = {'Authorization':'Bearer '+client, 'Content-Type':'application/json'}
        if key:
            headers['Idempotency-Key'] = key
        try:
            conn.request('GET' if body is None else 'POST', path, None if body is None else json.dumps(body), headers)
            r = conn.getresponse()
            raw = r.read()
            return r.status, raw.decode() if r.getheader('Content-Type').startswith('text/event-stream') else json.loads(raw)
        finally:
            conn.close()

    def await_status(self, tid, status):
        for _ in range(100):
            result = self.service.get('alice', tid)
            if result['status'] == status:
                return result
            time.sleep(0.015)
        self.fail(result)

    def test_retry_and_explicit_session(self):
        body = {'input':'hello', 'session_id':'my-thread', 'model':TIERS['deep'][0]+'@lamac'}
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: self.request(body=body,key='same'),range(4)))
        self.assertTrue(all(status==202 for status,_ in rows),rows)
        tid, = {r['turn_id'] for _,r in rows}
        self.await_status(tid, 'completed')
        self.assertEqual(len(self.desktop.requests), 1)
        self.assertEqual(self.desktop.requests[0]['model'], '深度、Neon')
        self.assertEqual(self.request(body=dict(body,input='other'),key='same')[0],409)
        self.assertEqual(self.request('/v1/turns/'+tid, client='b')[0],404)
        nxt = self.request(body=dict(body,input='continue'))[1]['turn_id']
        self.await_status(nxt,'completed')
        self.assertEqual(self.desktop.requests[1]['continue_from_task_id'],tid)
        _,sse = self.request('/v1/turns/'+tid+'/events?after=1')
        self.assertIn('turn.completed',sse)
        self.assertNotIn('turn.queued',sse)

    def test_image_and_legacy_slug_reach_desktop(self):
        png = (Path(__file__).parents[1]/'console/Brand/Resources/Otter.png').read_bytes()
        url = 'data:image/png;base64,' + base64.b64encode(png).decode()
        body = {'model': 'gemini-neon-task','stream': True, 'reasoning_effort':'high', 'messages':[
            {'role':'user','content':[{'type':'text','text':'inspect'}, {'type':'image_url','image_url':{'url':url}}]}]}
        status, frames = self.request('/v1/chat/completions',body)
        self.assertEqual(status, 200)
        self.assertIn('[DONE]',frames)
        self.assertIn('confirmed',frames)
        args, = self.desktop.requests
        self.assertEqual(Path(args['files'][0]).read_bytes(),png)
        self.assertEqual(args['effort'],'high')

    def test_cannot_silently_substitute_model_or_node(self):
        for spec in ({'model':'gemini-neon@win-mac'}, {'model':'gemini-carbon'}, {'model':'gemini-neon-chat'},
                     {'model':'gemini-helium','effort':'high'}, {'tools':[{'type':'function'}]}):
            self.assertGreaterEqual(self.request(body=dict(input='test',**spec))[0],400,spec)
        self.assertFalse(self.desktop.requests)

    def test_control_and_single_answer(self):
        self.desktop.outcome = {'status':'attention_required','phase':'user_input_required',
                                'input_question':'which?', 'input_options':['A','B'], 'input_multi_select':True}
        tid = self.request(body={'input':'ask'})[1]['turn_id']
        question = self.await_status(tid,'needs_input')['question']
        url = '/v1/turns/'+tid+'/input'
        body = {'question_id':question['id'],'answers':['A','B']}
        self.assertEqual(self.request(url,dict(body, question_id='stale'))[0],409)
        self.assertEqual(self.request(url,body)[0],200)
        self.assertEqual(self.request(url,body)[0],409)
        self.await_status(tid,'completed')
        self.assertEqual(self.desktop.answers,[['A','B']])

    def test_disconnect_unknown_never_resubmits(self):
        self.desktop.outcome = OSError('ambiguous submission')
        body={'input':'test','session_id':'pinned'}
        tid = self.request(body=body,key='retry')[1]['turn_id']
        self.await_status(tid,'verifying_delivery')
        self.assertEqual(self.request(body=body,key='retry')[1]['turn_id'],tid)
        self.assertEqual(self.request(body=body,key='next')[0],409)
        self.service.close()
        self.desktop.finished.set()
        self.service = TaskService(self.store,self.desktop,'lamac',poll=0.02)
        self.addCleanup(self.service.close)
        self.await_status(tid,'completed')
        self.assertEqual(len(self.desktop.requests),1)

    def test_two_entry_points_agree_before_one_submission(self):
        from api_grants import Voter, Quorum
        votes = [Voter(name,self.root/f'{name}.sqlite') for name in ('deemac','lamac','win-mac')]
        peer = TaskService(Store(self.root/'other.sqlite'),self.desktop,'win-mac',poll=0.02,quorum=Quorum(votes))
        self.addCleanup(peer.close)
        self.service.quorum = Quorum(votes)
        self.desktop.outcome = {'status':'running'}
        session = {'session_id':'alpha','parts':[{'type':'text','text':'run'}]}
        with ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(lambda s:s.submit('alice','key',session),[self.service,peer]))
        for _ in range(200):
            states = [s.get('alice',turn['turn_id']) for s,turn in [(self.service,first),(peer,second)]]
            if any(t['status']=='failed' for t in states) and self.desktop.requests:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.desktop.requests),1)
        self.assertEqual(sorted(t['status'] for t in states),['failed','running'])
        blocked = next(t for t in states if t['status']=='failed')
        self.assertEqual(blocked['code'],'owned_elsewhere')
        self.assertEqual(blocked['original_turn_id'],self.desktop.requests[0]['task_id'])
        self.desktop.finished.set()

    def test_lost_quorum_during_completion_replays_only_the_release(self):
        from api_grants import Voter, Quorum
        peers = [Voter(name,self.root/f'{name}.sqlite') for name in ('deemac','lamac','win-mac')]
        self.service.quorum = Quorum(peers)
        self.desktop.outcome = {'status':'running'}
        tid = self.request(body={'input':'test', 'session_id':'held'},key='one')[1]['turn_id']
        turn = self.await_status(tid,'running')
        self.service.quorum = Quorum(peers[:1])
        self.desktop.finished.set()
        self.await_status(tid,'completed')
        self.service.close()
        self.assertEqual([r['turn_id'] for r in self.store.releases()],[tid])
        restored = Quorum(peers)
        self.assertTrue(restored.confirm(self.store.grant(turn)))
        reopened = TaskService(self.store,self.desktop,'lamac',quorum=restored)
        self.addCleanup(reopened.close)
        self.assertFalse(restored.confirm(self.store.grant(turn)))
        self.assertEqual(self.store.releases(),[])
        self.assertEqual(len(self.desktop.requests),1)

    def test_no_quorum_never_calls_desktop(self):
        from api_grants import Voter, Quorum
        self.service.quorum = Quorum([Voter('deemac',self.root/'single.sqlite')])
        tid = self.request(body={'input':'do not dispatch'},key='no-quorum')[1]['turn_id']
        self.assertEqual(self.await_status(tid,'failed')['code'],'no_quorum')
        self.assertEqual(self.desktop.requests,[])

    def test_queued_steer_runs_once_in_original_session_after_completion(self):
        self.desktop.outcome = {'status':'running'}
        tid = self.request(body={'input':'first','session_id':'chain'})[1]['turn_id']
        self.await_status(tid,'running')
        for _ in range(2):
            code, turn = self.request('/v1/turns/'+tid+'/steer',{'text':'second','message_id':'m1'})
            self.assertEqual((code,turn['steering']),(200,'queued_for_next_turn'))
        self.assertEqual(len(self.desktop.requests),1)
        self.desktop.finished.set()
        original = self.await_status(tid,'completed')
        next_turn = self.await_status(original['next_turn_id'],'completed')
        self.assertEqual(next_turn['session_id'],'chain')
        self.assertEqual(self.desktop.requests[1]['continue_from_task_id'],tid)
        self.assertEqual(self.desktop.requests[1]['message'],'second')
        self.assertEqual(len(self.desktop.requests),2)
        self.assertNotIn('second',json.dumps(self.store.events('alice',tid)))

    def test_cancel_discards_queued_steer(self):
        self.desktop.outcome = {'status':'running'}
        tid = self.request(body={'input':'test'})[1]['turn_id']
        self.await_status(tid,'running')
        self.service.control('alice',tid,'steer',{'text':'do not send'})
        result = self.service.control('alice',tid,'cancel',{})
        self.assertEqual(result['discarded_instructions'],1)
        self.assertEqual(len(self.desktop.requests),1)
        self.assertEqual(self.store.open_turns(),[])

    def test_cancel_is_idempotent_and_failure_is_not_success(self):
        self.desktop.outcome={'status':'running'}
        tid = self.request(body={'input':'long'})[1]['turn_id']
        self.await_status(tid,'running')
        for _ in range(2):
            status, result = self.request('/v1/turns/'+tid+'/cancel',{})
            self.assertEqual((status,result['status']),(200,'cancelled'))
        self.desktop.outcome={'status':'task_failed','code':'failed'}
        self.assertEqual(self.request('/v1/responses',{'model':'gemini-neon','input':'fail'})[0],502)
