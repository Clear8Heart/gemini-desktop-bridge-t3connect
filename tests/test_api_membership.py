"""Variable membership, including mTLS, actual peer loss and offline resizing."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bridge'))
from api_grants import Grant, NoQuorum, Quorum, Voter
from api_membership import majority, membership, node_name, profiles_for
from api_runtime import Runtime
from api_scheduler import policy_for_profiles, NodeSnapshot, ScheduleRequest, schedule_request
from api_service import ServiceError
import api_setup
from api_setup import configuration_lock, describe, initialize, pair, prepare, public_id, remove, resize, bootstrap_local, stop_local
from api_store import Store
from test_api_mesh import Desktop


class MembershipTest(unittest.TestCase):
    def test_names_count_and_casefold(self):
        for value in (None,False,0,-1,2.5,'3'):
            with self.assertRaises(ValueError):
                majority(value)
        for invalid in ('','auto','AUTO','../node','a..b','-oCommand','host@local','a/b','a b','x'*49):
            with self.assertRaises(ValueError):
                node_name(invalid)
        for names in ([],['Mac','mac'],['a','a'],'string'):
            with self.assertRaises(ValueError):
                membership(names)
        self.assertEqual([majority(i) for i in range(1,8)], [1,2,2,3,3,4,4])

    def test_quorum_is_based_on_configuration_not_responses(self):
        with tempfile.TemporaryDirectory() as tmp:
            names=['alpha','beta','gamma','delta','epsilon','zeta']
            group=[Voter(n,Path(tmp)/(n+'.db')) for n in names]
            for count in range(1,7):
                needed=majority(count)
                grant=Grant('client',None,'key'+str(count),'fp','turn'+str(count),names[0])
                with self.assertRaises(NoQuorum):
                    Quorum(group[:needed-1],members=names[:count]).acquire(grant)
                quorum=Quorum(group[:needed],members=names[:count])
                self.assertEqual(quorum.acquire(grant),grant)
                self.assertTrue(quorum.start(grant))
                self.assertFalse(Quorum(group[:count],members=names[:count]).start(grant))
                quorum.finish(grant,'completed')

    def test_limits_follow_profile_and_no_phantom_legacy_nodes(self):
        rows={n:{'capacity':4,'max_capacity':4} for n in ('a','b','c')}
        rows['d']={'role':'standby','capacity':2,'max_capacity':2}
        profiles=profiles_for({'name':'a','nodes':rows})
        policy=policy_for_profiles(profiles)
        self.assertEqual((policy.primary_pool_hard_cap,policy.total_pool_hard_cap),(12,14))
        nodes=[NodeSnapshot(n,n,role=p['role'],max_generation_concurrency=p['capacity'],
                            active_generations=(4 if n in ('a','b') else 0)) for n,p in profiles.items()]
        self.assertEqual(schedule_request(ScheduleRequest('ninth'),nodes,policy=policy).selected_node,'c')
        self.assertEqual(schedule_request(ScheduleRequest('standby'),nodes[:2]+nodes[3:],policy=policy).selected_node,'d')
        for cfg in ({'name':'a','nodes':rows,'expected_count':0}, {'name':'a','nodes':rows,'expected_count':5},
                    {'name':'a','nodes':rows,'manage_from':['stranger']}, {'name':'q','nodes':rows},
                    {'name':'a','nodes':{'a':{'capacity':4,'max_capacity':2}}}):
            with self.assertRaises(ValueError):
                profiles_for(cfg)


class VariableRuntimeTest(unittest.TestCase):
    names=('desk','desk_lab','mini.office','fourth','studio-5')

    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(dir='/tmp')
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root=Path(cls.tmp.name)
        for name in cls.names:
            directory=cls.root/name
            directory.mkdir(mode=0o700)
            subprocess.run(['/usr/bin/openssl','req','-new','-x509','-newkey','rsa:2048','-nodes',
                            '-subj','/CN='+name,'-days','1','-keyout',str(directory/'key'),
                            '-out',str(directory/'cert')],capture_output=True,check=True,timeout=15)
            (directory/'key').chmod(0o600)

    def cluster(self,count,*,mismatch=False):
        directory=Path(tempfile.mkdtemp(dir=self.root))
        nodes={}
        sockets=[]
        for name in self.names[:count]:
            sock=socket.socket();sockets.append(sock)
            sock.bind(('127.0.0.1',0))
            nodes[name]=dict(address='127.0.0.1',port=sock.getsockname()[1],certificate=str(self.root/name/'cert'))
        for sock in sockets:
            sock.close()
        apps=[]
        for i,name in enumerate(nodes):
            roster=dict(nodes)
            if mismatch and i>0:
                roster.pop(self.names[3-i])
            cfg={'name':name,'nodes':roster,'private_key':str(self.root/name/'key'),
                 'port':0,'poll':.02,'peer_timeout':1}
            app=Runtime(directory/name,cfg,Desktop())
            self.addCleanup(app.close)
            apps.append(app)
            app.start()
        return apps

    def test_single_mac_does_not_open_peer_listener(self):
        app,=self.cluster(1)
        self.assertIsNone(app.peer)
        self.assertEqual(app.mesh.ready(),dict(ready=True,node='desk',reachable=1,configured=1,required=1,capacity=3))
        self.assertEqual(app.mesh.jobs.parallel_limit,3)
        turn=app.mesh.submit('pi','one',{'parts':[{'type':'text','text':'single'}]})
        self.await_result(app,turn['turn_id'])
        self.assertEqual(len(app.mesh.local.desktop.requests),1)

    def await_result(self, app, tid):
        for _ in range(60):
            response=app.mesh.get('pi',tid)
            if response['status']=='completed':
                return response
            time.sleep(.02)
        self.fail(response)

    def test_two_four_five_with_unreachable_members(self):
        for count in (2,4,5):
            with self.subTest(count=count):
                apps=self.cluster(count)
                first=apps[0]
                required=count//2+1
                try:
                    target=self.names[1 if count==2 else 2]
                    self.assertEqual(first.mesh.ready()['required'],required)
                    self.assertEqual(first.mesh.jobs.parallel_limit,3*count)
                    for app in apps[required:]:
                        app.close()
                    ready=first.mesh.ready()
                    self.assertEqual((ready['configured'],ready['reachable'],ready['ready']),(count,required,True))
                    request={'environment':target,'parts':[{'type':'text','text':'pinned'}]}
                    turn=first.mesh.submit('pi','two',request)
                    self.assertEqual(self.await_result(first,turn['turn_id'])['node'],target)
                    self.assertEqual(apps[1].mesh.submit('pi','two',request)['turn_id'],turn['turn_id'])
                    apps[required-1].close()
                    self.assertFalse(first.mesh.ready()['ready'])
                    with self.assertRaises(ServiceError) as caught:
                        first.mesh.submit('pi','must-not-send',{'parts':[{'type':'text','text':'no'}]})
                    self.assertEqual(caught.exception.code,'no_quorum')
                    self.assertEqual(sum(len(a.mesh.local.desktop.requests) for a in apps),1)
                finally:
                    for app in apps:app.close()

    def test_same_certificates_different_membership_rejected(self):
        apps=self.cluster(3,mismatch=True)
        for app in apps:
            self.assertFalse(app.mesh.ready()['ready'])
            with self.assertRaises(ServiceError):
                app.mesh.submit('pi','blocked',{'parts':[{'type':'text','text':'no'}]})
            self.assertEqual(app.mesh.local.desktop.requests,[])

    def test_bootstrap_local_is_explicit_and_loads_existing_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'api-v3'
            home = Path(tmp) / 'home'
            initialize(root, 'local-test', '127.0.0.1', count=1, capacity=1)
            prepare(root)
            def launchctl_result(command, **_):
                return mock.Mock(returncode=1 if command[1] == 'print' else 0, stdout='', stderr='')
            with mock.patch('api_setup.Path.home', return_value=home), \
                 mock.patch('api_setup.subprocess.run', side_effect=launchctl_result) as run, \
                 mock.patch('api_setup._wait_for_runtime') as ready:
                target = bootstrap_local(root, 'local-test')
            self.assertTrue(target.is_file())
            self.assertEqual(target, home/'Library/LaunchAgents/local.gemini-bridge.api-v3.plist')
            self.assertTrue(json.loads((root / 'config.json').read_text())['enabled'])
            ready.assert_called_once()
            self.assertTrue(any(call.args[0][:2] == ['/bin/launchctl','bootstrap'] for call in run.call_args_list))
            self.assertFalse(any('-k' in call.args[0] for call in run.call_args_list))

    def test_bootstrap_local_rejects_name_confusion_and_preserves_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'api-v3'
            initialize(root, 'local-test', '127.0.0.1', count=2, capacity=1)
            cert = self.root/'desk'/'cert'
            pair(root, 'desk', '127.0.0.1', 8790, cert, public_id(cert), True)
            before = json.loads((root/'config.json').read_text())
            def launchctl_result(command, **_):
                return mock.Mock(returncode=1 if command[1] == 'print' else 0, stdout='', stderr='')
            with mock.patch('api_setup.Path.home', return_value=Path(tmp)/'home'), \
                 mock.patch('api_setup.subprocess.run', side_effect=launchctl_result), \
                 mock.patch('api_setup._wait_for_runtime'):
                bootstrap_local(root, 'local-test')
            after = json.loads((root/'config.json').read_text())
            self.assertEqual(after['nodes'], before['nodes'])
            self.assertEqual(after['manage_from'], ['desk'])
            self.assertEqual(after['expected_count'], 2)
            with self.assertRaises(ValueError):
                bootstrap_local(root, 'other-host')

    def test_runtime_readiness_preserves_paused_intake(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'api-v3'
            initialize(root, 'local-test', '127.0.0.1', count=1)
            config = json.loads((root/'config.json').read_text())
            state = {'node':'local-test','members':['local-test'],'required':1,'draining':True}
            with mock.patch('api_setup._control_request', return_value=state) as control, \
                 mock.patch('api_setup._http_health') as health:
                api_setup._wait_for_runtime(root, config, timeout=0.1)
            control.assert_called_once_with(root, {'action':'status'})
            health.assert_called_once_with(8787)

    def test_stop_local_drains_before_bootout_and_disables_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'api-v3'
            home = Path(tmp) / 'home'
            initialize(root, 'local-test', '127.0.0.1', count=1)
            agent = home/'Library/LaunchAgents/local.gemini-bridge.api-v3.plist'
            agent.parent.mkdir(parents=True)
            agent.write_text('plist')
            with mock.patch('api_setup.Path.home', return_value=home), \
                 mock.patch.object(Path, 'is_socket', return_value=True), \
                 mock.patch('api_setup._control_request') as control, \
                 mock.patch('api_setup._wait_for_idle') as idle, \
                 mock.patch('api_setup.subprocess.run', return_value=mock.Mock(returncode=0, stdout='', stderr='')) as run:
                stop_local(root)
            control.assert_called_once_with(root, {'action':'drain','enabled':True})
            idle.assert_called_once_with(root)
            self.assertEqual(run.call_args.args[0], ['/bin/launchctl','bootout',f'gui/{os.getuid()}/local.gemini-bridge.api-v3'])
            self.assertFalse(agent.exists())
            self.assertFalse(json.loads((root/'config.json').read_text())['enabled'])

    def test_jobs_protect_resize_and_local_only_is_removed_on_expansion(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / 'custom'
            initialize(custom, 'custom', '127.0.0.1', count=1, capacity=2)
            self.assertNotIn('local_only', json.loads((custom/'config.json').read_text()))
            root = Path(tmp) / 'api-v3'
            initialize(root, 'local-test', '127.0.0.1', count=1, local_only=True)
            self.assertTrue(json.loads((root/'config.json').read_text())['local_only'])
            import sqlite3
            db = sqlite3.connect(root/'jobs.sqlite')
            db.execute('CREATE TABLE jobs(done INTEGER NOT NULL)')
            db.execute('INSERT INTO jobs(done) VALUES (0)')
            db.commit()
            db.close()
            with self.assertRaises(RuntimeError):
                resize(root, 2)
            db = sqlite3.connect(root/'jobs.sqlite')
            db.execute('UPDATE jobs SET done=1')
            db.commit()
            db.close()
            resize(root, 2)
            self.assertNotIn('local_only', json.loads((root/'config.json').read_text()))

    def test_count_pair_remove_and_unsettled_turn(self):
        root=self.root/'settings'
        initialize(root,'mac-01','127.0.0.1',count=2,capacity=2)
        with self.assertRaises(ValueError):prepare(root)
        cert=self.root/'desk'/'cert'
        pair(root,'desk','127.0.0.1',8790,cert,public_id(cert),True)
        self.assertTrue(prepare(root).is_file())
        self.assertEqual(describe(root)['required'],2)
        with configuration_lock(root):
            with self.assertRaises(RuntimeError):
                with configuration_lock(root):
                    self.fail('Two configuration writers')
        store=Store(root/'turns.sqlite3')
        turn,_=store.create('pi','x','req',None,'gemini-neon','mac-01')
        with self.assertRaises(RuntimeError):resize(root,1)
        store.update('pi',turn['turn_id'],{'queued'},'cancelled')
        resize(root,1)
        with self.assertRaises(ValueError):remove(root,'mac-01')
        remove(root,'desk')
        prepare(root)
        self.assertEqual(describe(root)['members'],['mac-01'])
        self.assertEqual(json.loads((root/'config.json').read_text())['manage_from'],[])
        self.assertEqual(store.get('pi',turn['turn_id'])['status'],'cancelled')
