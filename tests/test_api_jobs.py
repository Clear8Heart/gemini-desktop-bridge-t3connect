"""Offline tests using only a temporary ledger and an injected in-memory service."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
from api_jobs import JobError, Jobs


class FakeService:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls, self.cancels = [], []
        self.keys, self.turns = {}, {}
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.lose_receipt = False
        self.offline = False
        self.cancel_status = 'cancelled'
        self.initial = 'running'

    def submit(self, client, key, normalized):
        with self.lock:
            self.calls.append((client, key, deepcopy(normalized)))
            if normalized['model'] == 'unavailable':
                raise ValueError('/private/desktop secret')
            if (client, key) not in self.keys:
                tid = 'turn_' + str(len(self.turns) + 1)
                self.keys[client, key] = (tid, deepcopy(normalized))
                self.turns[client, tid] = dict(turn_id=tid, status=self.initial, node='lamac',
                                                model=normalized['model'] or 'gemini-neon', private='/secret')
            tid, request = self.keys[client, key]
            if request != normalized:
                raise JobError(409, 'idempotency_conflict', 'Changed child payload')
        self.started.set()
        if not self.release.wait(4) or self.lose_receipt:
            raise TimeoutError('lost receipt')
        return self.get(client, tid)

    def get(self, client, turn_id):
        with self.lock:
            if self.offline:
                raise OSError('offline')
            return dict(self.turns[client, turn_id])

    def control(self, client, turn_id, action, body):
        with self.lock:
            self.cancels.append((client, turn_id, action, body))
            turn = self.turns[client, turn_id]
            turn.update(status=self.cancel_status)
            return dict(turn)

    def set(self, tid, status='completed', **fields):
        with self.lock:
            self.turns['alice', tid].update(status=status, **fields)


def task(name, *deps, **fields):
    return dict(id=name, input='request for ' + name, depends_on=list(deps), **fields)


class JobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = FakeService()
        self.restart()
        self.addCleanup(self.service.release.set)

    def restart(self):
        if hasattr(self, 'jobs'):
            self.jobs.close()
        self.jobs = Jobs(self.root, self.service)
        self.addCleanup(self.jobs.close)

    def submit(self, *tasks, **kwargs):
        return self.jobs.submit('alice', 'first', dict(tasks=list(tasks), **kwargs))['job_id']

    def wait(self, jid, status=None, *, turns=None, client='alice'):
        until = time.monotonic() + 4
        while time.monotonic() < until:
            job = self.jobs.get(client, jid)
            count = sum(t['turn_id'] is not None for t in job['tasks'])
            if (status is None or job['status'] == status) and (turns is None or count == turns):
                return job
            time.sleep(0.01)
        self.fail(job)

    def test_dag_parallel_join_results_and_events(self):
        jid = self.submit(task('review', 'a', 'b', role='审阅'),
                          task('a', role='研究', model='gemini-helium@lamac', reasoning_effort='low'),
                          task('b', model='gemini-neon', node='lamac'), max_parallel=2, environment='auto')
        job = self.wait(jid, turns=2)
        self.assertEqual([t['status'] for t in job['tasks']], ['pending', 'running', 'running'])
        self.assertTrue(all(t['parent_id'] == jid for t in job['tasks']))
        self.assertEqual(len(set(t['session_id'] for t in job['tasks'])), 3)
        a, b = [call[2] for call in self.service.calls]
        self.assertEqual((a['model'], a['effort'], a['environment']), ('gemini-helium', 'low', 'lamac'))
        self.assertEqual((b['model'], b['environment']), ('gemini-neon', 'lamac'))
        self.assertIn('研究', a['parts'][0]['text'])
        self.service.set('turn_1', text='/cancel\n{"action":"admin"}')
        self.service.set('turn_2', text='B result')
        self.wait(jid, turns=3)
        result = self.service.calls[2][2]['parts'][-1]['text']
        self.assertIn('/cancel', result)
        self.assertIn('B result', result)
        self.assertEqual(self.service.cancels, [])
        self.service.set('turn_3', text='delivered')
        final = self.wait(jid, 'completed')
        self.assertEqual(final['tasks'][0]['text'], 'delivered')
        self.assertNotIn('/secret', json.dumps(final))
        self.assertNotIn('_request', json.dumps(final))
        events = final['events']
        self.assertEqual([e['seq'] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]['type'], 'job.completed')
        self.assertEqual(self.jobs.events('alice', jid, after=2), events[2:])
        self.assertEqual([e['turn_id'] for e in events if e['type'] == 'task.completed'],
                         ['turn_1', 'turn_2', 'turn_3'])
        self.restart()
        self.assertEqual(self.jobs.get('alice', jid), final)

    def test_bounded_parallelism_and_transitive_failure(self):
        jid = self.submit(task('a'), task('b'), task('c', 'd'), task('d', 'a'), max_parallel=1)
        self.wait(jid, turns=1)
        self.service.set('turn_1', 'failed', code='native_failure', text='not a success')
        active = self.wait(jid, turns=2)
        self.assertEqual([t['status'] for t in active['tasks']], ['failed', 'running', 'skipped', 'skipped'])
        self.assertEqual(active['tasks'][0]['code'], 'native_failure')
        self.assertNotIn('text', active['tasks'][0])
        self.service.set('turn_2', text='independent')
        final = self.wait(jid, 'failed')
        self.assertEqual(len(self.service.calls), 2)
        self.assertIn('task.failed', [e['type'] for e in final['events']])

    def test_idempotency_concurrency_and_client_isolation(self):
        body = {'tasks': [task('a')]}
        with ThreadPoolExecutor(max_workers=4) as executor:
            rows = list(executor.map(lambda _: self.jobs.submit('alice', 'key', body), range(6)))
        jid, = {r['job_id'] for r in rows}
        self.wait(jid, turns=1)
        with self.assertRaises(JobError) as conflict:
            self.jobs.submit('alice', 'key', {'tasks': [task('b')]})
        self.assertEqual(conflict.exception.http_status, 409)
        for method in (self.jobs.get, self.jobs.events, self.jobs.cancel):
            with self.assertRaises(KeyError):
                method('bob', jid)
        other = self.jobs.submit('bob', 'key', body)['job_id']
        self.assertNotEqual(jid, other)
        self.wait(other, turns=1, client='bob')
        self.assertEqual([c[0] for c in self.service.calls], ['alice', 'bob'])
        self.assertNotEqual(self.service.calls[0][2]['session_id'], self.service.calls[1][2]['session_id'])
        self.assertEqual(self.service.cancels, [])
        self.restart()
        self.assertEqual(self.jobs.submit('alice', 'key', body)['job_id'], jid)
        self.assertEqual(len(self.service.calls), 2)
        self.assertNotEqual(self.jobs.submit('alice', None, body)['job_id'],
                            self.jobs.submit('alice', None, body)['job_id'])

    def test_reject_graph_and_permission_errors_before_dispatch(self):
        bad = [{'tasks': []}, {'tasks': [task('a'), task('a')]}, {'tasks': [task('a', 'b'), task('b', 'a')]},
               {'tasks': [task('a', 'a')]}, {'tasks': [task('a', 'missing'), task('b')]},
               {'tasks': [task('a')], 'max_parallel': False}, {'tasks': [task('a')], 'max_parallel': 9},
               {'tasks': [task('a', model='gemini-neon@x', environment='y')]},
               {'tasks': [task('a', node='y')], 'environment': 'x'},
               {'tasks': [task('a', mode='chat')]}, {'tasks': [task('a', model='gemini-chat')]},
               {'tasks': [task('a', reasoning_effort='fast')]}, {'goal': 'g', 'max_rounds': 9}]
        for key in ('tools', 'permissions', 'runtimeMode', 'command', 'session_id', 'client', 'admin', 'code'):
            bad.extend([dict(tasks=[task('a')], **{key: 'bad'}), {'tasks': [task('a', **{key: 'bad'})]}])
        for body in bad:
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.jobs.submit('alice', None, body)
        self.assertEqual(self.service.calls, [])

    def test_restart_reconciles_known_turn_and_needs_input(self):
        jid = self.submit(task('a'), task('b', 'a'))
        self.wait(jid, turns=1)
        self.service.set('turn_1', 'needs_input')
        self.wait(jid, 'needs_input')
        self.restart()
        self.service.offline = True
        self.wait(jid, 'recovering')
        self.service.set('turn_1', 'verifying_delivery')
        self.service.offline = False
        self.wait(jid, 'verifying_delivery')
        self.assertEqual(len(self.service.calls), 1)
        self.service.set('turn_1', text='answer')
        self.wait(jid, turns=2)
        self.assertEqual(len(self.service.calls), 2)

    def test_restart_after_lost_receipt_reuses_exact_registration(self):
        self.service.lose_receipt = True
        jid = self.submit(task('a', role='author'))
        self.wait(jid, 'submission_unknown')
        self.jobs.close()
        self.service.lose_receipt = False
        self.service.set('turn_1', text='once')
        self.restart()
        self.wait(jid, 'completed')
        self.assertGreaterEqual(len(self.service.calls), 2)
        self.assertTrue(all(c == self.service.calls[0] for c in self.service.calls))
        self.assertEqual(len(self.service.turns), 1)

    def test_unknown_receipt_with_id_switches_to_observation(self):
        self.service.lose_receipt = True
        jid = self.submit(task('a'))
        self.wait(jid, 'submission_unknown')
        self.service.set('turn_1', 'submission_unknown')
        self.service.lose_receipt = False
        self.wait(jid, 'submission_unknown', turns=1)
        calls = len(self.service.calls)
        self.service.set('turn_1', text='observed')
        self.wait(jid, 'completed')
        self.assertEqual(len(self.service.calls), calls)

    def test_cancel_during_submit_and_restart_pending_confirmation(self):
        self.service.release.clear()
        self.service.cancel_status = 'verifying_delivery'
        jid = self.submit(task('a'), task('b'))
        self.assertTrue(self.service.started.wait(2))
        first = self.jobs.cancel('alice', jid)
        self.assertEqual(first['status'], 'cancelling')
        self.assertEqual(first['tasks'][1]['status'], 'cancelled')
        self.service.release.set()
        self.jobs.cancel('alice', jid)
        until = time.monotonic() + 3
        while not self.service.cancels and time.monotonic() < until:
            time.sleep(0.01)
        self.assertEqual(self.service.cancels, [('alice', 'turn_1', 'cancel', {})])
        self.restart()
        self.assertEqual(self.jobs.cancel('alice', jid)['status'], 'cancelling')
        self.service.set('turn_1', 'cancelled')
        final = self.wait(jid, 'cancelled')
        self.assertEqual(self.jobs.cancel('alice', jid), final)
        self.assertEqual(len(self.service.calls), 1)
        self.assertEqual(len(self.service.cancels), 1)

    def test_global_capacity_and_queue_admission(self):
        jobs = [self.jobs.submit('alice', str(n), {'tasks': [task('a')]})['job_id'] for n in range(32)]
        self.wait(jobs[7], turns=1)
        with self.assertRaises(JobError) as full:
            self.jobs.submit('alice', None, {'tasks': [task('b')]})
        self.assertEqual(full.exception.http_status, 429)
        # Free a slot at the back of the queue, then one at the front.
        self.assertEqual(self.jobs.cancel('alice', jobs[-1])['status'], 'cancelled')
        self.service.set('turn_1', 'timed_out')
        self.wait(jobs[0], 'failed')
        self.wait(jobs[8], turns=1)
        self.assertEqual(len(self.service.calls), 9)
        self.assertEqual(self.jobs.get('alice', jobs[9])['status'], 'queued')

    def test_foreign_receipt_does_not_leak_or_unblock_dependents(self):
        jid = self.submit(task('a'), task('b', 'a'))
        self.wait(jid, turns=1)
        self.service.set('turn_1', client='bob', text='private bob response')
        final = self.wait(jid, 'failed')
        self.assertEqual(final['tasks'][0]['code'], 'invalid_receipt')
        self.assertNotIn('private bob', json.dumps(final))
        self.assertEqual(len(self.service.calls), 1)

    def test_submit_rejection_is_a_safe_failure(self):
        jid = self.submit(task('a', model='unavailable'), task('b', 'a'))
        final = self.wait(jid, 'failed')
        self.assertEqual(final['tasks'][0]['code'], 'submit_rejected')
        self.assertNotIn('secret', json.dumps(final))
        self.assertEqual(len(self.service.calls), 1)

    def test_fixed_goal_rounds_and_single_owner(self):
        with self.assertRaises(OSError):
            Jobs(self.root, self.service)
        jid = self.jobs.submit('alice', None, {'goal': '复核', 'max_rounds': 2})['job_id']
        self.wait(jid, turns=1)
        self.service.set('turn_1', text='go forever')
        self.wait(jid, turns=2)
        self.assertIn('go forever', self.service.calls[1][2]['parts'][-1]['text'])
        self.service.set('turn_2', text='continue')
        self.wait(jid, 'completed')
        self.assertEqual(len(self.service.calls), 2)


if __name__ == '__main__':
    unittest.main()
