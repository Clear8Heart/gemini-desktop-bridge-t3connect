#!/usr/bin/env python3
"""Run the isolated 0.3 acceptance subset without a Bridge install or live account."""
from pathlib import Path
import argparse
import os
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
TESTS = ('test_api_web', 'test_api_clients', 'test_api_formats', 'test_api_http', 'test_api_store', 'test_api_scheduler',
         'test_api_grants', 'test_api_service', 'test_api_mesh', 'test_api_membership', 'test_api_jobs', 'test_api_files',
         'test_image_transport', 'test_console_data', 'test_dynamic_status', 'test_terminal_host',
         'test_unified_release', 'test_snapshot_bridge')


def verify(tmp, pi, interpreter):
    env = {'HOME':str(tmp), 'PATH':'/usr/bin:/bin:/usr/sbin:/sbin', 'TMPDIR':str(tmp)+'/',
           'PYTHONPATH':os.pathsep.join((str(ROOT/'tests'),str(ROOT/'bridge'))),
           'GEMINI_API_PORT':'1', 'PYTHONDONTWRITEBYTECODE':'1', 'PYTHONNOUSERSITE':'1'}
    def run(*args, **kw):
        return subprocess.run([str(x) for x in args], cwd=ROOT, env=env, timeout=120,check=True,**kw)
    run(interpreter,'-B','-m','unittest',*TESTS)
    if pi:
        run(interpreter,'-B','scripts/probe_pi_offline.py',pi)
    if sys.platform != 'darwin':
        return
    run('/usr/bin/swiftc','-warnings-as-errors','-typecheck',*sorted((ROOT/'console').glob('*.swift')))
    run('/usr/bin/swiftc','-warnings-as-errors','console/ConsoleModels.swift','tests/console_contract/main.swift',
        '-o',tmp/'verify')
    run(interpreter,'-B','-c', '''from pathlib import Path
import sys
from test_console_data import _seed_isolated_home, _run_cli
root = Path(sys.argv[1])
home = root/'fixture-home'
home.mkdir()
def generate(key, *args):
    p = _run_cli(home,*args)
    p.check_returncode()
    (root/key).write_text(p.stdout, encoding='utf-8')
generate('empty.json','bundle')
_seed_isolated_home(home)
generate('bundle.json','bundle')
generate('detail.json','task-detail','--task-id','acp-task-1')''',tmp)
    run(tmp/'verify',tmp/'empty.json',tmp/'bundle.json',tmp/'detail.json')
    print('Isolated checks complete. No agent loaded or production service restarted.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pi',type=Path,help='Optional local Pi CLI. Runs offline against a synthetic desktop.')
    parser.add_argument('--python',type=Path,default=Path(sys.executable))
    args = parser.parse_args()
    os.nice(15)
    with tempfile.TemporaryDirectory(prefix='gb-offline-') as temp:
        verify(Path(temp), args.pi.absolute() if args.pi else None,args.python.absolute())
