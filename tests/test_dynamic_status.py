"""Status probes use synthetic profiles and a mocked SSH process only."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import bridge_status as status
import console_data


class DynamicStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = self.root / 'api-v3/config.json'
        self.api.parent.mkdir()
        self.pool = self.root / 'pool.json'
        self.manifest = {'host': 'deemac', 'version': 'test', 'release': 'sample', 'daemon': 'test'}
        (self.root / 'bridge-release.json').write_text(json.dumps(self.manifest))
        for field in ('HOME', 'SUPPORT'):
            mock = patch.object(status, field, self.root)
            mock.start()
            self.addCleanup(mock.stop)
        processes = patch.object(status.subprocess, 'run', side_effect=AssertionError('Unexpected process'))
        self.run_process = processes.start()
        self.addCleanup(processes.stop)

    def test_real_closed_journal_keeps_recent_events(self):
        import sqlite3
        from contextlib import closing
        db = sqlite3.connect(':memory:')
        db.executescript('''CREATE TABLE task(id TEXT,item TEXT,active INT);
            CREATE TABLE task_events(task_id TEXT,to_status TEXT,ts REAL,phase TEXT);
            INSERT INTO task_events VALUES ('a','running',1,NULL), ('a','running',2,NULL), ('a','completed',3,NULL);''')
        with patch.object(status.server, 'read_journal', return_value=closing(db)):
            tasks, events = status.task_summary()
        self.assertEqual(tasks, [])
        self.assertEqual([e['state'] for e in events], ['completed','running'])

    def test_existing_loopback_bootstrap_preserves_the_acp_pool(self):
        self.pool.write_text(json.dumps(dict(self_node='deemac', nodes=[{'id': 'deemac'}, {'id': 'second'}])))
        self.api.write_text(json.dumps(dict(name='deemac', expected_count=1, nodes={'deemac':{'address':'127.0.0.1'}})))
        self.assertEqual(status.topology(self.manifest)[2], {'second': 'second'})
        self.assertEqual(console_data.collect_scheduling_and_accounts(self.root)[0]['source'], 'pool.json')

    def test_api_nodes_override_pool_without_granting_ssh(self):
        self.pool.write_text(json.dumps({'self_node': 'deemac', 'nodes': [{'id': 'legacy-only'}]}))
        names = ['alpha', 'b-1', 'c.d', '4_x', 'z' * 48]
        members = {name: dict(role='standby' if i else 'primary', capacity=i+1, max_capacity=i+4,
                              weight=6-i, account_group=str(i % 2), address='unrelated.example')
                   for i, name in enumerate(names)}
        self.api.write_text(json.dumps(dict(name='alpha', nodes=members, expected_count=40)))
        local, routes, allowed = status.topology(self.manifest)
        self.assertEqual(local, 'alpha')
        self.assertEqual(allowed, {})
        self.assertEqual([r['host'] for r in routes], names)
        self.assertTrue(routes[-1]['standby'])
        self.assertEqual(routes[-1]['capacity'], 5)
        self.assertEqual(routes[-1]['max_capacity'], 8)
        self.assertNotIn('unrelated.example', json.dumps(routes))
        scheduling, accounts = console_data.collect_scheduling_and_accounts(self.root)
        self.assertEqual(scheduling['source'], 'api-v3/config.json')
        self.assertEqual([r['id'] for r in scheduling['nodes']], names)
        self.assertEqual([r['target_slots'] for r in scheduling['nodes']], [1, 2, 3, 4, 5])
        self.assertEqual(scheduling['nodes'][-1]['max_capacity'], 8)
        self.assertEqual(scheduling['nodes'][-1]['weight'], 2)
        self.assertEqual(accounts['groups'][1]['nodes'], ['4_x', 'b-1'])
        self.assertEqual(console_data.collect_releases(self.root)['local_host'], local)
        for name in names + ['legacy-only', 'unrelated.example']:
            with self.assertRaises(ValueError):
                status.remote_snapshot(name)
        self.run_process.assert_not_called()

    def test_pool_aliases_only_and_failed_remote_retained(self):
        rows = [{'id': 'self'}, {'id': 'a', 'hosts': ['ssh-a']}, {'id': 'b'},
                {'id': 'c', 'hosts': '-Fbad'}, {'id': 'obsolete'}]
        self.pool.write_text(json.dumps(dict(self_node='self', nodes=rows)))
        self.api.write_text(json.dumps(dict(name='self', nodes={n: {} for n in ('self', 'a', 'b', 'c')})))
        local, routing, allowed = status.topology(self.manifest)
        self.assertEqual(allowed, {'a': 'ssh-a', 'b': 'b'})

        def fake_ssh(args, **kwargs):
            self.assertEqual(args[-3], '--')
            self.assertIn('-oStrictHostKeyChecking=yes', args)
            self.assertIn(args[-2], allowed.values())
            if args[-2] == 'b':
                raise subprocess.TimeoutExpired('mock', 1)
            return subprocess.CompletedProcess(args, 0, stdout=b'{"host":"a"}')

        self.run_process.side_effect = fake_ssh
        out = io.StringIO()
        with patch.object(status, 'snapshot', return_value=dict(host=local, routing=routing)), \
                patch.object(sys, 'argv', ['bridge_status.py', 'mesh']), redirect_stdout(out):
            status.main()
        result = json.loads(out.getvalue())
        self.assertEqual([n['host'] for n in result['nodes']], ['self', 'a'])
        self.assertEqual(set(result['errors']), {'b'})
        self.assertEqual(self.run_process.call_count, 2)
        self.run_process.side_effect = None
        self.run_process.return_value.stdout = b'{"host":"impostor"}'
        with self.assertRaises(ValueError):
            status.remote_snapshot('a')

    def test_unsafe_names_and_aliases_never_become_targets(self):
        invalid = ['', 'auto', 'AUTO', '-oBad', '.bad', '_bad', 'a..b', 'x' * 49,
                   'x@y', 'foo/bar', 'a\n', 'a b', 'a;true', '中文']
        rows = [{'id': name} for name in invalid] + [{'id': 'self'}]
        rows.extend(dict(id=f'alias{i}', hosts=[alias]) for i, alias in enumerate(invalid))
        self.pool.write_text(json.dumps(dict(self_node='self', nodes=rows)))
        _, routing, allowed = status.topology(self.manifest)
        self.assertFalse(allowed)
        self.assertFalse(set(invalid).intersection(r['host'] for r in routing))
        scheduling, _ = console_data.collect_scheduling_and_accounts(self.root)
        self.assertEqual([r['id'] for r in scheduling['nodes']], [r['host'] for r in routing])
        for name in invalid + ['unknown', 'self', 'alias0']:
            with self.assertRaises(ValueError):
                status.remote_snapshot(name)
        self.run_process.assert_not_called()

    def test_explicit_pool_local_is_never_a_remote_and_empty_config_does_not_expand_ssh(self):
        self.pool.write_text(json.dumps({'nodes': []}))
        self.assertFalse(status.topology(self.manifest)[2])
        self.pool.write_text(json.dumps({'nodes': [dict(id='mine', hosts=['local']), dict(id='sibling')]}))
        local, _, allowed = status.topology(self.manifest)
        self.assertEqual(local, 'mine')
        self.assertEqual(console_data.collect_releases(self.root)['local_host'], local)
        self.assertEqual(allowed, {'sibling': 'sibling'})
        with self.assertRaises(ValueError):
            status.remote_snapshot('mine')
        self.run_process.assert_not_called()

    def test_legacy_then_single_pool_and_single_api(self):
        _, routes, allowed = status.topology(self.manifest)
        self.assertEqual([r['host'] for r in routes], ['deemac', 'lamac', 'win-mac'])
        self.assertEqual(set(allowed), {'lamac', 'win-mac'})
        self.pool.write_text(json.dumps(dict(self_node='one', nodes=[dict(id='one', capacity=7)])))
        self.assertEqual(status.topology(self.manifest)[2], {})
        scheduling, _ = console_data.collect_scheduling_and_accounts(self.root)
        self.assertEqual(scheduling['nodes'][0]['target_slots'], 7)
        self.api.write_text(json.dumps(dict(name='solo', nodes={'solo': dict(capacity=1)})))
        local, routes, allowed = status.topology(self.manifest)
        self.assertEqual((local, [r['host'] for r in routes], allowed), ('solo', ['solo'], {}))
        self.run_process.assert_not_called()

    def test_local_only_api_keeps_custom_acp_pool(self):
        custom = [{'id': 'desk-east', 'is_local': True, 'account_group': 'primary'},
                  {'id': 'desk-west', 'hosts': ['desk-west']}]
        self.pool.write_text(json.dumps({'self_node': 'desk-east', 'nodes': custom}))
        self.api.write_text(json.dumps({
            'name': 'desk-east', 'local_only': True,
            'nodes': {'desk-east': {'role': 'primary', 'address': '127.0.0.1'}},
        }))
        local, routes, allowed = status.topology(self.manifest)
        self.assertEqual(local, 'desk-east')
        self.assertEqual([r['host'] for r in routes], ['desk-east', 'desk-west'])
        self.assertEqual(allowed, {'desk-west': 'desk-west'})
        host, _, cfg = console_data._load_pool_account_map(self.root)
        self.assertEqual(host, 'desk-east')
        self.assertEqual(cfg['source'], 'pool.json')
        self.assertEqual([row['id'] for row in cfg['nodes']], ['desk-east', 'desk-west'])

    def test_unmarked_single_api_on_legacy_host_keeps_three_host_view(self):
        self.api.write_text(json.dumps({'name': 'deemac', 'nodes': {'deemac': {'role': 'primary'}}}))
        local, routes, allowed = status.topology(self.manifest)
        self.assertEqual(local, 'deemac')
        self.assertEqual([r['host'] for r in routes], list(status.LEGACY_HOSTS))
        self.assertEqual(set(allowed), {'lamac', 'win-mac'})
        host, _, cfg = console_data._load_pool_account_map(self.root)
        self.assertEqual(host, 'deemac')
        self.assertEqual(cfg['source'], 'legacy')
        self.assertEqual([row['id'] for row in cfg['nodes']], list(console_data.LEGACY_HOSTS))

    def test_api_task_id_is_not_misclassified_as_acp(self):
        self.assertEqual(console_data._infer_client('acp-api-123', {}), 'HTTP API')
        self.assertEqual(console_data._infer_client('acp-task-123', {}), 'ACP / T3')
        self.assertFalse(console_data._is_acp_task('acp-api-123', {}))
        self.assertTrue(console_data._is_acp_task('acp-task-123', {}))



if __name__ == '__main__':
    unittest.main()
