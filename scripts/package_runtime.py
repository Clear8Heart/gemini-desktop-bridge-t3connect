"""Stage a relocatable standalone CPython and the private Terminal Host."""
from pathlib import Path
import json
import shutil
import subprocess
import terminal_host as host
from release_manifest import tree_hash

PYTHON = Path('Contents/Resources/python')


def standalone(binary, arch):
    subprocess.run(['lipo', binary, '-verify_arch', arch], check=True)
    deps = subprocess.check_output(['otool', '-L', binary], text=True).splitlines()[1:]
    for line in deps:
        dep = line.strip().split(' (compatibility version')[0]
        if not dep.startswith(('/usr/lib/', '/System/Library/')):
            raise RuntimeError(f'{binary.name} requires an external library: {dep}')


def package(app, source, arch, signer, identity, version, build, terminal):
    node, python = source/'bin/node', source/'bin/python3.11'
    for exe in (node, python):
        standalone(exe, arch)
    dest = app/PYTHON
    (dest/'bin').mkdir(parents=True)
    interpreter = dest/'bin/python3'
    shutil.copyfile(python, interpreter)
    interpreter.chmod(0o755)
    subprocess.run([*signer, interpreter], check=True, timeout=45)
    lib = dest/'lib/python3.11'
    shutil.copytree(source/'lib/python3.11', lib,
                    ignore=shutil.ignore_patterns('site-packages', '__pycache__', '*.pyc', '*.so',
                                                  'test', 'tests', 'idlelib', 'ensurepip', 'tkinter',
                                                  'lib-dynload', 'config-*', '.DS_Store'))
    (lib/'lib-dynload').mkdir()
    (lib/'lib-dynload/.empty').touch()
    if not (lib/'LICENSE.txt').is_file():
        raise FileNotFoundError('Python license missing')
    shutil.copyfile(source/'LICENSE', app/'Contents/Resources/Node-LICENSE.txt')
    check = ('import json,sys,sqlite3,ssl,ctypes,hashlib,fcntl,urllib.request,platform,plistlib,zipfile,'
             'lzma,bz2,asyncio,concurrent.futures,http.server,socketserver,multiprocessing,resource,termios;'
             'assert sys.version_info[:2] == (3,11);print(json.dumps([sys.prefix,sys.exec_prefix,platform.python_version()]))')
    values = json.loads(subprocess.check_output([interpreter, '-I', '-B', '-S', '-c', check],
                                                text=True, env={'PATH':'/usr/bin:/bin'}, timeout=15))
    if any(Path(prefix).resolve() != dest.resolve() for prefix in values[:2]):
        raise RuntimeError('Python used an external standard library')
    artifact = host.build_terminal_host_bundle(
        output_dir=app/'Contents/Helpers', node_binary=node, arch=arch, version=version, build_version=build,
        icon_path=app/'Contents/Resources/GeminiBridge.icns', terminal_src_dir=terminal,
        signer=signer, expected_identity=identity, probe_built_binary=True)
    node_version = subprocess.check_output([artifact.bundled_node_path, '--version'], text=True,
                                            env={'PATH':'/usr/bin:/bin'}, timeout=15).strip()
    if not node_version.startswith('v24.'):
        raise RuntimeError('Expected Node 24')
    return dict(terminalHost=artifact.to_manifest_dict(), nodeVersion=node_version,
                pythonVersion=values[2], pythonExecutable=host.sha256_file(interpreter),
                pythonTree=tree_hash(dest))


def reuse(app, installed, previous):
    runtime = previous['runtime']
    if runtime.get('pythonTree') != tree_hash(installed/PYTHON):
        raise RuntimeError('A verified Python runtime requires a full build')
    for rel in (host.NESTED_APP_RELPATH, PYTHON):
        shutil.copytree(installed/rel, app/rel, symlinks=True)
    license_path = Path('Contents/Resources/Node-LICENSE.txt')
    shutil.copy2(installed/license_path, app/license_path)
    return runtime
