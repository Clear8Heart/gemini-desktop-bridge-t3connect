"""Authenticated, certificate-pinned Bridge peer RPC. No public listener or shell RPC."""
from __future__ import annotations

import http.client
import ipaddress
import json
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import threading

from api_grants import Grant, ConflictingTurn
from api_membership import node_name


MAX_PACKET = 24 * 1024 * 1024


def peer_address(host):
    ip = ipaddress.IPv4Address(host)
    if not ip.is_loopback and ip not in ipaddress.ip_network('100.64.0.0/10'):
        raise ValueError('Peer address must be a loopback or Tailscale IPv4 address')
    return str(ip)


def certificate(path):
    return ssl.PEM_cert_to_DER_cert(Path(path).read_text('ascii'))


def tls_context(cert, private_key, trusted, *, server):
    # Each peer has its own locally generated certificate. Trust is established
    # by an explicit out-of-band exchange of public certificates only.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not server:
        context.check_hostname = False  # The DER pin is checked before sending data.
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(str(cert), str(private_key))
    for path in trusted:
        context.load_verify_locations(cafile=str(path))
    return context


class PeerError(RuntimeError):
    def __init__(self, status, code):
        self.http_status, self.code = status, code
        super().__init__(code)


class Remote:
    def __init__(self, name, address, port, context, pin, roster, timeout=3):
        self.name = node_name(name)
        self.roster = roster
        self.address, self.port = peer_address(address), port
        self.context, self.pin, self.timeout = context, pin, timeout

    def call(self, op, **params):
        raw = json.dumps({'op':op, 'params':params},ensure_ascii=False,allow_nan=False).encode()
        if len(raw)>MAX_PACKET:
            raise PeerError(413,'peer_payload_too_large')
        c = http.client.HTTPSConnection(self.address,self.port,timeout=self.timeout,context=self.context)
        try:
            c.connect()
            if c.sock.getpeercert(binary_form=True) != self.pin:
                raise OSError('Peer identity mismatch')
            if op in ('control','submit','admin_quota'):
                c.sock.settimeout(48)
            c.request('POST','/bridge/v2/rpc',raw,{'Content-Type':'application/json','X-Bridge-Roster':self.roster})
            with c.getresponse() as response:
                data = response.read(MAX_PACKET+1)
            if len(data)>MAX_PACKET:
                raise OSError('Peer response exceeds size limit')
            body = json.loads(data)
            if response.status == 412:
                raise OSError('Peer membership mismatch')
            if response.status == 404:
                raise KeyError('Unknown resource')
            if response.status == 409 and body.get('code')=='conflicting_turn':
                raise ConflictingTurn('Conflicting turn')
            if response.status != 200:
                raise PeerError(response.status,body.get('code','peer_error'))
            return body['result']
        except (http.client.HTTPException,json.JSONDecodeError) as exc:
            raise OSError('Invalid peer response') from exc
        finally:
            c.close()

    def vote(self, grant):
        return Grant(**self.call('vote',grant=asdict(grant)))

    def start(self, grant, attempt):
        return self.call('start',grant=asdict(grant),attempt=attempt)

    def confirm(self, grant):
        return self.call('confirm',grant=asdict(grant))

    def finish(self, grant, outcome):
        return self.call('finish',grant=asdict(grant),outcome=outcome)


class PeerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, port, context, pins, handler, roster):
        self.roster = roster
        self.context = context
        self.pins = pins
        self.handler = handler
        super().__init__((peer_address(address),port),_Handler)

    def process_request_thread(self, sock, address):
        # Handshake on a worker, never on the accepting thread.
        try:
            sock.settimeout(8)
            with self.context.wrap_socket(sock,server_side=True) as tls:
                if tls.getpeercert(binary_form=True) in self.pins:
                    self.finish_request(tls,address)
        except OSError:
            pass
        finally:
            sock.close()

    def start(self):
        self.worker = threading.Thread(target=self.serve_forever,args=(0.05,),daemon=True)
        self.worker.start()

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_POST(self):
        if self.headers.get('X-Bridge-Roster') != self.server.roster:
            return self.reply(412,{'code':'membership_mismatch'})
        if self.path != '/bridge/v2/rpc' or self.headers.get('Transfer-Encoding'):
            return self.reply(400,{'code':'invalid_envelope'})
        try:
            length = int(self.headers.get('Content-Length','0'))
            if not 0<length<=MAX_PACKET:
                return self.reply(413,{'code':'invalid_length'})
            message = json.loads(self.rfile.read(length))
            if not isinstance(message,dict) or not isinstance(message.get('params'),dict):
                raise ValueError('Invalid envelope')
            sender = self.server.pins[self.connection.getpeercert(binary_form=True)]
            result = self.server.handler(sender,message.get('op'),message['params'])
            self.reply(200,{'result':result})
        except ConflictingTurn:
            self.reply(409,{'code':'conflicting_turn'})
        except KeyError:
            self.reply(404,{'code':'not_found'})
        except (ValueError,TypeError):
            self.reply(400,{'code':'invalid_request'})
        except Exception as exc:
            self.reply(getattr(exc,'http_status',503),{'code':getattr(exc,'code','peer_unavailable')})

    def reply(self,status,body):
        raw = json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(raw)
