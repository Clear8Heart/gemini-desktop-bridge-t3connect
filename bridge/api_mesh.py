"""Route API calls to a single execution Mac and observe that Mac after dispatch."""
from __future__ import annotations

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import secrets
import time

import api_scheduler as sched
from api_grants import Grant, MEMBERS, MAJORITY, Quorum, NoQuorum, ConflictingTurn
from api_peer import PeerError
from api_service import TaskService, ServiceError, request_fingerprint


class MeshFiles:
    """Pull file bytes only on demand, on behalf of the authenticated principal."""
    def __init__(self,mesh,local):
        self.mesh,self.local = mesh,local
        self.upload,self.publish,self.release = local.upload,local.publish,local.release

    def download(self,client,file_id):
        try:
            return self.local.download(client,file_id)
        except KeyError:
            pass
        for name in self.mesh.peers:
            try:
                result=self.mesh._call(name,'file',client=client,file_id=file_id)
            except (KeyError,ServiceError,PeerError):
                continue
            return result['meta'],base64.b64decode(result['data'],validate=True)
        raise KeyError('File unavailable')

    def expand(self,client,parts,turn_id):
        expanded=[]
        for part in parts:
            if part['type']!='file':
                expanded.append(part)
                continue
            try:
                expanded.extend(self.local.expand(client,[part],turn_id))
            except KeyError:
                meta,data=self.download(client,part['file_id'])
                expanded.append({'type':'resource','resource':{'name':meta['filename'],
                                 'mimeType':meta['mime_type'],'blob':base64.b64encode(data).decode()}})
        return expanded


