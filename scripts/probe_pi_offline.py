#!/usr/bin/env python3
"""Exercise Pi against the 0.3 HTTP stack with no live Gemini connection."""
from pathlib import Path
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'bridge'), str(ROOT/'tests')]
from api_clients import ClientRegistry
from api_http import make_server
from api_service import TaskService
from api_store import Store
from model_identity import TIERS
from test_api_service import FakeDesktop


def probe(pi):
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder)
        registry = ClientRegistry(home/'api'/'clients.sqlite3')
        _, key = registry.create('Isolated Pi test')
        desktop = FakeDesktop()
        service = TaskService(Store(home/'api'/'turns.db'), desktop, 'lamac')
        http = make_server(0, service, registry.authenticate)
        worker = threading.Thread(target=http.serve_forever,daemon=True)
        worker.start()
        try:
            model = TIERS['deep'][0]
            config = {'api':'openai-completions', 'baseUrl':f'http://127.0.0.1:{http.server_port}/v1',
                      'apiKey':key,'models':[{'id':model,'input':['text','image']}]}
            agent = home/'agent'
            agent.mkdir()
            (agent/'models.json').write_text(json.dumps({'providers':{'bridge-test':config}}))
            env = {'HOME':folder, 'PI_CODING_AGENT_DIR':str(agent), 'PI_OFFLINE':'1',
                   'PATH':f'{pi.parent}:/usr/bin:/bin', 'TMPDIR':folder}
            def run(*options):
                cmd = [str(pi),'--offline','--no-session','--no-extensions','--no-skills','--no-mcp',
                       '--no-prompt-templates','--no-themes','--no-context-files','--no-approve',
                       '--provider','bridge-test','--model',model,'--system-prompt','Isolated protocol test',
                       '--print',*options,'local-test']
                return subprocess.run(cmd,cwd=folder,env=env,capture_output=True,text=True,timeout=30)
            png = ROOT/'console/Brand/Resources/Otter.png'
            for kind,options in [('text',[]),('image',['@'+str(png)])]:
                p = run('--no-tools',*options)
                if p.returncode != 0 or 'confirmed' not in p.stdout:
                    raise RuntimeError((p.stderr+p.stdout).replace(key,'[redacted]')[:300])
                arg = desktop.requests[-1]
                assert arg['model']=='深度、Neon' and 'local-test' in arg['message']
                if options:
                    assert Path(arg['files'][0]).read_bytes()==png.read_bytes()
                print(kind,'PASS',arg['model'],len(arg.get('files',[])),flush=True)
            p = run('--tools','read')
            assert p.returncode != 0 and len(desktop.requests)==2, 'client tools were not rejected before dispatch'
            print('unsupported client tools rejected before dispatch',flush=True)
            desktop.outcome={'status':'task_failed','code':'synthetic_failure'}
            p = run('--no-tools')
            print('task failure exit',p.returncode,'submissions',len(desktop.requests),flush=True)
            if p.returncode == 0 or len(desktop.requests)!=3:
                raise RuntimeError('Task failure was swallowed or replayed')
        finally:
            http.shutdown()
            worker.join()
            http.server_close()
            service.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pi', type=Path)
    probe(parser.parse_args().pi.absolute())
