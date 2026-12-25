"""Explicit pairing for the optional API service. Does not register or load agents."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import ssl
import subprocess
import tempfile

from api_grants import MEMBERS
from api_peer import certificate, peer_address


def public_id(cert):
    return hashlib.sha256(certificate(cert)).hexdigest()


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,path)


def profile(name, address, port):
    if name not in MEMBERS or type(port) is not int or not 1024<=port<=65535:
        raise ValueError('Check node name and port')
    return dict(address=peer_address(address),port=port,certificate=name+'.pem',
                role='standby' if name=='deemac' else 'primary',weight=2 if name=='deemac' else 1,
                account_group='B' if name=='deemac' else 'A',capacity=2 if name=='win-mac' else 3)


def initialize(root, name, address, port=8788):
    member=profile(name,address,port)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise ValueError('Private data directory required')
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
    save(root,config)
    return public_id(root/member['certificate'])


def save(root, config):
    write_atomic(root/'config.json',json.dumps(config,indent=2,sort_keys=True).encode())


def pair(root,name,address,port,peer_cert,expected,manage=False):
    config=json.loads((root/'config.json').read_text())
    if config['enabled'] or name==config['name']:
        raise ValueError('Pair while disabled and never replace the local identity')
    member=profile(name,address,port)
    # Copy only the public certificate, never an entire source file or key.
    der=certificate(peer_cert)
    fingerprint=hashlib.sha256(der).hexdigest()
    if expected.lower()!=fingerprint:
        raise ValueError('Public certificate fingerprint mismatch')
    for peer,record in config['nodes'].items():
        old=public_id(root/record['certificate'])
        if (name==peer)!=(fingerprint==old):
            raise ValueError('Pairing would replace or duplicate an identity')
    write_atomic(root/member['certificate'],ssl.DER_cert_to_PEM_cert(der).encode('ascii'))
    config['nodes'][name]=member
    config['manage_from']=sorted((set(config['manage_from'])-{name}) | ({name} if manage else set()))
    save(root,config)


def agent_plist(root,app):
    resources=app/'Contents/Resources'
    return plistlib.dumps(dict(Label='local.gemini-bridge.api-v3',RunAtLoad=True,
        KeepAlive={'SuccessfulExit':False},ThrottleInterval=30,ProcessType='Background',
        ProgramArguments=[str(resources/'python/bin/python3'),'-E','-s','-B',str(resources/'bridge/api_runtime.py'),
                          '--config',str(root/'config.json')]))


def main():
    default = Path.home()/'Library/Application Support/Gemini Desktop Bridge/api-v3'
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--root',type=Path,default=default)
    commands=cli.add_subparsers(dest='action',required=True)
    for op in ('init','pair'):
        cmd=commands.add_parser(op)
        cmd.add_argument('node',choices=sorted(MEMBERS))
        cmd.add_argument('address')
        cmd.add_argument('--port',type=int,default=8788)
        if op=='pair':
            cmd.add_argument('public_certificate',type=Path)
            cmd.add_argument('--fingerprint',required=True)
            cmd.add_argument('--allow-management',action='store_true')
    commands.add_parser('prepare')
    args=cli.parse_args()
    root=args.root.absolute()
    os.umask(0o077)
    if args.action=='init':
        print('Public certificate', root/(args.node+'.pem'))
        print('SHA256',initialize(root,args.node,args.address,args.port))
    elif args.action=='pair':
        pair(root,args.node,args.address,args.port,args.public_certificate,args.fingerprint,args.allow_management)
    else:
        config=json.loads((root/'config.json').read_text())
        if set(config['nodes'])!=MEMBERS:
            cli.error('Finish pairing all three nodes first')
        config['enabled']=True
        save(root,config)
        target=root/'local.gemini-bridge.api-v3.plist'
        write_atomic(target,agent_plist(root,Path.home()/'Applications/Gemini Bridge.app'))
        print('Prepared launch configuration only',target)


if __name__=='__main__':
    main()
