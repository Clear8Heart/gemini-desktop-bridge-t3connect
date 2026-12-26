"""Gemini Bridge 0.3 runtime. Start only via an explicit per-device configuration."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import threading

from api_clients import ClientRegistry
from api_files import FileStore
from api_jobs import Jobs
from api_grants import Voter
from api_membership import profiles_for, roster_id
from api_http import make_server
from api_mesh import Mesh
from api_peer import PeerServer, Remote, certificate, tls_context
from api_service import NativeDesktop
from api_store import Store


def control_call(mesh, request):
    action = request['action']
    if action=='status':
        return mesh.admin_state()
    if action=='cluster':
        return {name:state for name,state in mesh._collect('admin_status')}
    if action in ('intake','quota'):
        target = request.get('node')
        if target not in mesh.profiles:
            raise ValueError('Unknown management target')
        if action=='quota':
            return mesh._call(target,'admin_quota')
        return mesh._call(target,'admin_intake',settings=request['settings'])
    if action=='drain' and isinstance(request.get('enabled'),bool):
        return mesh.set_intake({'draining':request['enabled']})
    if action in ('cancel','steer','input'):
        return mesh.control(request['client'],request['turn_id'],action,request['body'])
    raise ValueError('Unsupported operation')


class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        try:
            line = self.rfile.readline(131073)
            if len(line)>131072 or not line.endswith(b'\n'):
                raise ValueError('Invalid control request')
            data = control_call(self.server.mesh,json.loads(line))
            message = {'ok':True,'result':data}
        except Exception as error:
            message = {'ok':False,'error':getattr(error,'code','invalid_control_request')}
        self.wfile.write((json.dumps(message,ensure_ascii=False)+'\n').encode())


class ControlSocket(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    def __init__(self, path, mesh):
        self.mesh = mesh
        self.path = path
        if path.exists() or path.is_symlink():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise ValueError('Unexpected file at control socket path')
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise RuntimeError('A control server is already active')
        super().__init__(str(path),ControlHandler)
        path.chmod(0o600)
        self.inode = path.stat().st_ino

    def server_close(self):
        super().server_close()
        if hasattr(self,'inode') and self.path.exists() and self.path.lstat().st_ino==self.inode:
            self.path.unlink()


class Runtime:
    def __init__(self, root, config, desktop, *, files=None):
        self.root = Path(root).absolute()
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077 or self.root.stat().st_uid!=os.geteuid():
            raise ValueError('Private data directory required')
        nodes = profiles_for(config)
        name = config['name']
        local = nodes[name]
        cert = self.root/local['certificate']
        key = self.root/config['private_key']
        if key.is_symlink() or key.stat().st_mode & 0o077:
            raise ValueError('Private key must be owner-only')
        pins = {certificate(self.root/v['certificate']):k for k,v in nodes.items()}
        if len(pins)!=len(nodes):
            raise ValueError('Each paired Mac needs its own certificate')
        roster = roster_id(pins)
        pins.pop(certificate(cert))
        trusted = [self.root/nodes[n]['certificate'] for n in pins.values()]
        incoming = tls_context(cert,key,trusted,server=True)
        outgoing = tls_context(cert,key,trusted,server=False)
        peers = [Remote(n,nodes[n]['address'],nodes[n]['port'],outgoing,pin,roster,
                        timeout=config.get('peer_timeout',3)) for pin,n in pins.items()]
        self.registry = ClientRegistry(self.root/'clients.sqlite3')
        self.aliases = config.get('client_identities',{})
        if not all(isinstance(v,str) and v.strip() for v in self.aliases.values()):
            raise ValueError('Invalid client identity')
        from api_web import WebRouter
        # Remote members require the native binding protocol. Web is local to a standalone entry.
        web = None
        if isinstance(desktop,NativeDesktop) and not peers:
            settings = config.get('driver',{})
            driver_file = self.root/'bridge.toml'
            if driver_file.is_file():
                import tomllib  # Native runtime ships Python 3.11.
                with driver_file.open('rb') as stream:
                    settings = {**settings,**tomllib.load(stream).get('driver',{})}
            web = WebRouter(settings)
            if web.primary=='web2api_gemini' and web.url.port==config.get('port',8787):
                raise ValueError('Web upstream cannot use the API listener port')
        self.mesh = Mesh(Voter(name,self.root/'votes.sqlite3'),peers,Store(self.root/'turns.sqlite3'),
                         desktop,nodes,files=files or FileStore(self.root/'files'),poll=config.get('poll',1),
                         manage_from=config.get('manage_from',[]),web=web)
        self.workers = []
        self.servers = []
        try:
            self.peer = None
            if peers:
                self.peer = PeerServer(local['address'],local['port'],incoming,pins,self.mesh.handle,roster)
                self.servers.append(self.peer)
            self.http = make_server(config.get('port',8787),self.mesh,self.authenticate,poll_interval=0.25)
            self.servers.append(self.http)
            self.control = ControlSocket(self.root/'control.sock',self.mesh)
            self.servers.append(self.control)
            self.mesh.jobs = Jobs(self.root,self.mesh)
        except Exception:
            self.close()
            raise

    def authenticate(self, token):
        client = self.registry.authenticate(token)
        return self.aliases.get(client,client) if client else None

    def start(self):
        for server in self.servers:
            thread = threading.Thread(target=server.serve_forever,args=(0.05,),daemon=True)
            thread.start()
            self.workers.append((server,thread))

    def close(self):
        if hasattr(self.mesh,'jobs'):
            self.mesh.jobs.close()
        self.mesh.local.draining = True
        for server,thread in reversed(self.workers):
            server.shutdown()
            thread.join()
        self.workers.clear()
        for server in reversed(self.servers):
            server.server_close()
        self.servers.clear()
        self.mesh.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    options = parser.parse_args()
    from api_setup import configuration_lock
    with configuration_lock(options.config.resolve().parent):
        run_config(parser,options.config.resolve())


def run_config(parser,path):
    config = json.loads(path.read_text())
    if not config.get('enabled') is True:
        parser.error('API must be explicitly enabled on this node')
    root = path.parent
    installed = json.loads((root.parent/'bridge-release.json').read_text())
    if installed['host']!=config['name'] or not installed.get('runtime'):
        parser.error('Host or runtime does not match this installation')
    os.umask(0o077)
    done = threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):
        signal.signal(sig,lambda *_:done.set())
    runtime = Runtime(root,config,NativeDesktop())
    try:
        runtime.start()
        done.wait()
    finally:
        runtime.close()


if __name__=='__main__':
    main()
