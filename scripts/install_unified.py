#!/usr/bin/env python3
"""Upgrade an existing private Bridge from a staged app, or verify an offline release."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

# The launcher uses -I -S. Only import siblings of this signed installer.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_backup as backups
from release_manifest import (BUILTIN_HOSTS, DESKTOP_ID, EXECUTABLES, HOSTS, INSTALLERS, LOCAL, PYTHON,
                              TERMINAL_ID, check_host, host_identity, inventories, sha, signature_requirement,
                              tree_hash, verify_release)

HOME = Path.home()
APPS = HOME/'Applications'
APP = APPS/'Gemini Bridge.app'
SUPPORT = HOME/'Library/Application Support/Gemini Desktop Bridge'
AGENTS = HOME/'Library/LaunchAgents'
BACKUPS = SUPPORT/'unified-backups'
OLD = ['Gemini Desktop Bridge.app', 'Gemini Terminal Bridge.app', 'Gemini Bridge Console.app']
TERM = 'local.gemini-terminal-bridge.host'
WATCHDOG = 'local.gemini-desktop-bridge.watchdog'
WATCH = 'local.gemini-desktop-bridge.watch'
GUI = f'gui/{os.getuid()}'
HOST_APP = Path('Contents/Helpers/Gemini Terminal Host.app')
HOST_EXE = HOST_APP/'Contents/MacOS/GeminiTerminalHost'
NODE = HOST_APP/'Contents/Helpers/node'
HELPER = Path('Contents/Helpers/Gemini Desktop Bridge.app')
BINARY = HELPER/'Contents/MacOS/GeminiDesktopBridge'
RES = Path('Contents/Resources')


def run(*cmd, timeout=20, check=True, **kwargs):
    return subprocess.run([str(x) for x in cmd], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, check=check, timeout=timeout, **kwargs)


def atomic(src, dst):
    if dst.is_symlink():
        raise RuntimeError('Unexpected link: ' + dst.name)
    with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def ctl(*args, check=True):
    return run('/bin/launchctl', *args, check=check)


def loaded(label):
    return ctl('print', GUI+'/'+label, check=False).returncode == 0


def unload(label):
    if loaded(label):
        ctl('bootout', GUI+'/'+label)
        for _ in range(40):
            if not loaded(label):
                return
            time.sleep(.15)
        raise RuntimeError('launchd did not unload '+label)


def load(label):
    for _ in range(12):
        if ctl('bootstrap', GUI, AGENTS/(label+'.plist'), check=False).returncode == 0:
            return
        time.sleep(.4)
    raise RuntimeError('launchd did not load '+label)


def stop_ui():
    paths = [APPS/OLD[2]/'Contents/MacOS/GeminiBridgeConsole', APP/'Contents/MacOS/GeminiBridge',
             APPS/OLD[1]/'Contents/MacOS/GeminiTerminalBridge']
    for line in run('/bin/ps', '-axo', 'pid=,comm=').stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and Path(parts[1]) in paths:
            try:
                os.kill(int(parts[0]), signal.SIGTERM)
            except ProcessLookupError:
                pass


def inspect_live(src):
    # Do not let an incomplete package fall back to old modules in Support or ~/src.
    program = '''import sys,json
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
import acp_pool, acp, doctor, server, bridge_status, policy_shim, superagent_slash
s = bridge_status.snapshot(json.loads(Path(sys.argv[3]).read_text()))
# The console snapshot truncates to 60 tasks. Installation needs the entire journal.
s['tasks'] = bridge_status.task_summary()[0]
print(json.dumps({k:s[k] for k in ('host','desktop','pid','terminal','worker','busy','calls','tasks','port','issues')}))'''
    with tempfile.TemporaryDirectory() as tmp:
        for name in ('policy_shim.py', 'superagent_slash.py'):
            shutil.copyfile(SUPPORT/name, Path(tmp)/name)
        result = run(src/PYTHON, '-I', '-B', '-S', '-c', program, src/RES/'bridge', tmp,
                     src/RES/'manifest.json', timeout=20, cwd=tmp)
    return json.loads(result.stdout)


def idle(state):
    finished = {'completed', 'released', 'not_submitted', 'task_failed', 'timed_out', 'cancelled'}
    unresolved = any(t['state'] not in finished or t.get('phase') in
                     ('user_input_required', 'submission_unknown', 'waiting') for t in state['tasks'])
    if state['calls'] or state['busy'] or unresolved:
        raise RuntimeError('Active or unresolved work on '+state['host']+'; retry at idle')


def check_restart(state, meta, restart_release):
    if restart_release is None:
        idle(state)
        return
    if not restart_release or restart_release != meta['release']:
        raise RuntimeError('Immediate restart requires the exact staged release ID')
    print('Immediate restart authorized for', state['host'], restart_release,
          'busy', state['busy'], 'calls', state['calls'], 'task records', len(state['tasks']), flush=True)


def workers(state):
    return state['pid'], state['worker']


def ready(state):
    return state['desktop'] and state['terminal'] and all(pid > 0 for pid in workers(state))


def wait_ready(src, before):
    deadline = time.monotonic()+35
    while time.monotonic() < deadline:
        time.sleep(.7)
        state = inspect_live(src)
        if ready(state) and all(a != b for a, b in zip(workers(state), workers(before))):
            return state
    raise RuntimeError('Replacement workers did not become ready')


def verify_app(app):
    run('/usr/bin/codesign', '--verify', '--strict', '--deep', app, timeout=90)


def dr(path):
    result = run('/usr/bin/codesign', '-d', '-r-', path)
    return next(s for s in (result.stdout+result.stderr).splitlines() if s.startswith('designated =>'))


def verify_custom_helper(path, host, bundle_id):
    requirement = signature_requirement(host, bundle_id=bundle_id)
    run('/usr/bin/codesign', '--verify', '--strict', '-R='+requirement, path, timeout=60)


def verify_bundle(app, host):
    verify_app(app)
    run('/usr/bin/codesign', '--verify', '-R='+signature_requirement(host), app, timeout=60)
    if host not in BUILTIN_HOSTS:
        verify_custom_helper(app/HELPER, host, DESKTOP_ID)
        verify_custom_helper(app/HOST_APP, host, TERMINAL_ID)
    resources = app/RES
    meta = json.loads((resources/'manifest.json').read_text())
    check_host(meta, host)
    if inventories(resources/'bridge') != (meta['python'], meta['bundledApi']):
        raise RuntimeError('Damaged or incomplete Bridge module inventory')
    for name in INSTALLERS:
        if sha(resources/name) != meta['source']['scripts/'+name]:
            raise RuntimeError('Damaged installer: '+name)
    runtime = meta['runtime']
    receipt = runtime['terminalHost']
    if (receipt['bundleId'] != TERMINAL_ID or receipt['arch'] != meta['arch'] or
            dr(app/HOST_APP) != receipt['designatedRequirement'] or
            meta['signing'].lower() not in receipt['designatedRequirement'].lower() or
            meta['signing'].lower() not in dr(app/HELPER).lower()):
        raise RuntimeError('Nested helper identity mismatch')
    for file, expected in ((app/NODE, receipt['bundledNodeSha256']),
                           (app/HOST_EXE, receipt['executableSha256']),
                           (app/PYTHON, runtime['pythonExecutable']),
                           (resources/'terminal.tgz', meta['terminalArchive'])):
        if file.is_symlink() or sha(file) != expected:
            raise RuntimeError('Damaged runtime component: '+file.name)
    if tree_hash(resources/'python') != runtime['pythonTree']:
        raise RuntimeError('Damaged Python library')
    return meta


def check_source(app, backup=None):
    host = json.loads((app/RES/'manifest.json').read_text())['host']
    if platform.machine() != host_identity(host)[0]:
        raise RuntimeError('Wrong host architecture')
    meta = verify_bundle(app, host)
    previous = APP if (APP/HELPER).exists() else None
    old = previous/HELPER if previous else APPS/OLD[0]
    if not old.exists() and backup is not None:
        # The previous app may already have moved when an upgrade was interrupted.
        plan, _ = backups.verified(BACKUPS, backup, host, committed=False)
        previous = backup/APP.name if APP.name in plan['apps'] else None
        old = previous/HELPER if previous else backup/OLD[0]
    terminal = APP/HOST_APP
    if host not in BUILTIN_HOSTS:
        # A matching DR string alone does not prove the installed leaf certificate.
        if APP.exists() and previous != APP:
            raise RuntimeError('Incomplete local Bridge installation')
        verify_custom_helper(old, host, DESKTOP_ID)
        if previous is not None:
            verify_app(previous)
            run('/usr/bin/codesign', '--verify', '-R='+signature_requirement(host), previous, timeout=60)
            check_host(json.loads((previous/RES/'manifest.json').read_text()), host)
            terminal = previous/HOST_APP
            verify_custom_helper(terminal, host, TERMINAL_ID)
    if dr(old) != dr(app/HELPER) or (terminal.exists() and dr(app/HOST_APP) != dr(terminal)):
        raise RuntimeError('Code signature does not match this host')
    return meta


def verify_offline(path, pin, host, app=None):
    receipt = verify_release(path, pin, host)
    if app is not None:
        if sha(app/RES/'manifest.json') != receipt['manifestSha256']:
            raise RuntimeError('Staged application differs from pinned release')
        meta = verify_bundle(app, host)
        if any(meta[k] != receipt[k] for k in ('version', 'build', 'release')):
            raise RuntimeError('Inconsistent release metadata')
    print('Verified offline', host, receipt['release'], receipt['archive'])


def version_key(version):
    """Order supported release stages before the corresponding stable build."""
    main, _, stage = version.partition('-')
    parts = main.split('.')
    if len(parts) != 3 or not all(x.isdecimal() for x in parts):
        raise ValueError('Invalid release version')
    label, _, number = stage.partition('.')
    labels = ('alpha', 'beta', 'rc', '')
    if not label and '-' in version:
        raise ValueError('Invalid release stage')
    if label not in labels or (stage and not number.isdecimal()):
        raise ValueError('Invalid release stage')
    return (*map(int, parts), labels.index(label), int(number or 0))


def layout(meta, labels):
    native = HOME/'src/gemini-desktop-bridge-native/bridge'
    paths = {'bridge-release.json': SUPPORT/'bridge-release.json'}
    paths.update({label+'.plist': AGENTS/(label+'.plist') for label in labels})
    links = {}
    mirror = (SUPPORT/'acp.py').is_symlink()
    for name in meta['python']:
        target = SUPPORT/name
        if name in LOCAL or name.startswith('api_') or Path(name).name != name:
            raise RuntimeError('Unmanaged path: '+name)
        if target.is_symlink():
            if target.resolve() != native/name or native.resolve() != native or (native/name).is_symlink():
                raise RuntimeError('Unexpected native link: '+name)
            links[name] = os.readlink(target)
            target = native/name
        elif mirror:
            paths['native-'+name] = native/name
        paths[name] = target
    policies = {}
    for name in LOCAL:
        path = SUPPORT/name
        if not path.is_file():
            raise RuntimeError('Missing host policy: '+name)
        policies[name] = [str(path.resolve()), sha(path)]
        if mirror and (native/name).is_file():
            policies['native-'+name] = [str((native/name).resolve()), sha(native/name)]
    return paths, links, policies


def configurations(meta, terminal):
    labels = [meta['daemon'], TERM]
    labels += [label for label in (WATCHDOG, WATCH) if (AGENTS/(label+'.plist')).is_file()]
    cfg = {label: plistlib.loads((AGENTS/(label+'.plist')).read_bytes()) for label in labels}
    if any(c['Label'] != label for label, c in cfg.items()):
        raise RuntimeError('Unexpected service label')
    launcher = cfg[TERM]['ProgramArguments'][0] == '/usr/bin/open'
    for config in cfg.values():
        config.pop('Program', None)  # Program overrides ProgramArguments[0] in launchd.
    cfg[labels[0]].update(ProgramArguments=[str(APP/BINARY), '--daemon'], WorkingDirectory=str(SUPPORT))
    term = cfg[TERM]
    for key in ('GTB_COMMANDER_PATH', 'GTB_TERMINAL_ROOT', 'NODE_OPTIONS', 'NODE_PATH'):
        term.get('EnvironmentVariables', {}).pop(key, None)
    term.update(ProgramArguments=[str(APP/HOST_EXE), '--terminal-root', str(terminal)],
                AssociatedBundleIdentifiers=['io.desktopacp.terminal-host'], WorkingDirectory=str(terminal),
                KeepAlive=True, RunAtLoad=True, StandardOutPath=str(HOME/'Library/Logs/GeminiTerminalBridge.log'),
                StandardErrorPath=str(HOME/'Library/Logs/GeminiTerminalBridge.log'))
    for label, name in ((WATCHDOG, 'gemini_watchdog.py'), (WATCH, 'acp.py')):
        if label in cfg:
            args = cfg[label]['ProgramArguments']
            index = next((i for i, arg in enumerate(args) if Path(arg).name == name), None)
            if index is None or (label == WATCH and '--watch-daemon' not in args[index+1:]):
                raise RuntimeError('Unrecognized service: '+label)
            if label == WATCHDOG:
                environment = cfg[label].setdefault('EnvironmentVariables', {})
                environment['HOME'] = str(HOME)
                environment['PYTHONPATH'] = str(SUPPORT)
                environment['DESKTOP_ACP_WEB_MCP_ENABLED'] = 'true'
            script = APP/RES/'bridge'/name if label == WATCHDOG else SUPPORT/name
            cfg[label].update(ProgramArguments=[str(APP/PYTHON), '-E', '-s', '-B', str(script),
                                                 *args[index+1:]], WorkingDirectory=str(SUPPORT))
    return cfg, launcher


def stage_terminal(src, terminal, check_only):
    if terminal.parent.is_symlink():
        raise RuntimeError('Unexpected terminal root link')
    if not check_only:
        terminal.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=None if check_only else terminal.parent) as tmp:
        tree = Path(tmp)/'terminal'
        tree.mkdir()
        run('/usr/bin/tar', '-xzf', src/RES/'terminal.tgz', '-C', tree, timeout=140)
        if terminal.exists() or terminal.is_symlink():
            if tree_hash(terminal) != tree_hash(tree):
                raise RuntimeError('Existing Terminal runtime differs from signed archive')
        run(src/NODE, '--input-type=module', '-e', "import './src/bridge.mjs';import './src/t3_mcp_bridge.mjs';import './src/ego_mcp_bridge.mjs'",
            cwd=tree, timeout=25, env={'HOME': str(HOME), 'PATH': '/usr/bin:/bin'})
        run(src/HOST_EXE, '--verify-layout', '--terminal-root', tree)
        if not check_only and not terminal.exists():
            tree.rename(terminal)


def prepare_files(src, paths, cfg, stage):
    prepared = {key: stage/key for key in paths}
    for key, target in prepared.items():
        name = key.removeprefix('native-')
        if key.endswith('.plist'):
            target.write_bytes(plistlib.dumps(cfg[key[:-6]]))
        elif key == 'bridge-release.json':
            shutil.copyfile(src/RES/'manifest.json', target)
        else:
            shutil.copyfile(src/RES/'bridge'/name, target)
        target.chmod(0o700 if name in EXECUTABLES else 0o600)
    return prepared


def matches(meta, paths, cfg):
    if not APP.is_dir() or json.loads((APP/RES/'manifest.json').read_text()) != meta:
        return False
    for key, target in paths.items():
        if not target.is_file() or target.is_symlink():
            return False
        if key.endswith('.plist'):
            if plistlib.loads(target.read_bytes()) != cfg[key[:-6]]:
                return False
        elif key == 'bridge-release.json':
            if json.loads(target.read_text()) != meta:
                return False
        elif sha(target) != meta['python'][key.removeprefix('native-')]:
            return False
    return True


def app_paths():
    return [APP, *(APPS/name for name in OLD)]


def api_transition(src, operation):
    # Read the current runtime over its private socket. A running Python process
    # otherwise keeps the previous release's modules after the app is swapped.
    program = '''import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import api_setup as api
root=Path(sys.argv[2]); action=sys.argv[3]
if action == 'check':
    status=api._control_request(root,{'action':'status'})
    if status['turns'] or api._has_outstanding_work(root):
        raise RuntimeError('API has open tasks')
    print(json.dumps(status['draining']))
elif action == 'pause':
    api._control_request(root,{'action':'drain','enabled':True})
elif action == 'resume':
    api._control_request(root,{'action':'drain','enabled':False})
elif action == 'start':
    api.bootstrap_local(root)
'''
    result = run(src/PYTHON, '-I', '-B', '-S', '-c', program, src/RES/'bridge', SUPPORT/'api-v3', operation, timeout=35)
    if operation == 'check':
        return json.loads(result.stdout)


API_LABEL = 'local.gemini-bridge.api-v3'


def pause_api(src):
    if not (SUPPORT/'api-v3/config.json').is_file() or not loaded(API_LABEL):
        return None
    paused = api_transition(src, 'check')
    if not paused:
        api_transition(src, 'pause')
    try:
        api_transition(src, 'check')
        unload(API_LABEL)
    except BaseException:
        restore_api(src, paused)
        raise
    return paused


def restore_api(src, paused):
    if paused is None:
        return
    api_transition(src, 'start')
    if not paused:
        api_transition(src, 'resume')


def recover(backup, src, meta, *, restart_release=None, api_paused=None):
    plan, receipt = backups.verified(BACKUPS, backup, meta['host'], committed=False)
    if not receipt.get('started') or receipt.get('restored'):
        raise RuntimeError('This backup has no active transaction')
    interrupted = not receipt['committed'] or receipt.get('restoring', False)
    if plan['installed_release'] != meta['release'] or plan['manifest'] != sha(src/RES/'manifest.json'):
        raise RuntimeError('Use the matching staged release for rollback')
    paths, links, policies = layout(meta, plan['labels'])
    if links != plan['links'] or policies != plan['policies'] or paths.keys() != plan['before'].keys():
        raise RuntimeError('Host policy or link changed since upgrade')
    # An interrupted switch may contain a mix of the two known file sets. Never
    # overwrite a third version, even during automatic recovery.
    live = backups.file_state(paths)
    if (any(value != plan['after'][key] and (not interrupted or value != plan['before'][key])
            for key, value in live.items()) or (not interrupted and not APP.exists())):
        raise RuntimeError('Backup does not describe the active installation')
    for app in app_paths():
        allowed = [plan['apps'].get(app.name)] if interrupted else []
        if app == APP:
            allowed.append(plan['new_app'])
        if app.is_symlink() or (app.exists() and tree_hash(app) not in allowed):
            raise RuntimeError('Unexpected existing application: '+app.name)
    with tempfile.TemporaryDirectory(dir=APPS) as tmp:
        stage = Path(tmp)
        for name, digest in plan['apps'].items():
            shutil.copytree(backup/name, stage/name, symlinks=True)
            verify_app(stage/name)
            if tree_hash(stage/name) != digest:
                raise RuntimeError('Damaged rollback app')
        before = inspect_live(src)
        check_restart(before, meta, restart_release)
        if (not interrupted and not ready(before)) or backups.file_state(paths) != live:
            raise RuntimeError('Installation changed or workers not ready for rollback')
        if api_paused is None:
            api_paused = pause_api(src)
        elif loaded(API_LABEL):
            pause_api(src)
        backups.mark(backup, receipt, restoring=True)
        for label in reversed(plan['loaded']):
            unload(label)
        stop_ui()
        for app in app_paths():
            if app.exists():
                app.rename(stage/('replaced-'+app.name))
            if app.name in plan['apps']:
                (stage/app.name).rename(app)
        for key, target in paths.items():
            if plan['before'][key] is not None:
                atomic(backup/'files'/key, target)
            else:
                target.unlink(missing_ok=True)
        if backups.file_state(paths) != plan['before'] or layout(meta, plan['labels'])[1:] != (links, policies):
            raise RuntimeError('Rollback file verification failed')
        for name, digest in plan['apps'].items():
            verify_app(APPS/name)
            if tree_hash(APPS/name) != digest:
                raise RuntimeError('Restored app differs from backup')
        for label in plan['loaded']:
            load(label)
        wait_ready(src, before)
        restore_api(src, api_paused)
        if plan['console_running']:
            run('/usr/bin/open', '-g', APP if APP.exists() else APPS/OLD[2])
        backups.mark(backup, receipt, restored=True, restoring=False)
    print('Restored and verified', backup)


def install(src, check_only, *, restart_release=None):
    meta = check_source(src)
    terminal = SUPPORT/'terminal'/meta['terminalArchive'][:16]
    cfg, launcher = configurations(meta, terminal)
    paths, links, policies = layout(meta, cfg)
    current = inspect_live(src)
    print('Preflight', meta['host'], meta['release'], 'desktop', current['desktop'],
          'terminal', current['terminal'], flush=True)
    installed = SUPPORT/'bridge-release.json'
    if installed.exists():
        prior = json.loads(installed.read_text())
        if prior['host'] != meta['host'] or version_key(prior['version']) > version_key(meta['version']):
            raise RuntimeError('Wrong host or older release. Use the matching rollback backup.')
        if not APP.is_dir() or prior != json.loads((APP/RES/'manifest.json').read_text()):
            raise RuntimeError('Inconsistent installed release manifests')
    if check_only:
        stage_terminal(src, terminal, True)
        return
    if src == APP or APP in src.parents or BACKUPS in src.parents:
        raise RuntimeError('Run upgrade from independent staging')
    check_restart(current, meta, restart_release)
    if not ready(current):
        raise RuntimeError('Existing services must be ready for migration')
    stage_terminal(src, terminal, False)
    if matches(meta, paths, cfg):
        verify_bundle(APP, meta['host'])
        print('Already installed', meta['host'], meta['release'])
        return
    pid = current['worker']
    if launcher:
        command = run('/bin/ps', '-p', pid, '-o', 'command=').stdout.strip().split()
        if len(command) != 2 or Path(command[1]) != HOME/'src/gemini-terminal-bridge/src/host.mjs':
            raise RuntimeError('Unrecognized Terminal worker; refusing to replace it')
    active = [label for label in cfg if label in (meta['daemon'], TERM) or loaded(label)]
    plan = dict(host=meta['host'], installed_release=meta['release'], manifest=sha(src/RES/'manifest.json'),
                labels=list(cfg), loaded=active, links=links, policies=policies,
                console_running=any(run('/usr/bin/pgrep', '-x', name, check=False).returncode == 0
                                    for name in ('GeminiBridge', 'GeminiBridgeConsole')))
    with tempfile.TemporaryDirectory(dir=APPS) as tmp:
        stage = Path(tmp)
        staged = stage/APP.name
        shutil.copytree(src, staged, symlinks=True)
        if check_source(staged) != meta:
            raise RuntimeError('Staged release changed')
        prepared = prepare_files(staged, paths, cfg, stage)
        plan.update(after=backups.file_state(prepared), new_app=tree_hash(staged))
        backup = backups.snapshot(BACKUPS, app_paths(), paths, plan, verify_app)
        print('Backup', backup, flush=True)
        saved, receipt = backups.verified(BACKUPS, backup, meta['host'], committed=False)
        if backups.file_state(paths) != saved['before'] or layout(meta, cfg) != (paths, links, policies):
            raise RuntimeError('Installation changed during backup')
        latest = inspect_live(src)
        check_restart(latest, meta, restart_release)
        if not ready(latest) or workers(current) != workers(latest):
            raise RuntimeError('Worker changed during staging')
        api_paused = pause_api(src)
        try:
            backups.mark(backup, receipt, started=True)
        except BaseException:
            restore_api(src, api_paused)
            raise
        try:
            for label in reversed(active):
                unload(label)
            if launcher and run('/bin/ps', '-p', pid, '-o', 'command=', check=False).stdout.strip().split() == command:
                os.kill(pid, signal.SIGTERM)
            stop_ui()
            if APP.exists():
                APP.rename(stage/'previous.app')
            staged.rename(APP)
            for key, target in paths.items():
                atomic(prepared[key], target)
            if not matches(meta, paths, cfg) or layout(meta, cfg) != (paths, links, policies):
                raise RuntimeError('Installed files differ from release')
            for label in active:
                load(label)
            after = wait_ready(src, current)
            for name in OLD:
                if (APPS/name).exists():
                    (APPS/name).rename(stage/name)
            run('/usr/bin/open', '-g', APP)
            time.sleep(2)
            run('/usr/bin/pgrep', '-x', 'GeminiBridge')
            restore_api(src, api_paused)
            backups.commit(backup, meta['host'], paths)
        except BaseException:
            recover(backup, src, meta, restart_release=restart_release, api_paused=api_paused)
            raise
    print('Installed', meta['host'], meta['release'], 'daemon', after['pid'], 'MCP', after['worker'])
    try:
        backups.retain_three(BACKUPS, meta['host'])
    except (OSError, RuntimeError) as error:
        print('Backup retention deferred:', error, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('app', type=Path, nargs='?')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--restart-now', metavar='RELEASE_ID',
                        help='Install this exact release immediately. Active requests may be interrupted.')
    action.add_argument('--check', action='store_true')
    action.add_argument('--rollback', type=Path)
    action.add_argument('--verify-release', type=Path, metavar='RELEASE_JSON')
    parser.add_argument('--trusted-sha256', help='SHA256 of release.json obtained independently')
    parser.add_argument('--host', choices=HOSTS)
    args = parser.parse_args()
    if args.verify_release:
        if not args.trusted_sha256 or not args.host:
            parser.error('Offline verification requires --host and --trusted-sha256')
        verify_offline(args.verify_release, args.trusted_sha256, args.host, args.app)
        return
    if args.trusted_sha256 or args.host:
        parser.error('Use --verify-release to verify an offline archive')
    if not args.app and not args.rollback:
        parser.error('Provide the staged application path')
    src = (args.app or APP).resolve()
    if not SUPPORT.is_dir():
        raise SystemExit('Existing Bridge configuration required')
    with (SUPPORT/'unified-install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.rollback:
            backup = args.rollback.absolute()
            if src == APP and APP.is_dir():
                # Preserve the original --rollback PATH interface. Keep the bundled
                # health probe available even when restoring a pre-0.3 release.
                with tempfile.TemporaryDirectory(dir=APPS) as tmp:
                    staged = Path(tmp)/APP.name
                    shutil.copytree(APP, staged, symlinks=True)
                    recover(backup, staged, check_source(staged, backup))
            elif APP in src.parents or BACKUPS in src.parents:
                raise SystemExit('Use the matching staged installer for rollback')
            else:
                recover(backup, src, check_source(src, backup))
        else:
            install(src, args.check, restart_release=args.restart_now)


if __name__ == '__main__':
    main()
