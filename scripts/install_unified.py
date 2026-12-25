#!/usr/bin/env python3
"""Transactional upgrade of an existing private Bridge installation on its signing host."""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HOME=Path.home()
APPS=HOME/'Applications'
APP=APPS/'Gemini Bridge.app'
SUPPORT=HOME/'Library/Application Support/Gemini Desktop Bridge'
AGENTS=HOME/'Library/LaunchAgents'
BACKUPS=SUPPORT/'unified-backups'
OLD=['Gemini Desktop Bridge.app','Gemini Terminal Bridge.app','Gemini Bridge Console.app']
TERM='local.gemini-terminal-bridge.host'
GUI=f'gui/{os.getuid()}'
HOST_APP=Path('Contents/Helpers/Gemini Terminal Host.app')
HOST_EXE=HOST_APP/'Contents/MacOS/GeminiTerminalHost'
NODE=HOST_APP/'Contents/Helpers/node'
PYTHON=Path('Contents/Resources/python/bin/python3')
HELPER=Path('Contents/Helpers/Gemini Desktop Bridge.app')
BINARY=HELPER/'Contents/MacOS/GeminiDesktopBridge'


def run(*cmd,timeout=20,check=True,**kwargs):
    return subprocess.run([str(x) for x in cmd],stdin=subprocess.DEVNULL,capture_output=True,text=True,
                          check=check,timeout=timeout,**kwargs)


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def atomic(src,dst):
    dst=dst.resolve()
    dst.parent.mkdir(exist_ok=True,parents=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent,delete=False) as f: tmp=Path(f.name)
    try:
        shutil.copy2(src,tmp)
        tmp.replace(dst)
    finally: tmp.unlink(missing_ok=True)


def ctl(*args,check=True):
    return run('/bin/launchctl',*args,check=check)


def unload(label):
    if ctl('print',GUI+'/'+label,check=False).returncode==0:
        ctl('bootout',GUI+'/'+label)
        for _ in range(40):
            if ctl('print',GUI+'/'+label,check=False).returncode: return
            time.sleep(.15)
        raise RuntimeError('launchd did not unload '+label)


def load(label):
    for _ in range(12):
        if ctl('bootstrap',GUI,AGENTS/(label+'.plist'),check=False).returncode==0: return
        time.sleep(.4)
    raise RuntimeError('launchd did not load '+label)


def stop_ui():
    paths=[APPS/OLD[2]/'Contents/MacOS/GeminiBridgeConsole',APP/'Contents/MacOS/GeminiBridge',
           APPS/OLD[1]/'Contents/MacOS/GeminiTerminalBridge']
    for line in run('ps','-axo','pid=,comm=').stdout.splitlines():
        parts=line.strip().split(None,1)
        if len(parts)==2 and Path(parts[1]) in paths:
            try: os.kill(int(parts[0]),signal.SIGTERM)
            except ProcessLookupError: pass


def inspect_live(code,manifest):
    # Use a separate interpreter to avoid retaining old imports across a deployment.
    program='''import sys,json
from pathlib import Path
sys.path.append(str(Path.home()/'Library/Application Support/Gemini Desktop Bridge'))
sys.path.insert(0,sys.argv[1]);import bridge_status
s=bridge_status.snapshot(json.loads(Path(sys.argv[2]).read_text()))
print(json.dumps({k:s[k] for k in ('host','desktop','pid','terminal','worker','busy','calls','tasks','port','issues')}))'''
    return json.loads(run(sys.executable,'-I','-B','-c',program,code,manifest,timeout=16).stdout)


def idle(state):
    running=any(t['state'] in ('running','submission_unknown') for t in state['tasks'])
    if state['calls'] or state['busy'] or running:
        raise RuntimeError('Active work on '+state['host']+'; retry at idle')


def check_source(app):
    run('/usr/bin/codesign','--verify','--strict','--deep',app,timeout=60)
    resources=app/'Contents/Resources'
    meta=json.loads((resources/'manifest.json').read_text())
    old=APP/HELPER if (APP/HELPER).exists() else APPS/OLD[0]
    def dr(path):
        result=run('codesign','-d','-r-',path)
        return next(s for s in (result.stdout+result.stderr).splitlines() if 'designated =>' in s)
    if dr(old)!=dr(app/HELPER) or meta['signing'].lower() not in dr(old).lower():
        raise RuntimeError('Desktop code signature does not match this host')
    for name,expected in meta['python'].items():
        if sha(resources/'bridge'/name)!=expected: raise RuntimeError('Damaged module '+name)
    runtime = meta['runtime']
    receipt = runtime['terminalHost']
    if (receipt['bundleId'] != 'io.desktopacp.terminal-host' or
            dr(app/HOST_APP) != receipt['designatedRequirement'] or
            meta['signing'].lower() not in dr(app/HOST_APP).lower() or
            ((APP/HOST_APP).exists() and dr(app/HOST_APP) != dr(APP/HOST_APP))):
        raise RuntimeError('Terminal Host identity mismatch')
    for file, expected in ((app/NODE, receipt['bundledNodeSha256']),
                           (app/HOST_EXE, receipt['executableSha256']),
                           (app/PYTHON, runtime['pythonExecutable']),
                           (resources/'terminal.tgz', meta['terminalArchive'])):
        if file.is_symlink() or sha(file) != expected:
            raise RuntimeError('Damaged runtime component: '+file.name)
    return meta


