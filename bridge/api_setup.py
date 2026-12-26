"""Offline membership configuration for Gemini Bridge. Never loads or stops agents."""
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


def initialize(root, name, address, port=8788, *, count=None, **attrs):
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
    config.update(enabled=True,expected_count=len(config['nodes']))
    target=root/'local.gemini-bridge.api-v3.plist'
    write_atomic(target,agent_plist(root,Path.home()/'Applications/Gemini Bridge.app'))
    save(root,config)
    return target


def bootstrap_local(root, name=None, address='127.0.0.1', http_port=8787, peer_port=8788):
    """Create and load a safe single-node API runtime for this Mac."""
    root = root.absolute()
    manifest = root.parent / 'bridge-release.json'
    expected = json.loads(manifest.read_text()).get('host') if manifest.exists() else None
    name = name or expected or socket.gethostname().split('.')[0]
    if expected:
        name = expected
    with configuration_lock(root):
        if (root/'config.json').exists():
            config = load(root)
            if config.get('name') != name and len(config.get('nodes', {})) == 1:
                old_name, member = next(iter(config['nodes'].items()))
                config['name'] = name
                config['nodes'] = {name: member}
                save(root, config)
            if config.get('name') != name:
                raise ValueError('Existing API identity belongs to another host')
            target = prepare(root) if not config.get('enabled') else root/'local.gemini-bridge.api-v3.plist'
            if not target.exists():
                target = prepare(root)
        else:
            initialize(root, name, address, peer_port, count=1, role='primary', account_group=name, capacity=1)
            config = load(root)
            config['port'] = int(http_port)
            save(root, config)
            target = prepare(root)
    domain = f'gui/{os.getuid()}'
    result = subprocess.run(['/bin/launchctl','bootstrap',domain,str(target)], capture_output=True, text=True)
    if result.returncode != 0 and 'already bootstrapped' not in (result.stderr or '').lower():
        raise RuntimeError((result.stderr or result.stdout or 'launchctl bootstrap failed').strip())
    subprocess.run(['/bin/launchctl','kickstart','-k',f'{domain}/local.gemini-bridge.api-v3'], capture_output=True, text=True, check=False)
    return target


def stop_local(root):
    subprocess.run(['/bin/launchctl','bootout',f'gui/{os.getuid()}/local.gemini-bridge.api-v3'], capture_output=True, text=True, check=False)
    config = load(root)
    config['enabled'] = False
    save(root, config)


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
            elif args.action=='bootstrap-local':
                raise RuntimeError('bootstrap-local is handled before the configuration lock')
            elif args.action=='stop-local':
                stop_local(root)
            else:
                target = prepare(root)
                if not args.json:
                    print('Prepared launch configuration only',target)
            print(json.dumps(describe(root),indent=2))
    except (OSError,RuntimeError,ValueError,sqlite3.Error,KeyError) as err:
        cli.error(str(err))


if __name__=='__main__':
    main()