class Mesh:
    @property
    def draining(self):
        return self.local.draining

    def __init__(self, voter, peers, store, desktop, profiles, *, files=None, poll=1.0):
        self.name = voter.name
        self.voter = voter
        self.peers = {p.name:p for p in peers}
        if self.name in self.peers or len(self.peers)!=len(peers):
            raise ValueError('Duplicate peer')
        self.profiles = profiles
        self.quorum = Quorum([voter,*peers])
        self.files = MeshFiles(self,files) if files else None
        self.local = TaskService(store,desktop,self.name,quorum=self.quorum,poll=poll,files=self.files)
        self.pool = ThreadPoolExecutor(max_workers=6)

    def close(self):
        self.local.close()
        self.pool.shutdown(wait=True)

    def snapshot(self):
        profile = self.profiles[self.name]
        models = self.local.models('')
        opened = self.local.store.open_turns()
        ready = self.local.ready()['ready']
        return {'node_id':self.name, 'account_group':profile['account_group'],
                'role':profile['role'], 'weight':profile.get('weight',1),
                'max_generation_concurrency':profile.get('capacity',sched.DEFAULT_NODE_HARD_CAPS[self.name]),
                'active_generations':len(opened), 'window_ready':ready, 'healthy':ready,
                'watchdog_paused':self.local.draining, 'models':models,
                'available_models':[m['id'] for m in models if m['id']!='gemini-auto']}

    def handle(self, sender, op, params):
        """Authenticated RPC allowlist. Voting calls never wait on task workers."""
        if sender not in self.quorum.peers:
            raise PeerError(403,'unpaired_device')
        if op in ('vote','start','finish','confirm'):
            grant = Grant(**params['grant'])
            if op in ('start','finish') and sender!=grant.owner:
                raise PeerError(403,'not_execution_node')
            if op=='vote':
                return asdict(self.voter.vote(grant))
            if op=='start':
                return self.voter.start(grant,params['attempt'])
            if op=='finish':
                return self.voter.finish(grant,params['outcome'])
            return self.voter.confirm(grant)
        if op=='locate':
            return self.voter.locate(params['client'],params['key'],params['session'])
        if op=='file' and self.files:
            meta,data = self.files.local.download(params['client'],params['file_id'])
            return {'meta':meta,'data':base64.b64encode(data).decode()}
        if op=='snapshot':
            return self.snapshot()
        if op=='submit':
            reservation = Grant(**params['grant'])
            if reservation.owner!=self.name:
                raise PeerError(409,'wrong_execution_node')
            return self.local.submit(reservation.client,params['key'],params['request'],reservation=reservation)
        if op in ('get','events','control'):
            client, tid = params['client'],params['turn_id']
            if op=='get':
                return self.local.get(client,tid)
            if op=='events':
                return self.local.events(client,tid,params['after'])
            return self.local.control(client,tid,params['action'],params['body'])
        raise PeerError(404,'rpc_not_found')

    def _call(self, name, op, **kwargs):
        if name==self.name:
            return self.handle(self.name,op,kwargs)
        if name not in self.peers:
            raise ServiceError(503,'node_unavailable','This node is not paired.')
        try:
            return self.peers[name].call(op,**kwargs)
        except OSError as exc:
            raise ServiceError(503,'node_unavailable','Reconnect to the original execution node.') from exc

    def _collect(self, op, **kwargs):
        jobs = {name:self.pool.submit(self._call,name,op,**kwargs) for name in self.quorum.peers}
        for name, job in jobs.items():
            try:
                yield name, job.result()
            except (ServiceError,PeerError,OSError):
                continue

    def ready(self):
        snapshots = list(self._collect('snapshot'))
        return {'ready':len(snapshots)>=MAJORITY and any(s['healthy'] for _,s in snapshots),
                'node':self.name,'reachable':len(snapshots)}

    def models(self, client):
        models = {}
        for _,snap in self._collect('snapshot'):
            if snap['healthy']:
                for row in snap['models']:
                    models[row['id']] = row
        return list(models.values())

    def _placement(self, request, bound):
        pin = request.get('environment')
        if pin=='auto':
            pin = None
        if pin and pin not in MEMBERS:
            raise ValueError('Unknown execution node')
        if pin and bound and pin!=bound:
            raise ServiceError(409,'session_pinned','Explicit handoff is required to change nodes.')
        pin = pin or bound
        nodes = []
        for name, summary in self._collect('snapshot'):
            if summary['node_id']!=name or self.profiles[name]['account_group']!=summary['account_group']:
                raise ServiceError(409,'profile_mismatch','Peer configuration disagrees with this entry.')
            models = summary.pop('models')
            effort = request.get('effort')
            if effort not in (None,'auto'):
                summary['available_models'] = [m['id'] for m in models if effort in m.get('efforts',[])]
            nodes.append(sched.NodeSnapshot(**summary))
        if pin and not any(n.node_id==pin and n.healthy for n in nodes):
            raise ServiceError(503,'node_unavailable','Pinned node unavailable. No other node was used.')
        text = '\n'.join(p['text'] for p in request['parts'] if p['type']=='text')
        req = sched.ScheduleRequest(secrets.token_hex(8), entry_node=self.name, pinned_node=pin,
                model=request.get('model') or 'gemini-auto', session_id=request.get('session_id'),
                task_kind=sched.TASK_SESSION_FOLLOWUP if bound else sched.TASK_USER_NEW,
                prompt_hint=text,context_chars=len(text),attachment_count=sum(p['type']!='text' for p in request['parts']))
        decision = sched.schedule_request(req,nodes,now=time.time())
        if decision.action==sched.ACTION_DISPATCH:
            return decision.selected_node
        if decision.action==sched.ACTION_QUEUE:
            candidates = {e.node_id for e in decision.evaluations if e.reasons and
                          set(e.reasons)<={'node_generation_full','window_busy','primary_pool_cap_reached','total_pool_cap_reached'}}
            choices = [n for n in nodes if n.node_id in candidates and (not pin or pin==n.node_id)]
            if choices:
                return min(choices,key=lambda n:(n.role!=sched.ROLE_PRIMARY,n.active_generations/n.weight,n.node_id)).node_id
        raise ServiceError(decision.http_status if decision.http_status>=400 else 503,
                           decision.reason,'No eligible execution node.')

    def submit(self,client,key,normalized):
        if self.local.draining:
            raise ServiceError(503,'draining','This entry is draining.')
        key = key or secrets.token_hex(20)
        sid = normalized.get('session_id')
        if len(key)>512 or (sid and len(sid)>512):
            raise ValueError('Invalid key or session ID')
        fingerprint = request_fingerprint(normalized)
        votes = list(self._collect('locate',client=client,key='key:'+key,session=sid))
        if len(votes)<MAJORITY:
            raise ServiceError(503,'no_quorum','At least two trusted Bridge nodes must be reachable.')
        retries = Counter(tuple(v['retry']) for _,v in votes if v['retry'])
        homes = {v['bound'] for _,v in votes if v['bound']}
        if len(homes)>1:
            raise ServiceError(409,'binding_conflict','Reconcile the native session before continuing.')
        if retries:
            (prior,tid,owner),count = retries.most_common(1)[0]
            if prior!=fingerprint:
                raise ServiceError(409,'idempotency_conflict','Retry key already used for different content.')
            if count>=MAJORITY:
                try:
                    return self.get(client,tid)
                except KeyError:
                    # The original entry may have crashed between allocation and delivery.
                    # Reuse the same owner and turn ID. Its local ledger still deduplicates.
                    pass
        else:
            owner = self._placement(normalized,next(iter(homes),None))
            tid = 'turn_'+owner+'_'+secrets.token_hex(12)
        claim = Grant(client,sid,'key:'+key,fingerprint,tid,owner)
        try:
            granted = self.quorum.acquire(claim)
        except ConflictingTurn as exc:
            raise ServiceError(409,'turn_conflict','The current session already has a turn.') from exc
        except NoQuorum as exc:
            raise ServiceError(503,'no_quorum','Unable to confirm execution ownership.') from exc
        return self._call(granted.owner,'submit',grant=asdict(granted),key=key,request=normalized)

    def _owner(self,tid):
        for name in MEMBERS:
            if tid.startswith('turn_'+name+'_'):
                return name
        return self.name

    def get(self,client,turn_id):
        return self._call(self._owner(turn_id),'get',client=client,turn_id=turn_id)

    def events(self,client,turn_id,after=0):
        return self._call(self._owner(turn_id),'events',client=client,turn_id=turn_id,after=after)

    def control(self,client,turn_id,action,body):
        return self._call(self._owner(turn_id),'control',client=client,turn_id=turn_id,action=action,body=body)
