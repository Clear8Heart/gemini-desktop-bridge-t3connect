"""Regression checks for production status, safe migration and service handoff."""
import contextlib
import io
import json
import os
import plistlib
import types
from pathlib import Path
import sqlite3
import subprocess
import zipfile
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'bridge'), str(ROOT / 'scripts')]
import bridge_status as status
import install_unified as installer
import build_unified as builder
import release_backup as backups
import release_manifest as release

META = dict(daemon='test', host='deemac', version='0.2.0', release='sample')


CUSTOM_HOST = '4-Lab.Node_5'
CUSTOM_SHA1 = 'a1' * 20


class ReleaseTests(unittest.TestCase):
    def test_custom_host_build_inputs(self):
        original = release.HOSTS.copy()
        for name in ('7', CUSTOM_HOST, 'A' * 48):
            for arch in ('arm64', 'x86_64'):
                self.assertEqual(release.build_hosts(name, arch, CUSTOM_SHA1),
                                 {name: (arch, CUSTOM_SHA1.upper())})
        for bad in ('', '.bad', '_bad', '-bad', 'a..b', 'a/b', 'a b', '节点', 'foo\n',
                    'A' * 49, 'auto', 'AUTO', 'DeeMac', 'WIN-MAC', 'LaMac'):
            with self.subTest(host=bad), self.assertRaises(ValueError):
                release.build_hosts(bad, 'arm64', CUSTOM_SHA1)
        for arch, identity in ((None, None), ('arm64', None), (None, CUSTOM_SHA1), ('amd64', CUSTOM_SHA1),
                               ('arm64', 'F' * 39), ('arm64', 'G' * 40), ('arm64', 'F' * 41)):
            with self.subTest(arch=arch, identity=identity), self.assertRaises(ValueError):
                release.build_hosts(CUSTOM_HOST, arch, identity)
        for name, (arch, identity) in original.items():
            self.assertEqual(release.build_hosts(name), original)
            with self.assertRaises(ValueError):
                release.build_hosts(name, arch, CUSTOM_SHA1)
            with self.assertRaises(ValueError):
                release.build_hosts(CUSTOM_HOST, arch, identity.lower())
        self.assertEqual(release.HOSTS, original)

    def test_custom_build_fixture_and_isolated_offline_verifier(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            home = Path(tmp)
            out = home/'output'
            term = home/'terminal'
            dep = term/'node_modules/@wonderwhy-er/desktop-commander/dist/index.js'
            dep.parent.mkdir(parents=True)
            dep.touch()
            for name in ('src/bridge.mjs', 'src/host.mjs', 'src/peer_net.mjs', 'src/ego_mcp_bridge.mjs',
                         'src/t3_mcp_bridge.mjs', 'src/task_guard.mjs', 'package.json', 'package-lock.json',
                         'LICENSE', 'proxy/proxy.mjs'):
                (term/name).parent.mkdir(parents=True, exist_ok=True)
                (term/name).touch()
            previous = home/'Applications'/installer.OLD[0]
            previous.mkdir(parents=True)
            args = ['builder', CUSTOM_HOST, '--arch', 'arm64', '--signing-sha1', CUSTOM_SHA1,
                    '--runtime', str(home/'runtime'), '--output', str(out)]
            stack.enter_context(patch.object(sys, 'argv', args))
            stack.enter_context(patch.multiple(builder, HOME=home, TERM=term))
            stack.enter_context(patch.object(builder.platform, 'machine', return_value='arm64'))
            stack.enter_context(patch.object(builder, 'requirement', return_value='designated => '+CUSTOM_SHA1))
            stack.enter_context(patch.object(builder.package_runtime, 'package', return_value={}))
            def fake_run(*cmd, **kwargs):
                if cmd[0] == '/usr/bin/tar':
                    cmd[2].touch()
                elif cmd[0] not in ('codesign', '/usr/bin/codesign', '/usr/bin/swiftc'):
                    self.fail('Unexpected command: '+cmd[0])
            run = stack.enter_context(patch.object(builder, 'run', side_effect=fake_run))
            with patch.object(builder.subprocess, 'check_output', return_value='minos 13.0'), \
                    contextlib.redirect_stdout(io.StringIO()) as printed:
                builder.main()
            self.assertEqual(run.call_args_list[0].args[-1], previous)
            self.assertIn(CUSTOM_SHA1.upper(), run.call_args_list[0].args[-2])
            self.assertIn(CUSTOM_SHA1.upper(), (out/release.COMMAND).read_text())
            trusted = out/'trusted-installer'
            bundled = out/'Gemini Bridge.app'/installer.RES
            for name in release.INSTALLERS:
                self.assertEqual((trusted/name).read_bytes(), (bundled/name).read_bytes())
            index = out/'release.json'
            pin = printed.getvalue().split()[-1]
            self.assertEqual(pin, release.sha(index))
            with self.assertRaisesRegex(RuntimeError, 'not trusted'):
                release.verify_release(index, pin, CUSTOM_HOST)
            def offline(host, digest):
                return subprocess.run([sys.executable, '-I', '-B', '-S', trusted/'install_unified.py',
                                       '--host', host, '--verify-release', index, '--trusted-sha256', digest],
                                      text=True, capture_output=True, env={'HOME': str(home)})
            result = offline(CUSTOM_HOST, pin)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotEqual(offline('deemac', pin).returncode, 0)
            self.assertNotEqual(offline(CUSTOM_HOST, '0'*64).returncode, 0)
            receipt = json.loads(index.read_text())
            for change in (dict(signing='B'*40), dict(arch='x86_64'), dict(daemon='other')):
                index.write_text(json.dumps(dict(receipt, **change)))
                result = offline(CUSTOM_HOST, release.sha(index))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Wrong host, architecture, signer or daemon', result.stderr)

    def test_prerelease_order_and_stable_downgrade_guard(self):
        versions = ['0.2.2', '0.3.0-alpha.2', '0.3.0-alpha.11', '0.3.0-beta.1', '0.3.0-rc.1', '0.3.0']
        self.assertEqual(sorted(reversed(versions), key=installer.version_key), versions)
        for bad in ('', '0.3', '0.x.0', '0.3.0-', '0.3.0-nightly', '0.3.0-beta.a'):
            with self.assertRaises(ValueError):
                installer.version_key(bad)

    def test_busy_work_blocks_migration(self):
        for field in ('busy', 'calls', 'running', 'submission_unknown', 'waiting', 'detached',
                      'user_input_required', 'attention_required', 'pending_sync', 'queued', 'future_state'):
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

    def test_phase_overrides_terminal_status(self):
        with self.assertRaises(RuntimeError):
            installer.idle(dict(host='test', busy=False, calls=0,
                                tasks=[dict(state='completed', phase='user_input_required')]))

    def test_launcher_checks_host_then_executes_private_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            for host, (_, identity) in release.HOSTS.items():
                command = Path(tmp)/builder.COMMAND
                builder.write_launcher(command, host)
                text = command.read_text()
                self.assertNotIn('/usr/bin/python', text)
                self.assertLess(text.index(identity), text.index('exec "$app/'))
                self.assertIn(str(release.PYTHON)+'" -I -B -S', text)
                self.assertTrue(os.access(command, os.X_OK))

    def test_release_archive_preserves_utf8_command_and_executable_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'distribution'
            root.mkdir()
            launcher = root/release.COMMAND
            builder.write_launcher(launcher, 'deemac')
            package = Path(tmp)/'release.zip'
            builder.archive_distribution(root,package)
            with zipfile.ZipFile(package) as archive:
                info = archive.getinfo(release.COMMAND)
                self.assertTrue(info.flag_bits & 0x800)
                self.assertEqual((info.external_attr >> 16) & 0o777,0o755)
                self.assertEqual(archive.read(info),launcher.read_bytes())

    def test_live_probe_uses_only_packaged_modules_and_selected_policies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root/'staging'
            code = src/installer.RES/'bridge'
            support = root/'support'
            support.mkdir()
            code.mkdir(parents=True)
            (src/installer.RES/'manifest.json').write_text('{}')
            for name in ('policy_shim.py', 'superagent_slash.py'):
                (support/name).write_text('')
            (support/'acp_pool.py').write_text('raise RuntimeError("stale fallback")')
            for name in ('acp.py', 'acp_pool.py', 'server.py', 'doctor.py'):
                (code/name).write_text('')
            (code/'bridge_status.py').write_text('''
def snapshot(meta):
    return dict(host='deemac', desktop=True, pid=1, terminal=True, worker=2,
                busy=False, calls=0, tasks=[], port=0, issues=[])
def task_summary():
    return [{'state':'completed'}]*60+[{'state':'waiting'}], []
''')
            def run_fixture(exe, *args, **kwargs):
                self.assertEqual(exe, src/installer.PYTHON)
                self.assertEqual(args[:3], ('-I', '-B', '-S'))
                return subprocess.run([sys.executable, *args], capture_output=True, text=True, check=True,
                                      env={'HOME': str(root), 'PYTHONPATH': str(support)}, **kwargs)
            with patch.object(installer, 'SUPPORT', support), patch.object(installer, 'run', side_effect=run_fixture):
                with self.assertRaisesRegex(RuntimeError, 'unresolved'):
                    installer.idle(installer.inspect_live(src))
                (code/'acp_pool.py').unlink()
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    installer.inspect_live(src)
                self.assertIn('ModuleNotFoundError', caught.exception.stderr)

    def test_packaged_entrypoint_runs_with_spaces_in_application_and_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)/'Bridge User'
            python = home/'Applications/Gemini Bridge.app'/release.PYTHON
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            for name in release.EXECUTABLES:
                (home/name).write_text('#!/usr/bin/python3\nimport sys\nprint(sys.flags.ignore_environment, sys.flags.no_user_site, sys.dont_write_bytecode, sys.argv[1])\n')
            builder.stage_entrypoints(home)
            result = subprocess.run([home/'acp.py', 'two words'], env={'HOME': str(home), 'PATH': '/usr/bin:/bin'},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), '1 1 True two words')

    def test_inventory_current_sources_are_classified_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (ROOT/'bridge').iterdir():
                if path.suffix == '.py' and path.name not in release.EXCLUDED:
                    (root/path.name).write_bytes(path.read_bytes())
            (root/'tasks.json').write_text('{}')
            builder.stage_entrypoints(root)
            for name in release.EXECUTABLES:
                staged = (root/name).read_text()
                self.assertIn(str(release.PYTHON), staged.splitlines()[0])
                compile(staged, name, 'exec')
            managed, optional = release.inventories(root)
            self.assertTrue({'console_data.py', 'chatstore.py', 'tasks.json'} <= managed.keys())
            self.assertTrue('api_service.py' in optional)
            self.assertFalse(set(release.LOCAL) & (managed.keys() | optional.keys()))
            self.assertEqual(set(p.name for p in root.iterdir()), managed.keys() | optional.keys())
            (root/'api_server.py').touch()
            with self.assertRaises(RuntimeError):
                release.inventories(root)