def recover(backup):
    plan=json.loads((backup/'plan.json').read_text())
    for label in plan['labels']: unload(label)
    stop_ui()
    if (backup/APP.name).exists():
        if APP.exists(): APP.rename(backup/'replaced.app')
        (backup/APP.name).rename(APP)
    elif not plan['had_app'] and APP.exists(): APP.rename(backup/'replaced.app')
    for name in OLD:
        if (backup/name).exists(): (backup/name).rename(APPS/name)
    for key,target in plan['files'].items():
        src=backup/'files'/key
        if src.exists(): atomic(src,Path(target))
        else: Path(target).unlink(missing_ok=True)
    for label in plan['labels']: load(label)
    if plan['had_app']: run('/usr/bin/open','-g',APP)
    elif plan['console_running'] and (APPS/OLD[2]).exists(): run('/usr/bin/open','-g',APPS/OLD[2])
    print('Restored',backup)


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


def install(src,check_only):
    meta=check_source(src)
    res=src/'Contents/Resources'; py=res/'bridge'; manifest=res/'manifest.json'
    labels=[meta['daemon'],TERM]
    current=inspect_live(py,manifest)
    print('Preflight',meta['host'],meta['release'],'desktop',current['desktop'],'terminal',current['terminal'],flush=True)
    cfg={label:plistlib.loads((AGENTS/(label+'.plist')).read_bytes()) for label in labels}
    if any(c['Label']!=label for label,c in cfg.items()):raise RuntimeError('Unexpected service label')
    if not (SUPPORT/'superagent_slash.py').is_file(): raise RuntimeError('Existing host SuperAgent policy required')
    run(src/PYTHON,'-I','-B','-c','import sys;sys.path[:0]=sys.argv[1:];import acp_pool,acp,doctor,server,bridge_status;assert acp.task_models()',py,SUPPORT,cwd=py)
    if check_only:return
    if src==APP:raise RuntimeError('Run upgrade from staging, not the installed app')
    if (not current['desktop'] or not current['terminal']): raise RuntimeError('Existing services must be ready for migration')
    if (SUPPORT/'bridge-release.json').exists():
        prior=json.loads((SUPPORT/'bridge-release.json').read_text())
        if prior['host']!=meta['host'] or version_key(prior['version']) > version_key(meta['version']):
            raise RuntimeError('Wrong host or older release. Use the matching rollback backup.')
        if prior['release']==meta['release'] and all((SUPPORT/k).is_file() and sha(SUPPORT/k)==v for k,v in meta['python'].items()):
            run('/usr/bin/codesign','--verify','--strict','--deep',APP,timeout=60)
            print('Already installed',meta['host'],meta['release'])
            return
    idle(current)
    launcher=cfg[TERM]['ProgramArguments'][0]=='/usr/bin/open'
    pid=current['worker']
    if launcher:
        command=run('/bin/ps','-p',pid,'-o','command=').stdout.strip().split()
        if len(command)!=2 or Path(command[1])!=HOME/'src/gemini-terminal-bridge/src/host.mjs':
            raise RuntimeError('Unrecognized Terminal worker; refusing to replace it')
    BACKUPS.mkdir(exist_ok=True,mode=0o700)
    backup=Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'),dir=BACKUPS))
    print('Backup',backup,flush=True)
    installed=SUPPORT/'bridge-release.json'
    native=HOME/'src/gemini-desktop-bridge-native/bridge'
    runtime=native if (SUPPORT/'acp.py').is_symlink() and native.exists() else SUPPORT
    terminal=SUPPORT/'terminal'/meta['terminalArchive'][:16]
    if not terminal.exists():
        terminal.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=terminal.parent) as tmp:
            tree=Path(tmp)/'terminal';tree.mkdir()
            run('/usr/bin/tar','-xzf',res/'terminal.tgz','-C',tree,timeout=140)
            run(src/NODE,'--input-type=module','-e',"import './src/bridge.mjs';import './src/t3_mcp_bridge.mjs';import './src/ego_mcp_bridge.mjs'",cwd=tree,timeout=25)
            tree.rename(terminal)
    cfg[labels[0]]['ProgramArguments']=[str(APP/BINARY),'--daemon']
    term=cfg[TERM]
    run(src/HOST_EXE,'--verify-layout','--terminal-root',terminal)
    term.update(ProgramArguments=[str(APP/HOST_EXE),'--terminal-root',str(terminal)],
                AssociatedBundleIdentifiers=['io.desktopacp.terminal-host'],WorkingDirectory=str(terminal),KeepAlive=True,RunAtLoad=True,
                StandardOutPath=str(HOME/'Library/Logs/GeminiTerminalBridge.log'),StandardErrorPath=str(HOME/'Library/Logs/GeminiTerminalBridge.log'))
    paths={name:(SUPPORT/name).resolve() if (SUPPORT/name).is_symlink() else SUPPORT/name for name in meta['python']}
    paths['bridge-release.json']=installed
    for label in labels: paths[label+'.plist']=AGENTS/(label+'.plist')
    if runtime!=SUPPORT:
        for name in meta['python']:
            if paths[name].parent!=runtime: paths['native-'+name]=runtime/name
    (backup/'files').mkdir()
    for key,target in paths.items():
        if target.exists():shutil.copy2(target,backup/'files'/key)
    # Preserve the current production API and policy if the bundled copies diverge.
    for name in ('api_server.py','policy_shim.py'):
        if not paths[name].exists() or sha(paths[name])!=meta['python'][name]:
            raise RuntimeError('Unexpected host-specific difference in '+name)
    plan=dict(labels=labels,had_app=APP.exists(),installed_release=meta['release'],console_running=run('pgrep','-x','GeminiBridgeConsole',check=False).returncode==0,
              files={k:str(p) for k,p in paths.items()})
    (backup/'plan.json').write_text(json.dumps(plan,indent=2))
    with tempfile.TemporaryDirectory(dir=APPS) as staging:
        staged=Path(staging)/APP.name
        shutil.copytree(src,staged,symlinks=True)
        check_source(staged)
        latest=inspect_live(py,manifest);idle(latest)
        if (current['pid'],pid)!=(latest['pid'],latest['worker']):raise RuntimeError('Worker changed during staging')
        try:
            for label in labels: unload(label)
            if launcher:
                if run('/bin/ps','-p',pid,'-o','command=',check=False).stdout.strip().split()==command:
                    os.kill(pid,signal.SIGTERM)
            stop_ui()
            if APP.exists(): APP.rename(backup/APP.name)
            staged.rename(APP)
            for key,target in paths.items():
                if key in ('api_server.py','policy_shim.py'):continue
                if key.endswith('.plist'):
                    replacement=Path(staging)/key
                    replacement.write_bytes(plistlib.dumps(cfg[key[:-6]]))
                    atomic(replacement,target)
                elif key=='bridge-release.json': atomic(manifest,target)
                else:
                    name=key.removeprefix('native-')
                    if target.exists() and sha(target)==meta['python'][name]: continue
                    atomic(py/name,target)
                    target.chmod(0o700 if name in ('acp.py','acp_pool.py','remote_acp.py','doctor.py','api_server.py','gemini_watchdog.py','bridge_status.py') else 0o600)
            for label in labels: load(label)
            deadline=time.monotonic()+35
            while time.monotonic()<deadline:
                time.sleep(.7)
                after=inspect_live(SUPPORT,installed)
                if (after['desktop'] and after['terminal'] and after['worker']!=pid and after['pid']!=current['pid']):break
            else:raise RuntimeError('New workers did not become ready')
            for name,expected in meta['python'].items():
                if sha(SUPPORT/name)!=expected:raise RuntimeError('Mismatch: '+name)
            for name in OLD:
                if (APPS/name).exists(): (APPS/name).rename(backup/name)
            run('/usr/bin/open','-g',APP)
            time.sleep(2)
            run('pgrep','-x','GeminiBridge')
            print('Installed',meta['host'],meta['release'],'daemon',after['pid'],'MCP',after['worker'])
        except BaseException:
            recover(backup)
            raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('app',type=Path,nargs='?')
    parser.add_argument('--check',action='store_true')
    parser.add_argument('--rollback',type=Path)
    args=parser.parse_args()
    if not SUPPORT.is_dir(): raise SystemExit('Existing Bridge configuration required')
    with (SUPPORT/'unified-install.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.rollback:
            if args.rollback.resolve().parent!=BACKUPS.resolve():raise SystemExit('Use a Bridge backup directory')
            plan=json.loads((args.rollback/'plan.json').read_text())
            release=json.loads((SUPPORT/'bridge-release.json').read_text())
            if (plan.get('installed_release')!=release['release'] or (args.rollback/'replaced.app').exists()
                    or (plan['had_app'] and not (args.rollback/APP.name).is_dir())):
                raise SystemExit('Backup does not describe the active installation')
            idle(inspect_live(SUPPORT,SUPPORT/'bridge-release.json'))
            recover(args.rollback.resolve())
        elif args.app: install(args.app.resolve(),args.check)
        else: parser.error('Provide a staged application path or --rollback')


if __name__=='__main__': main()
