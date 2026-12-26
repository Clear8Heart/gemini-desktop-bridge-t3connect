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
import zipfile
import package_runtime
import terminal_host
from release_manifest import (COMMAND, DESKTOP_ID, EXCLUDED, EXECUTABLES, HOSTS, INSTALLERS, PYTHON,
                              TERMINAL_ID, build_hosts, check_host, inventories, sha,
                              signature_requirement, write_release)

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
TERM = ROOT / 'services/terminal'
VERSION = '0.3.0-alpha.31'
BUILD = '30031'
TARGET = '13.0'


def stage_entrypoints(directory):
    # Darwin splits literal spaces before env sees the shebang. Inside double
    # quotes env -S decodes \_ as a literal space after the kernel has split it.
    line = f'#!/usr/bin/env -S "${{HOME}}/Applications/Gemini\\_Bridge.app/{PYTHON}" -E -s -B\n'
    for name in EXECUTABLES:
        path = directory/name
        text = path.read_text()
        if text.startswith('#!'):
            text = text.split('\n', 1)[1]
        path.write_text(line + text)
        path.chmod(0o755)


def stage_installers(directory, host, hosts):
    for name in INSTALLERS:
        shutil.copy2(ROOT/'scripts'/name, directory/name)
    if host not in HOSTS:
        arch, identity = hosts[host]
        with (directory/'release_manifest.py').open('a') as script:
            script.write(f'\nHOSTS = build_hosts({host!r}, {arch!r}, {identity!r})\n')


def write_launcher(path, host, hosts=None):
    path.write_text(f'''#!/bin/sh
set -eu
cd -P "$(dirname "$0")"
app="$PWD/Gemini Bridge.app"
/usr/bin/codesign --verify --deep --strict "$app"
/usr/bin/codesign --verify -R='{signature_requirement(host, hosts)}' "$app"
exec "$app/{PYTHON}" -I -B -S "$app/Contents/Resources/install_unified.py" "$app" "$@"
''')
    path.chmod(0o755)