class MigrationFixture(unittest.TestCase):
    """Real filesystem transactions. No subprocess, launchd, signer or account access."""

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.apps = self.home/'Applications'
        self.app = self.apps/'Gemini Bridge.app'
        self.support = self.home/'Library/Application Support/Gemini Desktop Bridge'
        self.agents = self.home/'Library/LaunchAgents'
        self.backups = self.support/'unified-backups'
        self.native = self.home/'src/gemini-desktop-bridge-native/bridge'
        self.src = self.home/'USB mount/Gemini Bridge.app'
        for directory in (self.apps, self.agents, self.support):
            directory.mkdir(parents=True)
        self.stack.enter_context(patch.multiple(installer, HOME=self.home, APPS=self.apps, APP=self.app,
                                                SUPPORT=self.support, AGENTS=self.agents, BACKUPS=self.backups))
        self.run = self.stack.enter_context(patch.object(installer, 'run', side_effect=self.fake_run))
        self.stack.enter_context(patch.object(installer, 'stop_ui'))
        self.stack.enter_context(patch.object(installer, 'loaded', return_value=True))
        self.unload = self.stack.enter_context(patch.object(installer, 'unload'))
        self.load = self.stack.enter_context(patch.object(installer, 'load', side_effect=self.started))
        self.inspect = self.stack.enter_context(patch.object(installer, 'inspect_live', side_effect=self.snapshot))
        self.stack.enter_context(patch.object(installer.time, 'sleep'))
        self.generation = 0
        self.busy_at = None
        self.fail_start = False

    def fake_run(self, *cmd, **kwargs):
        if cmd[0] == '/usr/bin/tar':
            (cmd[-1]/'entry').write_text('packaged terminal')
        elif cmd[0] == '/usr/bin/codesign':
            return types.SimpleNamespace(stdout=self.dr, stderr='')
        elif cmd[0] not in ('/usr/bin/pgrep', '/usr/bin/open', self.src/installer.NODE,
                             self.src/installer.HOST_EXE):
            self.fail('Unexpected process: '+str(cmd[0]))
        return types.SimpleNamespace(returncode=0, stdout='')

    def snapshot(self, src):
        if src != self.src:
            self.assertIn(self.apps, src.parents)
            self.assertNotEqual(src, self.app)
            self.assertEqual(json.loads((src/installer.RES/'manifest.json').read_text()), self.meta)
        tasks = [dict(state='waiting')] if self.inspect.call_count == self.busy_at else []
        return dict(host=self.host, busy=False, tasks=tasks, calls=0, desktop=True, terminal=True,
                    pid=100+self.generation, worker=200+self.generation)

    def started(self, label):
        if label == installer.TERM:
            self.generation += 1
            if self.fail_start:
                self.fail_start = False
                raise RuntimeError('Simulated bootstrap failure')

    def prepare(self, host='deemac', legacy=False):
        self.host = host
        arch, identity = release.HOSTS[host]
        self.stack.enter_context(patch.object(installer.platform, 'machine', return_value=arch))
        self.dr = 'designated => '+identity
        self.daemon = 'local.gemini-desktop-bridge.'+('native' if host == 'win-mac' else 'allow')
        res = self.src/installer.RES
        bridge = res/'bridge'
        bridge.mkdir(parents=True)
        for name in ('acp.py', 'acp_pool.py', 'remote_acp.py', 'server.py', 'doctor.py', 'bridge_status.py',
                     'gemini_watchdog.py', 'tasks.json', 'api_runtime.py', 'new_module.py'):
            (bridge/name).write_text('package-'+name)
        for path in (installer.BINARY, installer.NODE, installer.HOST_EXE, installer.PYTHON, installer.RES/'terminal.tgz'):
            (self.src/path).parent.mkdir(parents=True, exist_ok=True)
            (self.src/path).write_text('fake '+str(path))
        for name in release.INSTALLERS:
            (res/name).write_text('installer')
        receipt = dict(bundleId='io.desktopacp.terminal-host', arch=arch, designatedRequirement=self.dr,
                       bundledNodeSha256=release.sha(self.src/installer.NODE),
                       executableSha256=release.sha(self.src/installer.HOST_EXE))
        runtime = dict(terminalHost=receipt, pythonTree=release.tree_hash(res/'python'),
                       pythonExecutable=release.sha(self.src/installer.PYTHON))
        python, optional = release.inventories(bridge)
        self.meta = dict(host=host, arch=arch, version='0.3.0-alpha.1', build='30001', release='new',
                         daemon=self.daemon, signing=identity, runtime=runtime, python=python, bundledApi=optional,
                         source={'scripts/'+name:release.sha(res/name) for name in release.INSTALLERS},
                         terminalArchive=release.sha(res/'terminal.tgz'))
        (res/'manifest.json').write_text(json.dumps(self.meta))
        if legacy:
            old = self.apps/installer.OLD[0]
            old.mkdir()
        else:
            old = self.app
            (old/installer.HELPER).mkdir(parents=True)
            (old/installer.RES).mkdir()
            previous = json.dumps(dict(host=host, version='0.2.2', release='old'))
            (old/installer.RES/'manifest.json').write_text(previous)
            (self.support/'bridge-release.json').write_text(previous)
        (old/'marker').write_text('old app')
        for name in (*release.LOCAL, 'acp.py', 'server.py'):
            path = self.support/name
            if host == 'win-mac' and name != 'server.py':
                self.native.mkdir(exist_ok=True, parents=True)
                path.symlink_to(self.native/name)
            path.write_text('original-'+name)
        if host == 'win-mac':
            (self.native/'server.py').write_text('native-copy')
        for label, args in ((self.daemon, ['old-daemon']), (installer.TERM, ['old-node']),
                            (installer.WATCHDOG, ['old-python', 'gemini_watchdog.py']),
                            (installer.WATCH, ['old-python', 'acp.py', '--watch-daemon'])):
            config = dict(Label=label, ProgramArguments=args, Program=args[0],
                          EnvironmentVariables={'LOCAL_POLICY':'preserve', 'GTB_COMMANDER_PATH':'old-src'})
            (self.agents/(label+'.plist')).write_bytes(plistlib.dumps(config))
        self.original = self.state()

    def state(self):
        return {str(p.relative_to(self.home)): (os.readlink(p) if p.is_symlink() else None,
                                               p.read_bytes(), p.stat().st_mode)
                for directory in (self.apps, self.native, self.support, self.agents)
                for p in directory.rglob('*') if p.is_file() and self.backups not in p.parents
                and self.support/'terminal' not in p.parents}

    def backup(self):
        return next(p for p in self.backups.iterdir() if not p.name.startswith('.'))

    def round_trip(self, host, legacy=False):
        self.prepare(host, legacy)
        installer.install(self.src, False)
        backup = self.backup()
        digest = release.tree_hash(backup)
        for name in release.LOCAL:
            self.assertEqual((self.support/name).read_text(), 'original-'+name)
        self.assertFalse((self.support/'api_runtime.py').exists())
        self.assertEqual((self.support/'new_module.py').read_text(), 'package-new_module.py')
        if host == 'win-mac':
            self.assertTrue((self.support/'acp.py').is_symlink())
            self.assertEqual((self.native/'server.py').read_text(), 'package-server.py')
        for label in (installer.WATCHDOG, installer.WATCH):
            config = plistlib.loads((self.agents/(label+'.plist')).read_bytes())
            self.assertEqual(config['ProgramArguments'][0], str(self.app/installer.PYTHON))
            self.assertNotIn('Program', config)
            self.assertEqual(config['EnvironmentVariables']['LOCAL_POLICY'], 'preserve')
        installer.install(self.src, False)
        watchdog = plistlib.loads((self.agents/(installer.WATCHDOG+'.plist')).read_bytes())
        watch = plistlib.loads((self.agents/(installer.WATCH+'.plist')).read_bytes())
        self.assertEqual(Path(watchdog['ProgramArguments'][4]), self.app/installer.RES/'bridge/gemini_watchdog.py')
        self.assertEqual(watchdog['EnvironmentVariables']['HOME'], str(self.home))
        self.assertEqual(watchdog['EnvironmentVariables']['PYTHONPATH'], str(self.support))
        self.assertEqual(Path(watch['ProgramArguments'][4]), self.support/'acp.py')
        (self.support/'live.sqlite').write_bytes(b'new user data')
        installer.recover(backup, self.src, self.meta)
        self.assertEqual(self.generation, 2)
        restored = self.state()
        self.assertEqual(restored.pop(str((self.support/'live.sqlite').relative_to(self.home)))[1], b'new user data')
        self.assertEqual(restored, self.original)
        self.assertEqual(release.tree_hash(backup), digest)
        with self.assertRaises(RuntimeError):
            installer.recover(backup, self.src, self.meta)
        self.assertEqual(self.generation, 2)

    def test_check_then_original_rollback_cli_uses_independent_probe(self):
        self.prepare()
        with patch.object(sys, 'argv', ['installer', str(self.src), '--check']):
            installer.main()
        self.assertFalse(self.backups.exists())
        self.assertFalse((self.support/'terminal').exists())
        self.unload.assert_not_called()
        before = self.state()
        installer.install(self.src, False)
        with patch.object(sys, 'argv', ['installer', '--rollback', str(self.backup())]):
            installer.main()
        self.assertEqual(self.state(), before)

    def custom_host(self):
        hosts = release.build_hosts(CUSTOM_HOST, 'arm64', CUSTOM_SHA1)
        self.stack.enter_context(patch.object(release, 'HOSTS', hosts))
        self.stack.enter_context(patch.object(installer, 'HOSTS', hosts))

    def test_custom_legacy_upgrade_and_rollback(self):
        self.custom_host()
        self.round_trip(CUSTOM_HOST, legacy=True)

    def test_custom_archive_cannot_supply_its_own_signer(self):
        self.custom_host()
        self.prepare(CUSTOM_HOST, legacy=True)
        archive = self.home/'custom.zip'
        manifest = self.src/installer.RES/'manifest.json'
        manifest.write_text(json.dumps(dict(self.meta, signing='B'*40)))
        with zipfile.ZipFile(archive, 'w') as package:
            package.writestr(release.COMMAND, 'fixture')
            package.write(manifest, release.ARCHIVE_MANIFEST)
        receipt = dict(self.meta, schema=1, archive=archive.name, sha256=release.sha(archive),
                       manifestSha256=release.sha(manifest))
        index = self.home/'release.json'
        index.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(RuntimeError, 'signer'):
            installer.verify_offline(index, release.sha(index), CUSTOM_HOST)
        self.run.assert_not_called()

    def test_custom_prior_unified_identity_must_match(self):
        self.custom_host()
        self.prepare(CUSTOM_HOST)
        (self.app/installer.HOST_APP).mkdir(parents=True)
        installed = self.app/installer.RES/'manifest.json'
        for change in (dict(host='other'), dict(signing='B'*40), dict(arch='x86_64')):
            installed.write_text(json.dumps(dict(self.meta, **change)))
            with self.assertRaisesRegex(RuntimeError, 'signer'):
                installer.check_source(self.src)
        installed.write_text(json.dumps(self.meta))
        self.assertEqual(installer.check_source(self.src), self.meta)
        for path, bundle in ((self.app, 'io.desktopacp.bridge-console'), (self.app/installer.HELPER, release.DESKTOP_ID),
                             (self.app/installer.HOST_APP, release.TERMINAL_ID)):
            expected = '-R='+release.signature_requirement(CUSTOM_HOST, bundle_id=bundle)
            self.assertTrue(any(expected in call.args and call.args[-1] == path for call in self.run.call_args_list))
        self.inspect.assert_not_called()
        self.unload.assert_not_called()

    def test_custom_trust_and_local_identity_checked_before_probe(self):
        self.custom_host()
        self.prepare(CUSTOM_HOST, legacy=True)
        old = self.apps/installer.OLD[0]
        def reject_leaf(*cmd, **kwargs):
            if cmd[-1] == old and '--verify' in cmd:
                self.assertIn(CUSTOM_SHA1.upper(), cmd[-2])
                self.assertIn(release.DESKTOP_ID, cmd[-2])
                raise subprocess.CalledProcessError(1, cmd)
            return self.fake_run(*cmd, **kwargs)
        self.run.side_effect = reject_leaf
        with self.assertRaises(subprocess.CalledProcessError):
            installer.install(self.src, True)
        self.run.side_effect = self.fake_run
        with patch.object(installer, 'dr', side_effect=lambda p: self.dr+' changed' if p == old else self.dr), \
                self.assertRaisesRegex(RuntimeError, 'does not match'):
            installer.install(self.src, True)
        with patch.object(installer.platform, 'machine', return_value='x86_64'), \
                self.assertRaisesRegex(RuntimeError, 'architecture'):
            installer.install(self.src, True)
        for change in (dict(host='deemac'), dict(host='unregistered'), dict(signing='B'*40)):
            (self.src/installer.RES/'manifest.json').write_text(json.dumps(dict(self.meta, **change)))
            with self.assertRaises(RuntimeError):
                installer.install(self.src, True)
        self.inspect.assert_not_called()
        self.unload.assert_not_called()

    def test_api_restart_preserves_pause_and_rechecks_after_drain(self):
        self.prepare()
        root = self.support/'api-v3'
        root.mkdir()
        (root/'config.json').write_text('{}')
        for paused in (False, True):
            ops = []
            def action(src, op):
                ops.append(op)
                return paused
            with patch.object(installer, 'loaded', return_value=True), patch.object(installer, 'unload') as unload, \
                 patch.object(installer, 'api_transition', side_effect=action):
                previous = installer.pause_api(self.src)
                unload.assert_called_once_with(installer.API_LABEL)
                installer.restore_api(self.src, previous)
            self.assertEqual(ops, ['check','check','start'] if paused else ['check','pause','check','start','resume'])

    def test_busy_api_cannot_be_interrupted_by_an_upgrade(self):
        self.prepare()
        root = self.support/'api-v3'
        root.mkdir()
        (root/'config.json').write_text('{}')
        with patch.object(installer, 'loaded', return_value=True), patch.object(installer, 'unload') as unload, \
             patch.object(installer, 'api_transition', side_effect=RuntimeError('open tasks')):
            with self.assertRaisesRegex(RuntimeError,'open tasks'):
                installer.pause_api(self.src)
            unload.assert_not_called()

    def test_deemac_upgrade_and_rollback(self):
        self.round_trip('deemac')

    def test_lamac_legacy_upgrade_and_rollback(self):
        self.round_trip('lamac', legacy=True)

    def test_win_mac_native_links_and_mirror(self):
        self.round_trip('win-mac')

    def test_failed_upgrade_auto_restores_and_checks_health(self):
        self.prepare('win-mac')
        self.fail_start = True
        with self.assertRaisesRegex(RuntimeError, 'Simulated bootstrap'):
            installer.install(self.src, False)
        self.assertEqual(self.original, self.state())
        self.assertEqual(self.generation, 2)
        self.assertGreaterEqual(self.inspect.call_count, 4)
        with self.assertRaises(RuntimeError):
            backups.verified(self.backups, self.backup(), self.host)

    def test_partial_switch_can_resume_only_after_pending_work_clears(self):
        self.prepare('win-mac')
        original = installer.atomic
        def interrupt(src, dst):
            if dst.name == 'server.py':
                raise OSError('interrupted write')
            original(src, dst)
        # A new pending task prevents the first automatic rollback. The verified
        # receipt must still support a manual retry without a running new daemon.
        self.busy_at = 3
        with patch.object(installer, 'atomic', side_effect=interrupt), self.assertRaisesRegex(RuntimeError, 'unresolved'):
            installer.install(self.src, False)
        self.assertNotEqual(self.state(), self.original)
        installer.recover(self.backup(), self.src, self.meta)
        self.assertEqual(self.state(), self.original)
        self.assertEqual(self.generation, 1)

    def test_rollback_health_failure_is_not_reported_as_restored(self):
        self.prepare()
        installer.install(self.src, False)
        backup = self.backup()
        with patch.object(installer, 'wait_ready', side_effect=RuntimeError('no healthy workers')):
            with self.assertRaisesRegex(RuntimeError, 'no healthy workers'):
                installer.recover(backup, self.src, self.meta)
        self.assertTrue(backups.verified(self.backups, backup, self.host)[1]['restoring'])
        installer.recover(backup, self.src, self.meta)
        self.assertEqual(self.state(), self.original)

    def test_immediate_restart_is_scoped_to_one_verified_release(self):
        self.prepare('win-mac')
        with self.assertRaisesRegex(RuntimeError, 'exact staged release ID'):
            installer.install(self.src, False, restart_release='other-release')
        self.unload.assert_not_called()
        self.assertEqual(self.original, self.state())
        self.busy_at = self.inspect.call_count + 2
        installer.install(self.src, False, restart_release=self.meta['release'])
        self.assertEqual(self.generation, 1)
        backups.verified(self.backups, self.backup(), self.host)

    def test_immediate_restart_preserves_rollback_on_failed_start(self):
        self.prepare('deemac')
        self.busy_at = 3
        self.fail_start = True
        with self.assertRaisesRegex(RuntimeError, 'Simulated bootstrap'):
            installer.install(self.src, False, restart_release=self.meta['release'])
        self.assertEqual(self.original, self.state())
        self.assertEqual(self.generation, 2)

    def test_busy_during_staging_refuses_stop(self):
        self.prepare()
        self.busy_at = 2
        with self.assertRaisesRegex(RuntimeError, 'unresolved'):
            installer.install(self.src, False)
        self.unload.assert_not_called()
        self.assertEqual(self.original, self.state())

    def test_tamper_and_post_upgrade_change_refuse_rollback(self):
        self.prepare()
        installer.install(self.src, False)
        self.unload.reset_mock()
        backup = self.backup()
        self.busy_at = self.inspect.call_count+1
        with self.assertRaisesRegex(RuntimeError, 'unresolved'):
            installer.recover(backup, self.src, self.meta)
        path = self.support/'acp.py'
        original = path.read_bytes()
        path.write_text('user change')
        with self.assertRaisesRegex(RuntimeError, 'active installation'):
            installer.recover(backup, self.src, self.meta)
        path.write_bytes(original)
        (backup/'files/acp.py').write_text('corrupt')
        with self.assertRaisesRegex(RuntimeError, 'Unverified'):
            installer.recover(backup, self.src, self.meta)
        self.unload.assert_not_called()

    def test_offline_verification_binds_host_zip_and_app(self):
        self.prepare()
        package = self.home/'archive.zip'
        with zipfile.ZipFile(package, 'w') as archive:
            archive.writestr(release.COMMAND, 'fixture')
            archive.write(self.src/installer.RES/'manifest.json', release.ARCHIVE_MANIFEST)
        pin = release.write_release(self.home, package, self.src, self.meta)
        index = self.home/'release.json'
        installer.verify_offline(index, pin, self.host, self.src)
        with self.assertRaises(RuntimeError):
            installer.verify_offline(index, pin, 'lamac')
        with self.assertRaises(RuntimeError):
            installer.verify_offline(index, '0'*64, self.host)
        (self.src/installer.RES/'bridge/extra.py').touch()
        with self.assertRaises(RuntimeError):
            installer.verify_offline(index, pin, self.host, self.src)
        package.write_text('substitution')
        with self.assertRaises(RuntimeError):
            installer.verify_offline(index, pin, self.host)
        index.write_text(index.read_text()+' ')
        with self.assertRaisesRegex(RuntimeError, 'Untrusted'):
            installer.verify_offline(index, pin, self.host)
        self.inspect.assert_not_called()
        self.unload.assert_not_called()

    def test_wrong_host_inside_archive_cannot_be_published(self):
        self.prepare()
        package = self.home/'wrong.zip'
        with zipfile.ZipFile(package, 'w') as archive:
            archive.writestr(release.COMMAND, 'fixture')
            archive.writestr(release.ARCHIVE_MANIFEST, json.dumps(dict(self.meta, host='lamac')))
        with self.assertRaisesRegex(RuntimeError, 'Archived manifest'):
            release.write_release(self.home, package, self.src, self.meta)
        self.assertFalse((self.home/'release.json').exists())

    def test_damaged_cache_or_runtime_refuses_switch(self):
        self.prepare()
        cache = self.support/'terminal'/self.meta['terminalArchive'][:16]
        cache.mkdir(parents=True)
        (cache/'entry').write_text('unexpected')
        with self.assertRaisesRegex(RuntimeError, 'Terminal runtime'):
            installer.install(self.src, False)
        (self.src/installer.RES/'python/library.py').touch()
        with self.assertRaisesRegex(RuntimeError, 'Python library'):
            installer.install(self.src, False)
        self.unload.assert_not_called()

    def test_retention_is_per_host_and_only_committed_intact_backups_count(self):
        self.prepare()
        def save(host, committed=True):
            path = backups.snapshot(self.backups, [], {}, dict(host=host, after={}), self.fail)
            if committed:
                backups.commit(path, host, {})
            return path
        valid = [save('deemac') for _ in range(5)]
        other = save('lamac')
        incomplete = save('deemac', False)
        damaged = save('deemac')
        (damaged/'unexpected').touch()
        unknown = self.backups/'unrelated'
        unknown.mkdir()
        backups.retain_three(self.backups, 'deemac')
        self.assertEqual([p for p in valid if p.exists()], valid[-3:])
        self.assertTrue(all(p.exists() for p in (other, incomplete, damaged, unknown)))
