"""Three real mTLS listeners, fresh temporary identities and no production executors."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bridge'))
from api_runtime import Runtime
from test_api_service import FakeDesktop


class Desktop(FakeDesktop):
    def ready(self):
        return True


class ClusterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory(dir='/tmp')
        cls.addClassCleanup(cls.work.cleanup)
        cls.root = Path(cls.work.name)
        cls.nodes = {}
        for name in ('deemac','lamac','win-mac'):
            folder = cls.root/name
            folder.mkdir(mode=0o700)
            cert = folder/'identity.pem'
            key = folder/'private.pem'
            subprocess.run(['/usr/bin/openssl','req','-new','-x509','-newkey','rsa:2048','-nodes',
                            '-subj','/CN='+name,'-days','2','-keyout',str(key),'-out',str(cert)],
                            stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,check=True,timeout=20)
            key.chmod(0o600)
            cls.nodes[name] = {'account_group':'B' if name=='deemac' else 'A',
                               'role':'standby' if name=='deemac' else 'primary',
                               'address':'127.0.0.1','certificate':str(cert)}

    def setUp(self):
        sockets=[]
        for config in self.nodes.values():
            sock=socket.socket()
            sock.bind(('127.0.0.1',0))
            sockets.append(sock)
            config['port']=sock.getsockname()[1]
        for sock in sockets:
            sock.close()
        self.apps={}
        self.keys={}
        self.desktops={}
        for name in self.nodes:
            data=Path(tempfile.mkdtemp(dir=self.root/name))
            config={'name':name,'nodes':self.nodes,'private_key':str(self.root/name/'private.pem'),
                    'port':0,'poll':0.02,'peer_timeout':1}
            self.desktops[name]=Desktop()
            app=Runtime(data,config,self.desktops[name])
            self.addCleanup(app.close)
            cid,self.keys[name]=app.registry.create('Pi')
            app.aliases[cid]='same-client'
            self.apps[name]=app
            app.start()

    def request(self,name,path='/v1/turns',body=None,key=None,token=None):
        conn=HTTPConnection('127.0.0.1',self.apps[name].http.server_port,timeout=6)
        headers={'Authorization':'Bearer '+(token or self.keys[name]),'Content-Type':'application/json'}
        if key:
            headers['Idempotency-Key']=key
        try:
            conn.request('POST' if body is not None else 'GET',path,json.dumps(body) if body is not None else None,headers)
            r=conn.getresponse()
            raw=r.read()
            if 'text/event-stream' in r.getheader('Content-Type'):
                return r.status,raw.decode()
            return r.status, json.loads(raw) if not r.getheader('Content-Disposition') else raw
        finally:
            conn.close()

    def admin(self,name,action,**fields):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(str(self.apps[name].root/'control.sock'))
            sock.sendall(json.dumps(dict(action=action,**fields)).encode()+b'\n')
            with sock.makefile() as f:
                return json.loads(f.readline())['result']

    def completed(self,name,tid):
        for _ in range(50):
            status,body=self.request(name,'/v1/turns/'+tid)
            if body.get('status')=='completed':
                return body
            time.sleep(0.03)
        self.fail((status,body))

    def test_racing_entries_follow_same_owner_and_session(self):
        body={'model':'gemini-neon@lamac','input':'hello','session_id':'same'}
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda n:self.request(n,body=body,key='common'),('win-mac','deemac')))
        self.assertEqual([s for s,_ in results],[202,202],results)
        tid,={r['turn_id'] for _,r in results}
        self.assertEqual(self.completed('deemac',tid)['text'],'confirmed')
        self.assertEqual(len(self.desktops['lamac'].requests),1)
        self.assertEqual(self.request('win-mac',body=body,key='common')[1]['turn_id'],tid)
        self.assertEqual(self.request('deemac',body=dict(body,input='changed'),key='common')[0],409)
        self.assertIn('turn.completed',self.request('win-mac','/v1/turns/'+tid+'/events?after=1')[1])
        self.assertEqual(self.request('deemac','/v1/turns/'+tid,token=self.keys['lamac'])[0],401)
        _,token=self.apps['deemac'].registry.create('another')
        self.assertEqual(self.request('deemac','/v1/turns/'+tid,token=token)[0],404)
        r=self.request('deemac',body={'input':'continue','session_id':'same'})
        self.assertEqual(r[0],202,r)
        self.completed('win-mac',r[1]['turn_id'])
        self.assertEqual(self.desktops['lamac'].requests[-1]['continue_from_task_id'],tid)

    def test_quorum_failure_never_resubmits_and_pin_is_strict(self):
        self.apps['lamac'].close()
        self.assertEqual(self.request('deemac',body={'input':'q','environment':'lamac'})[0],503)
        code,item=self.request('deemac',body={'input':'hello'})
        self.assertEqual(code,202,item)
        self.assertEqual(self.completed('deemac',item['turn_id'])['node'],'win-mac')
        self.apps['win-mac'].close()
        self.assertEqual(self.request('deemac',body={'input':'hello'})[0],503)
        self.assertEqual(self.desktops['deemac'].requests,[])

    def test_control_socket_and_drain(self):
        self.assertFalse(self.admin('lamac','status')['draining'])
        self.assertTrue(self.admin('lamac','drain',enabled=True)['draining'])
        self.assertEqual(self.request('lamac',body={'input':'test'})[0],503)
        self.assertEqual(self.request('win-mac',body={'input':'test','environment':'lamac'})[0],503)
        self.assertFalse(self.admin('lamac','drain',enabled=False)['draining'])
        self.assertEqual(self.request('lamac','/bridge/v1/rpc',body={'op':'vote'})[0],404)

    def test_cross_entry_file_and_artifact_isolation(self):
        code,uploaded=self.request('win-mac','/v1/files',{'filename':'demo.txt','mime_type':'text/plain','data':'dGVzdA=='})
        self.assertEqual(code,201,uploaded)
        desktop=self.desktops['lamac']
        desktop.outcome={'status':'completed','reply':'file done','media':[{'verified':True}]}
        desktop.artifacts=lambda tid,result:[('out.txt','text/plain',b'generated')]
        body={'environment':'lamac','parts':[{'type':'text','text':'read the attachment'},
                                            {'type':'file','file_id':uploaded['file_id']}]}
        code,item=self.request('win-mac',body=body,key='file')
        self.assertEqual(code,202,item)
        done=self.completed('deemac',item['turn_id'])
        self.assertEqual(Path(desktop.requests[0]['files'][0]).read_bytes(),b'test')
        url='/v1/files/'+done['artifacts'][0]['file_id']
        self.assertEqual(self.request('deemac',url),(200,b'generated'))
        _,other=self.apps['deemac'].registry.create('other')
        self.assertEqual(self.request('deemac',url,token=other)[0],404)

    def test_superagent_tasks_over_https(self):
        body={'tasks':[{'id':'plan','role':'planner','environment':'lamac','input':'plan'},
                       {'id':'review','environment':'win-mac','input':'review','depends_on':['plan']}]}
        code,item=self.request('deemac','/v1/superagent',body,key='plan')
        self.assertEqual(code,202,item)
        url='/v1/superagent/'+item['job_id']
        for _ in range(80):
            code,job=self.request('deemac',url)
            if job.get('status')=='completed':
                break
            time.sleep(.05)
        self.assertEqual(job['status'],'completed',job)
        self.assertEqual(len(self.desktops['lamac'].requests),1)
        self.assertEqual(len(self.desktops['win-mac'].requests),1)
        self.assertIn('confirmed',self.desktops['win-mac'].requests[0]['message'])
        self.assertTrue(self.request('deemac',url+'/events')[1]['events'])
        _,other=self.apps['deemac'].registry.create('other')
        self.assertEqual(self.request('deemac',url,token=other)[0],404)

    def test_paired_admin_changes_capacity_and_quota_never_uses_client_key(self):
        remote=self.apps['lamac'].mesh
        before=self.admin('deemac','cluster')
        self.assertEqual(list(before),['deemac'])
        remote.managers.add('deemac')
        self.assertIn('lamac',self.admin('deemac','cluster'))
        settings={'weight':3,'capacity':1,'draining':False}
        self.assertEqual(self.admin('deemac','intake',node='lamac',settings=settings),settings)
        self.assertEqual(remote.local.capacity,1)
        self.assertEqual(json.loads(remote.settings.read_text()),settings)
        self.desktops['lamac'].quota=lambda:{'five_hour':{'remaining_percent':0},'weekly':{'remaining_percent':50}}
        quota=self.admin('deemac','quota',node='lamac')
        self.assertEqual(quota['five_hour_remaining_pct'],0)
        self.assertEqual(self.request('deemac','/v1/admin/intake',settings)[0],404)
        code,obj=self.request('deemac',body={'input':'new task'})
        self.assertEqual(code,202,obj)
        self.assertEqual(self.completed('deemac',obj['turn_id'])['node'],'deemac')

    def test_pairing_binds_public_identities_and_never_shares_private_keys(self):
        from api_setup import initialize, pair, public_id, agent_plist
        import plistlib
        root=self.root/'setup'
        fingerprint=initialize(root,'deemac','127.0.0.1',8765)
        self.assertEqual(fingerprint,public_id(root/'deemac.pem'))
        with self.assertRaises(FileExistsError):
            initialize(root,'deemac','127.0.0.1')
        source=self.root/'lamac'/'identity.pem'
        with self.assertRaises(ValueError):
            pair(root,'lamac','127.0.0.1',8767,source,'wrong')
        self.assertFalse((root/'lamac.pem').exists())
        pair(root,'lamac','127.0.0.1',8767,source,public_id(source),True)
        with self.assertRaises(ValueError):
            pair(root,'win-mac','127.0.0.1',8768,source,public_id(source))
        with self.assertRaises(ValueError):
            pair(root,'win-mac','0.0.0.0',8768,source,public_id(source))
        cfg=json.loads((root/'config.json').read_text())
        self.assertFalse(cfg['enabled'])
        self.assertEqual(cfg['manage_from'],['lamac'])
        self.assertNotIn('PRIVATE KEY',(root/'lamac.pem').read_text())
        args=plistlib.loads(agent_plist(root,Path('/tmp/Example.app')))['ProgramArguments']
        self.assertTrue(args[0].endswith('/Contents/Resources/python/bin/python3'))
        self.assertIn(str(root/'config.json'),args)

    def test_wrong_certificate_fails_before_forwarding(self):
        remote=self.apps['deemac'].mesh.peers['lamac']
        remote.pin=b'incorrect'
        with self.assertRaises(OSError):
            remote.call('snapshot')
        self.assertEqual(self.request('deemac',body={'input':'test','model':'gemini-neon@lamac'})[0],503)
        self.assertFalse(self.desktops['lamac'].requests)