def archive_distribution(directory, package):
    # ditto can emit UTF-8 filenames without setting ZIP's UTF-8 flag. Use the
    # portable writer so Finder and the bundled Python agree on the launcher.
    with zipfile.ZipFile(package, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for path in sorted(directory.rglob('*')):
            if path.is_symlink():
                raise RuntimeError('Unexpected symlink in the signed distribution')
            out.write(path, path.relative_to(directory).as_posix())


def run(*args, **options):
    subprocess.run([str(a) for a in args],check=True,**options)


def requirement(bundle):
    text=subprocess.check_output(['codesign','-d','-r-',str(bundle)],stderr=subprocess.STDOUT,text=True)
    return next(line for line in text.splitlines() if line.startswith('designated =>'))


def verify_custom_app(path, host, hosts, bundle_id):
    run('/usr/bin/codesign', '--verify', '--strict', '-R='+signature_requirement(host, hosts, bundle_id), path)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host')
    parser.add_argument('--arch', choices=('arm64', 'x86_64'), help='Required only for custom hosts')
    parser.add_argument('--signing-sha1', help='Independently trusted local code signing leaf SHA-1 for a custom host')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--console-only', action='store_true', help='Reuse the installed signed helper and Terminal package after checking sources')
    parser.add_argument('--runtime',type=Path,help='Standalone Node 24 and CPython 3.11 distribution root')
    args=parser.parse_args()
    if not args.console_only and not args.runtime:
        parser.error('A full build needs --runtime')
    host=args.host
    try:
        hosts = build_hosts(host, args.arch, args.signing_sha1)
    except ValueError as error:
        parser.error(str(error))
    custom = host not in HOSTS
    arch,identity=hosts[host]
    if platform.machine()!=arch: raise SystemExit('Wrong host architecture')
    out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
    previous=HOME/'Applications/Gemini Desktop Bridge.app'
    nested=Path('Contents/Helpers/Gemini Desktop Bridge.app')
    if not previous.exists(): previous=HOME/'Applications/Gemini Bridge.app'/nested
    original=HOME/'Applications/Gemini Bridge.app'
    installed=original/'Contents/Resources'
    if custom:
        verify_custom_app(previous, host, hosts, DESKTOP_ID)
        if original.exists():
            run('/usr/bin/codesign', '--verify', '--strict', '--deep', original)
            run('/usr/bin/codesign', '--verify', '-R='+signature_requirement(host, hosts), original)
            verify_custom_app(original/terminal_host.NESTED_APP_RELPATH, host, hosts, TERMINAL_ID)
            check_host(json.loads((installed/'manifest.json').read_text()), host, hosts)
            if previous != original/nested:
                raise RuntimeError('Ambiguous Desktop installation')
    dr=requirement(previous)
    if args.console_only:
        if not custom:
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
        modules=[p for p in sorted(source.glob('*.py')) if p.name not in EXCLUDED]
        for file in modules: shutil.copy2(file,resources/'bridge'/file.name)
        shutil.copy2(source/'tasks.json',resources/'bridge/tasks.json')
        installer_dir = work/'trusted-installer' if custom else resources
        if custom:
            installer_dir.mkdir(mode=0o700)
        stage_installers(installer_dir, host, hosts)
        if custom:
            for name in INSTALLERS:
                shutil.copy2(installer_dir/name, resources/name)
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
        files, optional = inventories(resources/'bridge')
        sources={str(p.relative_to(ROOT)):sha(p) for p in [source/'GeminiDesktopBridge.swift',*libs,*sorted((ROOT/'console').glob('*.swift'))]}
        # Compute the common release ID before including the host-specific binding.
        sources.update({'scripts/'+name:sha(ROOT/'scripts'/name) for name in INSTALLERS})
        sources.update({'profiles/'+p.name:sha(p) for p in sorted((resources/'profiles').glob('*.json'))})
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
        release=hashlib.sha256(json.dumps([VERSION,BUILD,files,optional,sources],sort_keys=True).encode()).hexdigest()[:12]
        sources.update({'scripts/'+name:sha(resources/name) for name in INSTALLERS})
        for patch in overlays:
            if custom or not patch.name.startswith(host+'-'): continue
            name=patch.name[len(host)+1:-len('.patch')]
            if name not in files: raise RuntimeError('Invalid overlay target')
            target=resources/'bridge'/name
            run('/usr/bin/patch','--batch','-F0',target,patch)
            for suffix in ('.orig', '.rej'):
                target.with_name(target.name + suffix).unlink(missing_ok=True)
            compile(target.read_text(),name,'exec')
        stage_entrypoints(resources/'bridge')
        files, optional = inventories(resources/'bridge')
        manifest=dict(host=host,arch=arch,version=VERSION,build=BUILD,release=release,python=files,bundledApi=optional,source=sources,minimum=TARGET,
                      daemon='local.gemini-desktop-bridge.'+('native' if host=='win-mac' else 'allow'),
                      runtime=runtime,signing=identity,terminalArchive=sha(archive))
        if args.console_only:
            def service_sources(items):
                return {k:v for k,v in items.items() if k.startswith(('bridge/','src/','services/terminal/','profiles/','terminal-host/','scripts/terminal_host.py','scripts/package_runtime.py'))}
            if (service_sources(sources)!=service_sources(prior['source']) or files!=prior['python'] or optional!=prior.get('bundledApi')
                    or manifest['terminalArchive']!=prior['terminalArchive']):
                raise RuntimeError('Service changes require a full build')
        (resources/'manifest.json').write_text(json.dumps(manifest,indent=2,sort_keys=True))
        run(*signer,app,timeout=70)
        run('codesign','--verify','--strict','--deep',app)
        run('/usr/bin/codesign','--verify','-R='+signature_requirement(host, hosts),app)
        if custom:
            verify_custom_app(helper, host, hosts, DESKTOP_ID)
            verify_custom_app(app/terminal_host.NESTED_APP_RELPATH, host, hosts, TERMINAL_ID)
        dest=out/app.name
        package=out/f'GeminiBridge-{VERSION}-{host}-{arch}.zip'
        if (any(p.exists() for p in (dest, package, out/COMMAND, out/'release.json', out/'SHA256SUMS.txt'))
                or (custom and (out/installer_dir.name).exists())):
            raise SystemExit('Use a fresh --output directory')
        distribution=work/'distribution'
        distribution.mkdir()
        app.rename(distribution/app.name)
        write_launcher(distribution/COMMAND,host,hosts)
        archive_distribution(distribution, package)
        (distribution/app.name).rename(dest)
        (distribution/COMMAND).rename(out/COMMAND)
        pin=write_release(out,package,dest,manifest,hosts)
        if custom:
            installer_dir.rename(out/installer_dir.name)
        print('VERIFIED',host,release,package,'release.json SHA256',pin,flush=True)


if __name__=='__main__': main()
