"""Regression checks for production status, safe migration and service handoff."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'bridge'), str(ROOT / 'scripts')]
import bridge_status as status
import install_unified as installer

META = dict(daemon='test', host='deemac', version='0.2.0', release='sample')


class ReleaseTests(unittest.TestCase):
    def test_prerelease_order_and_stable_downgrade_guard(self):
        versions = ['0.2.2', '0.3.0-alpha.2', '0.3.0-alpha.11', '0.3.0-beta.1', '0.3.0-rc.1', '0.3.0']
        self.assertEqual(sorted(reversed(versions), key=installer.version_key), versions)
        for bad in ('', '0.3', '0.x.0', '0.3.0-', '0.3.0-nightly', '0.3.0-beta.a'):
            with self.assertRaises(ValueError):
                installer.version_key(bad)

    def test_busy_work_blocks_migration(self):
        for field in ('busy', 'calls', 'running', 'submission_unknown'):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                installer.idle(dict(host='test', busy=field == 'busy', calls=int(field == 'calls'), tasks=[dict(state=field)]))

    def test_no_unverified_restart(self):
        before=dict(busy=False, calls=0, tasks=[], worker=42, terminal=True)
        with patch.object(status, 'snapshot', return_value=before), patch.object(status, 'agent', return_value={'ProgramArguments':['/usr/bin/open']}), patch.object(status.subprocess, 'run') as run:
            with self.assertRaises(RuntimeError):
                status.restart(META, 'terminal')
            run.assert_not_called()

    def test_restart_requires_worker_change_and_health(self):
        before=dict(busy=False, calls=0, tasks=[], worker=42, terminal=True)
        after=dict(before, worker=43)
        config={'ProgramArguments':['node', '/test/Gemini Desktop Bridge/terminal/dist/src/host.mjs']}
        with patch.object(status, 'snapshot', side_effect=[before, before, dict(after, terminal=False), after]) as probe, patch.object(status, 'agent', return_value=config), patch.object(status.subprocess, 'run'), patch.object(status.time, 'sleep'):
            self.assertEqual(status.restart(META, 'terminal'), after)
            self.assertEqual(probe.call_count, 4)

    def test_expired_history_does_not_block_active_work(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE task(id TEXT, item TEXT, active INT)')
        db.execute('CREATE TABLE task_events(id INT,task_id TEXT,to_status TEXT,ts INT,phase TEXT)')
        old=dict(status='running', expires_at=1)
        for key, record, active in [('expired',old,0),('active',old,1),('bound',dict(old,binding_id='a'),0),('pending',dict(old,status='completed',acp_delivered=False),0)]:
            db.execute('INSERT INTO task VALUES (?,?,?)',(key,json.dumps(record),active))
        with patch.object(status.server,'read_journal',return_value=db):
            tasks, _=status.task_summary()
        self.assertEqual({t['id']:t['state'] for t in tasks}, {'active':'running','bound':'running','pending':'pending_sync'})

    def test_doctor_reports_window_even_with_ready_ping(self):
        def daemon(action, budget):
            return dict(status='ready',allow='running',pid=1) if action=='ping' else dict(status='window_not_ready')
        with patch.object(status.server,'invoke_daemon',side_effect=daemon), patch.object(status.server,'read_model_catalog',return_value=[]), patch.object(status.server,'submission_pending',return_value=False), patch.object(status.doctor,'check_gemini_process',return_value={'running':True}), patch.object(status.doctor,'collect_report',return_value={'health_reasons':[]}), patch.object(status,'task_summary',return_value=([],[])), patch.object(status,'terminal_health',return_value={'terminal':True}), patch.object(status,'loaded',return_value=True), patch.object(status,'config',return_value={}):
            snap=status.snapshot(META,full=True)
        self.assertTrue(snap['desktop'])
        self.assertEqual(snap['window'],'window_not_ready')
        self.assertTrue(any('window_not_ready' in issue for issue in snap['issues']))

    def test_rollback_restores_runtime_and_preexisting_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); apps=root/'Applications';apps.mkdir()
            app=apps/'Gemini Bridge.app';app.mkdir()
            backup=root/'backup';files=backup/'files';files.mkdir(parents=True)
            original=backup/installer.OLD[0];original.mkdir()
            (original/'marker').write_text('old')
            src=root/'mod.py';src.write_text('new')
            link=root/'acp.py';link.symlink_to(src)
            (files/'acp.py').write_text('old')
            new=root/'new.py';new.write_text('installed')
            plan=dict(labels=['a','b'],had_app=False,console_running=False,files={'acp.py':str(src),'new.py':str(new)})
            (backup/'plan.json').write_text(json.dumps(plan))
            with patch.multiple(installer,APP=app,APPS=apps), patch.object(installer,'load') as load, patch.object(installer,'unload'), patch.object(installer,'stop_ui'):
                installer.recover(backup)
            self.assertEqual(load.call_count,2)
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.read_text(),'old')
            self.assertFalse(new.exists())
            self.assertEqual((apps/installer.OLD[0]/'marker').read_text(),'old')
            self.assertFalse(app.exists())
