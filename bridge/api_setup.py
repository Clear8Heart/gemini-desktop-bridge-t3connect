"""Configure membership offline and manage the explicitly enabled local service."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import ssl
import socket
import subprocess
import tempfile
import time
from urllib.request import urlopen

from api_membership import majority, membership, node_name, profiles_for, roster_id
from api_peer import certificate, peer_address


def public_id(cert):
    return hashlib.sha256(certificate(cert)).hexdigest()


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,path)


def profile(name, address, port, *, role=None, account_group=None, capacity=None):
    node_name(name)
    if type(port) is not int or not 1024<=port<=65535:
        raise ValueError('Invalid peer port')
    row = {'address':peer_address(address),'port':port,'certificate':name+'.pem'}
    if role is not None:
        row['role'] = role
    if account_group is not None:
        row['account_group'] = account_group
    if capacity is not None:
        row['capacity'] = row['max_capacity'] = capacity
    return profiles_for({'name':name,'nodes':{name:row}})[name]


def load(root):
    return json.loads((root/'config.json').read_text())


def save(root, config):
    write_atomic(root/'config.json',json.dumps(config,indent=2,sort_keys=True).encode())


def private_root(root):
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.is_symlink() or root.stat().st_uid!=os.geteuid() or root.stat().st_mode & 0o077:
        raise ValueError('Private data directory required')


@contextmanager
def configuration_lock(root):
    """Runtime holds the same lock throughout execution, including startup."""
    private_root(root)
    fd = os.open(root/'membership.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('Stop the API runtime before changing membership') from exc
        yield
    finally:
        os.close(fd)


def initialize(root, name, address, port=8788, *, count=None, local_only=False, **attrs):
    member=profile(name,address,port,**attrs)
    if count is not None:
        majority(count)
    private_root(root)
    if any(os.path.lexists(root/n) for n in ('config.json','identity.key',member['certificate'])):
        raise FileExistsError('Refusing to replace an existing Bridge identity')
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        key=Path(tmp)/'identity.key'
        cert=Path(tmp)/member['certificate']
        subprocess.run(['/usr/bin/openssl','req','-new','-newkey','rsa:3072','-nodes','-x509',
                        '-days','730','-subj','/CN='+name,'-keyout',str(key),'-out',str(cert)],
                       capture_output=True,check=True,timeout=45)
        key.chmod(0o600)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(cert),str(key))
        os.link(key,root/key.name)
        os.link(cert,root/cert.name)
    config=dict(name=name,private_key='identity.key',port=8787,enabled=False,nodes={name:member},
                manage_from=[],client_identities={})
    if count is not None:
        config['expected_count']=count
    if local_only:
        config['local_only']=True
    save(root,config)
    return public_id(root/member['certificate'])


def pair(root,name,address,port,peer_cert,expected,manage=False,**attrs):
    config=load(root)
    if config['enabled'] or name==config['name']:
        raise ValueError('Pair while disabled and never replace the local identity')
    member=profile(name,address,port,**attrs)
    names = membership(set(config['nodes']) | {name})
    if len(names)>config.get('expected_count',len(names)):
        raise ValueError('Increase the configured count before adding more nodes')
    der=certificate(peer_cert)
    fingerprint=hashlib.sha256(der).hexdigest()
    if expected.lower()!=fingerprint:
        raise ValueError('Public certificate fingerprint mismatch')
    for peer,record in config['nodes'].items():
        old=public_id(root/record['certificate'])
        if (name==peer)!=(fingerprint==old):
            raise ValueError('Pairing would replace or duplicate an identity')
    existing=root/member['certificate']
    if os.path.lexists(existing) and (existing.is_symlink() or public_id(existing)!=fingerprint):
        raise ValueError('A different device previously used this name')
    write_atomic(existing,ssl.DER_cert_to_PEM_cert(der).encode('ascii'))
    config['nodes'][name]=member
    config['manage_from']=sorted((set(config['manage_from'])-{name}) | ({name} if manage else set()))
    save(root,config)


def resize(root,count, *, address=None):
    majority(count)
    config=load(root)
    # Never lower a live quorum to work around a partition. An interrupted turn
    # or pending release must be reconciled on the old membership first.
    for db,queries in [('turns.sqlite3',('SELECT 1 FROM turns WHERE is_open=1','SELECT 1 FROM pending_release')),
                       ('jobs.sqlite',('SELECT 1 FROM jobs WHERE done=0',)),
                       ('votes.sqlite3',('SELECT 1 FROM grants WHERE outcome IS NULL',))]:
        path = root/db
        if path.exists():
            conn=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
            try:
                if any(conn.execute(q+' LIMIT 1').fetchone() for q in queries):
                    raise RuntimeError('Reconcile outstanding tasks before changing membership')
            finally:
                conn.close()
    if address is not None:
        config['nodes'][config['name']]['address'] = peer_address(address)
    if count > 1:
        config.pop('local_only',None)
    config.update(enabled=False,expected_count=count)
    save(root,config)


def remove(root,name):
    config=load(root)
    if config['enabled'] or name==config['name'] or name not in config['nodes']:
        raise ValueError('Remove a paired remote node only after offline resize')
    del config['nodes'][name]
    config['manage_from']=[m for m in config['manage_from'] if m!=name]
    # Retain public certificate, ledger and history for old turns.
    save(root,config)


def agent_plist(root,app):
    resources=app/'Contents/Resources'
    return plistlib.dumps(dict(Label='local.gemini-bridge.api-v3',RunAtLoad=True,
        KeepAlive={'SuccessfulExit':False},ThrottleInterval=30,ProcessType='Background',
        ProgramArguments=[str(resources/'python/bin/python3'),'-E','-s','-B',str(resources/'bridge/api_runtime.py'),
                          '--config',str(root/'config.json')]))


def describe(root):
    config = load(root)
    nodes = config['nodes']
    pins = {certificate(root/v['certificate']):name for name,v in nodes.items()}
    if len(pins)!=len(nodes):
        raise ValueError('Duplicate certificate')
    count=config.get('expected_count',len(nodes))
    return dict(name=config['name'],members=sorted(nodes),count=len(nodes),expected_count=count,
                required=majority(count),enabled=config['enabled'],roster=roster_id(pins),
                fingerprint=public_id(root/nodes[config['name']]['certificate']),
                address=nodes[config['name']]['address'])


def prepare(root):
    config=load(root)
    profiles_for(config)
    describe(root)
    config['enabled']=True
    target=root/'local.gemini-bridge.api-v3.plist'
    write_atomic(target,agent_plist(root,Path.home()/'Applications/Gemini Bridge.app'))
    save(root,config)
    return target


LAUNCH_LABEL = 'local.gemini-bridge.api-v3'


def persistent_agent_path():
    return Path.home()/'Library/LaunchAgents'/(LAUNCH_LABEL+'.plist')


def _write_persistent_agent(root):
    target = persistent_agent_path()
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    write_atomic(target,agent_plist(root,Path.home()/'Applications/Gemini Bridge.app'))
    return target


def _validate_bootstrap_config(root, name):
    config = load(root)
    if config.get('name') != name:
        raise ValueError('Existing API name does not match this host identity')
    profiles_for(config)
    describe(root)
    local = config['nodes'][name]
    cert = root/local['certificate']
    key = root/config['private_key']
    if cert.is_symlink() or not cert.is_file() or key.is_symlink() or not key.is_file():
        raise ValueError('Existing API identity is incomplete or unsafe')
    return config


def _private_control_socket(root):
    path = root/'control.sock'
    if path.is_symlink() or not path.is_socket():
        raise RuntimeError('API management socket is unavailable')
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError('API management socket is not private')
    return path


def _control_request(root, request, timeout=1.0):
    path = _private_control_socket(root)
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall((json.dumps(request,ensure_ascii=False)+'\n').encode())
        with connection.makefile('rb') as stream:
            raw = stream.readline(131073)
    if len(raw)>131072 or not raw.endswith(b'\n'):
        raise RuntimeError('Invalid API management response')
    try:
        response = json.loads(raw)
    except (UnicodeDecodeError,json.JSONDecodeError) as exc:
        raise RuntimeError('Invalid API management response') from exc
    if not isinstance(response,dict):
        raise RuntimeError('Invalid API management response')
    if response.get('ok') is not True:
        raise RuntimeError(str(response.get('error','API management request failed')))
    return response.get('result')


def _http_health(port, timeout=1.0):
    with urlopen('http://127.0.0.1:%d/health' % int(port),timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError('API HTTP health check failed')
        payload = json.loads(response.read(65537))
    if not isinstance(payload,dict) or payload.get('status') != 'ok' \
            or payload.get('service') != 'gemini-bridge' or payload.get('version') != '0.3.0':
        raise RuntimeError('API HTTP health check failed')


def _runtime_is_live(root):
    path = root/'control.sock'
    if not path.is_socket():
        return False
    try:
        return isinstance(_control_request(root,{'action':'status'}),dict)
    except (ConnectionRefusedError,FileNotFoundError):
        return False


def _wait_for_runtime(root, config, timeout=12.0):
    deadline = time.monotonic()+timeout
    last = None
    while time.monotonic() < deadline:
        try:
            state = _control_request(root,{'action':'status'})
            if not isinstance(state,dict) or state.get('node') != config['name']:
                raise RuntimeError('API management identity does not match configuration')
            if set(state.get('members',())) != set(config['nodes']):
                raise RuntimeError('API management membership does not match configuration')
            if state.get('required') != majority(config.get('expected_count',len(config['nodes']))):
                raise RuntimeError('API management quorum does not match configuration')
            _http_health(config.get('port',8787))
            return state
        except (OSError,RuntimeError,TypeError,ValueError,sqlite3.Error) as exc:
            last = exc
            time.sleep(0.1)
    raise RuntimeError('API runtime did not become ready: %s' % (last or 'timeout'))


def _has_open_rows(path, query):
    if not path.exists():
        return False
    conn=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        try:
            return conn.execute(query).fetchone() is not None
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc).lower():
                return False
            raise
    finally:
        conn.close()


def _has_outstanding_work(root):
    return any((_has_open_rows(root/db, query) for db,query in (
        ('turns.sqlite3','SELECT 1 FROM turns WHERE is_open=1 LIMIT 1'),
        ('jobs.sqlite','SELECT 1 FROM jobs WHERE done=0 LIMIT 1'),
    )))


def _wait_for_idle(root, timeout=55.0):
    deadline=time.monotonic()+timeout
    while _has_outstanding_work(root):
        if time.monotonic() >= deadline:
            raise RuntimeError('Wait for in-flight API requests and jobs to finish before stopping')
        time.sleep(0.1)


def bootstrap_local(root, name=None, address='127.0.0.1', http_port=8787, peer_port=8788):
    """Create and load a safe single-node API runtime for this Mac."""
    root = root.absolute()
    manifest = root.parent / 'bridge-release.json'
    expected = json.loads(manifest.read_text()).get('host') if manifest.exists() else None
    if name is not None and expected is not None and name != expected:
        raise ValueError('Requested API name does not match the installed host identity')
    name = expected or name or socket.gethostname().split('.')[0]
    active = _runtime_is_live(root)
    if active:
        config = _validate_bootstrap_config(root,name)
        target = _write_persistent_agent(root)
    else:
        with configuration_lock(root):
            if (root/'config.json').exists():
                config = _validate_bootstrap_config(root,name)
                # Preserve paired nodes, management grants and the configured quorum.
                config['enabled'] = True
                save(root,config)
            else:
                initialize(root,name,address,peer_port,count=1,local_only=True,
                           role='primary',account_group=name,capacity=1)
                config = load(root)
                config['port'] = int(http_port)
                config['enabled'] = True
                save(root,config)
            target = _write_persistent_agent(root)
    domain = f'gui/{os.getuid()}'
    service = f'{domain}/{LAUNCH_LABEL}'
    loaded = subprocess.run(['/bin/launchctl','print',service],capture_output=True,text=True)
    if loaded.returncode != 0:
        result = subprocess.run(['/bin/launchctl','bootstrap',domain,str(target)],capture_output=True,text=True)
        error = (result.stderr or result.stdout or '').lower()
        if result.returncode != 0:
            loaded = subprocess.run(['/bin/launchctl','print',service],capture_output=True,text=True)
            if loaded.returncode != 0 and 'already bootstrapped' not in error and 'already loaded' not in error:
                raise RuntimeError((result.stderr or result.stdout or 'launchctl bootstrap failed').strip())
    _wait_for_runtime(root,config)
    return target


def stop_local(root):
    root = root.absolute()
    config = load(root)
    control = (root/'control.sock').is_socket()
    if control:
        _control_request(root,{'action':'drain','enabled':True})
    _wait_for_idle(root)
    result = subprocess.run(['/bin/launchctl','bootout',f'gui/{os.getuid()}/{LAUNCH_LABEL}'],
                            capture_output=True,text=True)
    error = (result.stderr or result.stdout or '').lower()
    if result.returncode != 0 and not any(word in error for word in ('no such process','could not find service','not found')):
        raise RuntimeError((result.stderr or result.stdout or 'launchctl bootout failed').strip())
    deadline=time.monotonic()+12.0
    while True:
        try:
            with configuration_lock(root):
                config = load(root)
                config['enabled'] = False
                save(root,config)
            agent = persistent_agent_path()
            if agent.is_symlink():
                raise RuntimeError('Refusing a symlinked persistent launch agent')
            agent.unlink(missing_ok=True)
            return
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def main():
    default = Path.home()/'Library/Application Support/Gemini Desktop Bridge/api-v3'
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--root',type=Path,default=default)
    cli.add_argument('--json',action='store_true',help='Output only public membership information')
    commands=cli.add_subparsers(dest='action',required=True)
    for op in ('init','pair'):
        cmd=commands.add_parser(op)
        cmd.add_argument('node',type=node_name)
        cmd.add_argument('address')
        cmd.add_argument('--port',type=int,default=8788)
        cmd.add_argument('--role',choices=['primary','standby'])
        cmd.add_argument('--account-group')
        cmd.add_argument('--capacity',type=int)
        if op=='pair':
            cmd.add_argument('public_certificate',type=Path)
            cmd.add_argument('--fingerprint',required=True)
            cmd.add_argument('--allow-management',action='store_true')
        else:
            cmd.add_argument('--count',type=int,help='Total nodes, including this Mac')
    change=commands.add_parser('resize')
    change.add_argument('--count',type=int,required=True)
    change.add_argument('--address')
    commands.add_parser('remove').add_argument('node',type=node_name)
    commands.add_parser('show')
    commands.add_parser('prepare')
    commands.add_parser('bootstrap-local')
    commands.add_parser('stop-local')
    args=cli.parse_args()
    root=args.root.absolute()
    os.umask(0o077)
    try:
        if args.action=='show':
            if args.json and not (root/'config.json').exists():
                print('null')
                return
            print(json.dumps(describe(root),indent=2))
            return
        if (root/'control.sock').is_socket() and args.action not in ('bootstrap-local', 'stop-local'):
            cli.error('Stop the API runtime before changing membership')
        if args.action=='bootstrap-local':
            print('Bootstrapped', bootstrap_local(root))
            print(json.dumps(describe(root),indent=2))
            return
        if args.action=='stop-local':
            stop_local(root)
            print(json.dumps(describe(root),indent=2))
            return
        with configuration_lock(root):
            if args.action in ('init','pair'):
                attrs=dict(role=args.role,capacity=args.capacity,account_group=args.account_group)
                if args.action=='init':
                    pin=initialize(root,args.node,args.address,args.port,count=args.count,**attrs)
                    if not args.json:
                        print('Public certificate',root/(args.node+'.pem'))
                        print('SHA256',pin)
                else:
                    pair(root,args.node,args.address,args.port,args.public_certificate,args.fingerprint,
                         args.allow_management,**attrs)
            elif args.action=='remove':
                remove(root,args.node)
            elif args.action=='resize':
                resize(root,args.count,address=args.address)
            else:
                target = prepare(root)
                if not args.json:
                    print('Prepared launch configuration only',target)
            print(json.dumps(describe(root),indent=2))
    except (OSError,RuntimeError,ValueError,sqlite3.Error,KeyError) as err:
        cli.error(str(err))


if __name__=='__main__':
    main()
