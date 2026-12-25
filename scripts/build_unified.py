#!/usr/bin/env python3
"""Build a host-signed Gemini Bridge without installing or restarting any service."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import platform
import plistlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import package_runtime
import terminal_host

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
TERM = ROOT / 'services/terminal'
VERSION = '0.3.0-alpha.1'
BUILD = '30001'
TARGET = '13.0'
HOSTS = {'deemac':('arm64','26CBECF56A8BAB8F2BA25F35E22E9FBAA8CA8904'),
         'lamac':('arm64','6AF8064DEE162F8D917FE2DD0D0F1DC702BDA4EE'),
         'win-mac':('x86_64','9F5D879511021CA3A5EF37E26A06B395C7B2F3F6')}


def run(*args, **options):
    subprocess.run([str(a) for a in args],check=True,**options)


def sha(path):
    digest=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024), b''): digest.update(block)
    return digest.hexdigest()


def requirement(bundle):
    text=subprocess.check_output(['codesign','-d','-r-',str(bundle)],stderr=subprocess.STDOUT,text=True)
    return next(line for line in text.splitlines() if line.startswith('designated =>'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host',choices=HOSTS)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--console-only', action='store_true', help='Reuse the installed signed helper and Terminal package after checking sources')
    parser.add_argument('--runtime',type=Path,help='Standalone Node 24 and CPython 3.11 distribution root')
    args=parser.parse_args()
    if not args.console_only and not args.runtime:
        parser.error('A full build needs --runtime')
    host=args.host
    arch,identity=HOSTS[host]
    if platform.machine()!=arch: raise SystemExit('Wrong host architecture')
    out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
    previous=HOME/'Applications/Gemini Desktop Bridge.app'
    nested=Path('Contents/Helpers/Gemini Desktop Bridge.app')
    if not previous.exists(): previous=HOME/'Applications/Gemini Bridge.app'/nested
    dr=requirement(previous)
    original=HOME/'Applications/Gemini Bridge.app'
    installed=original/'Contents/Resources'
    if args.console_only:
        run('codesign','--verify','--deep','--strict',original)
        prior=json.loads((installed/'manifest.json').read_text())
        if prior['host']!=host or previous!=original/nested: raise RuntimeError('Incompatible installation')
    if identity.lower() not in dr.lower(): raise SystemExit('Unexpected Desktop signing identity')
    signer=['codesign','--force','--sign',identity]
    if host=='win-mac': signer+=['--keychain','/Library/Keychains/System.keychain']
    flags=['/usr/bin/swiftc','-target',arch+'-apple-macosx'+TARGET,'-O']
    if not args.console_only and not (TERM/'node_modules/@wonderwhy-er/desktop-commander/dist/index.js').is_file():
        raise SystemExit('Install locked dependencies first: npm ci --prefix services/terminal --omit=dev --ignore-scripts')
    with tempfile.TemporaryDirectory(dir=out) as stage:
        work=Path(stage); app=work/'Gemini Bridge.app'; resources=app/'Contents/Resources'
        bin_dir=app/'Contents/MacOS'; helper=app/nested
        for directory in [resources/'bridge',bin_dir,helper.parent]: directory.mkdir(parents=True)
        if args.console_only:
            shutil.copytree(previous, helper,symlinks=True)
        else:
            (helper/'Contents/MacOS').mkdir(parents=True)
            (helper/'Contents/Resources').mkdir()
            shutil.copy2(ROOT/'bridge/Info.plist',helper/'Contents/Info.plist')
            shutil.copy2(ROOT/'console/Brand/Resources/GeminiBridge.icns',helper/'Contents/Resources/GeminiDesktopBridge.icns')
        source=ROOT/'bridge'; main_file=work/'main.swift'
        shutil.copy2(source/'GeminiDesktopBridge.swift',main_file)
        libs=[ROOT/name for name in (ROOT/'scripts/swift_sources.txt').read_text().splitlines() if name and not name.startswith('#')]
        if not args.console_only:
            run(*flags,main_file,*libs,'-lsqlite3','-o',helper/'Contents/MacOS/GeminiDesktopBridge',timeout=240)
            run(*signer,helper,timeout=40)
        if requirement(helper)!=dr: raise SystemExit('Desktop designated requirement changed')
        run(*flags,*sorted((ROOT/'console').glob('*.swift')),'-o',bin_dir/'GeminiBridge',timeout=180)
        for binary in (bin_dir/'GeminiBridge',helper/'Contents/MacOS/GeminiDesktopBridge'):
            build=subprocess.check_output(['xcrun','vtool','-show-build',str(binary)],text=True)
            if not re.search(r'\bminos 13\.0\b',build): raise RuntimeError(build)
        brand=ROOT/'console/Brand/Resources'
        brand_files=sorted(brand.glob('*.png'))+[brand/'GeminiBridge.icns']
        for file in brand_files: shutil.copy2(file,resources/file.name)
        info={'CFBundleIdentifier':'io.desktopacp.bridge-console','CFBundleName':'Gemini Bridge',
              'CFBundleExecutable':'GeminiBridge','CFBundlePackageType':'APPL','CFBundleVersion':BUILD,
              'CFBundleShortVersionString':VERSION.split('-')[0],'CFBundleIconFile':'GeminiBridge','LSUIElement':True,
              'NSHighResolutionCapable':True,'LSMinimumSystemVersion':TARGET}
        (app/'Contents/Info.plist').write_bytes(plistlib.dumps(info))
        # Keep Python entry points at their T3 paths. The signed app carries the canonical copies.
        # UI Loop policy is deployed by its own project and must remain host-local.
        modules=[p for p in sorted(source.glob('*.py')) if p.name not in ('local_tools.py','tools_server.py','superagent_slash.py')]
        for file in modules: shutil.copy2(file,resources/'bridge'/file.name)
        shutil.copy2(source/'tasks.json',resources/'bridge/tasks.json')
        shutil.copy2(ROOT/'scripts/install_unified.py',resources/'install_unified.py')
        shutil.copytree(ROOT/'profiles',resources/'profiles')
        terminal_files=['src/'+f+'.mjs' for f in ['bridge','host','peer_net','ego_mcp_bridge','t3_mcp_bridge','task_guard']]
        terminal_files+=['package.json','package-lock.json','LICENSE','proxy/proxy.mjs']
        # Archive dependencies so Apple never interprets npm resources as nested applications.
        archive=resources/'terminal.tgz'
        if args.console_only:
            shutil.copy2(installed/'terminal.tgz',archive)
        else:
            run('/usr/bin/tar','-czf',archive,'--exclude=.DS_Store','--exclude=node_modules/.cache',*terminal_files,'node_modules',cwd=TERM,
                env={**os.environ,'COPYFILE_DISABLE':'1'},timeout=150)
        runtime = (package_runtime.reuse(app, original, prior) if args.console_only else
                   package_runtime.package(app, args.runtime.resolve(), arch, signer, identity,
                                           VERSION.split('-')[0], BUILD, TERM))
        files={f.name:sha(f) for f in modules}
        files['tasks.json']=sha(source/'tasks.json')
        sources={str(p.relative_to(ROOT)):sha(p) for p in [source/'GeminiDesktopBridge.swift',*libs,*sorted((ROOT/'console').glob('*.swift')),ROOT/'scripts/install_unified.py']}
        sources.update({'services/terminal/'+p:sha(TERM/p) for p in terminal_files})
        sources['bridge/Info.plist']=sha(source/'Info.plist')
        sources.update(terminal_host.source_hashes(ROOT))
        sources['scripts/package_runtime.py']=sha(ROOT/'scripts/package_runtime.py')
        sources['scripts/build_unified.py']=sha(Path(__file__))
        sources.update({str(p.relative_to(ROOT)):sha(p) for p in brand_files})
        # Record private machine policies separately from the common release ID.
        # Rebuilds must preserve win-mac's watchdog policy.
        overlays=sorted((ROOT/'profiles/overlays').glob('*.patch'))
        sources.update({str(p.relative_to(ROOT)):sha(p) for p in overlays})
        release=hashlib.sha256(json.dumps([files,sources],sort_keys=True).encode()).hexdigest()[:12]
        for patch in overlays:
            if not patch.name.startswith(host+'-'): continue
            name=patch.name[len(host)+1:-len('.patch')]
            target=resources/'bridge'/name
            run('/usr/bin/patch','--batch','-F0',target,patch)
            compile(target.read_text(),name,'exec')
            files[name]=sha(target)
        manifest=dict(host=host,arch=arch,version=VERSION,build=BUILD,release=release,python=files,source=sources,minimum=TARGET,
                      daemon='local.gemini-desktop-bridge.'+('native' if host=='win-mac' else 'allow'),
                      runtime=runtime,signing=identity,terminalArchive=sha(archive))
        if args.console_only:
            def service_sources(items):
                return {k:v for k,v in items.items() if k.startswith(('bridge/','src/','services/terminal/','profiles/','terminal-host/','scripts/terminal_host.py','scripts/package_runtime.py'))}
            if (service_sources(sources)!=service_sources(prior['source']) or files!=prior['python']
                    or manifest['terminalArchive']!=prior['terminalArchive']):
                raise RuntimeError('Service changes require a full build')
        (resources/'manifest.json').write_text(json.dumps(manifest,indent=2,sort_keys=True))
        run(*signer,app,timeout=70)
        run('codesign','--verify','--strict','--deep',app)
        dest=out/app.name
        if dest.exists(): raise SystemExit('Use a fresh --output directory')
        app.rename(dest)
        package=out/f'GeminiBridge-{VERSION}-{host}-{arch}.zip'
        run('/usr/bin/ditto','-c','-k','--keepParent',dest,package)
        (out/'SHA256SUMS.txt').write_text(sha(package)+'  '+package.name+'\n')
        print('VERIFIED',host,release,package,flush=True)


if __name__=='__main__': main()
