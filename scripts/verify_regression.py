#!/usr/bin/env python3
"""Run each Python module with a private HOME and report every failure, including import errors."""
from pathlib import Path
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PROFILE = '''(version 1)
(allow default)
(deny process-exec (literal "/usr/bin/ssh") (literal "/bin/launchctl") (literal "/usr/bin/open") (literal "/usr/bin/osascript"))
(deny network-outbound (remote ip "*:*"))
(allow network-outbound (remote ip "localhost:*"))'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    out=args.output.resolve()
    out.mkdir(mode=0o700,parents=True,exist_ok=False)
    os.nice(15)
    records=[]
    files=sorted((ROOT/'tests').glob('test*.py'),key=lambda f:-f.stat().st_size)
    for file in files:
        started=time.monotonic()
        with tempfile.TemporaryDirectory(prefix='gb-test-',dir='/tmp') as tmp:
            env=dict(HOME=tmp,TMPDIR=tmp+'/',PATH='/usr/bin:/bin:/usr/sbin:/sbin',PYTHONPATH='tests:bridge',
                     PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',GEMINI_API_PORT='1')
            if file.stem == 'test_ui_goal' and (node := shutil.which('node')):
                (Path(tmp)/'node').symlink_to(node)
                env['PATH'] = tmp + os.pathsep + env['PATH']
            cmd=['/usr/bin/sandbox-exec','-p',PROFILE,sys.executable,'-B','-m','unittest','-v',file.stem]
            try:
                result=subprocess.run(cmd,env=env,cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                                      timeout=1000 if file.stem=='test_server' else 240)
                raw=result.stdout
                exitcode=result.returncode
            except subprocess.TimeoutExpired as err:
                raw=err.stdout or b''
                exitcode=124
        log=raw.decode('utf-8',errors='replace')
        (out/(file.stem+'.log')).write_text(log)
        summary=re.findall(r'^Ran (\d+) tests? in ',log,re.M)
        count=int(summary[-1]) if summary else 0
        passed=bool(exitcode==0 and count and re.search(r'^OK$',log,re.M))
        item=dict(module=file.stem,seconds=round(time.monotonic()-started,2),tests=count,exit=exitcode,ok=passed)
        records.append(item)
        print(json.dumps(item),flush=True)
        (out/'modules.json').write_text(json.dumps(records,indent=2))
    failures=[r['module'] for r in records if not r['ok']]
    print('modules',len(records),'tests',sum(r['tests'] for r in records),'failed modules',failures)
    return 1 if failures or not records else 0


if __name__=='__main__':
    raise SystemExit(main())
