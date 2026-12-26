"""Loopback Task driver for unbound Chat Completions. No browser state is read."""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from api_scheduler import normalize_model_name

WEB = 'web2api_gemini'
AX = 'macos_gemini'
MAX_BYTES = 8 * 1024 * 1024
LEVELS = ('minimal','low','medium','high','max')


class WebFailure(Exception):
    def __init__(self, code, *, retry=False):
        super().__init__(code)
        self.code, self.retry = code, retry


def normalize_suffix(body):
    model = body.get('model')
    if not isinstance(model,str):
        return body
    match = re.fullmatch(r'(.+?)(?:\(([a-z]+)\)|@think=([a-z]+))',model.strip(),re.I)
    if not match:
        return body
    level = (match[2] or match[3]).lower()
    if level not in LEVELS:
        raise ValueError('Unsupported thinking effort')
    result = dict(body,model=match[1])
    if not any(body.get(k) for k in ('effort','reasoning_effort','reasoning')):
        result['effort'] = level
    return result


def _check_response(response):
    if response.status == 200:
        return
    reason = response.read(2048).lower()
    if response.status in (401,403) or any(x in reason for x in
            (b'no account is ready',b'cookie',b'unauthorized',b'unauthenticated',b'sign in',b'expired')):
        raise WebFailure('web_auth_unavailable',retry=True)
    raise WebFailure('web_http_'+str(response.status),retry=response.status >= 500 or response.status==429)


def _chunks(response):
    if 'text/event-stream' not in response.getheader('Content-Type','').lower():
        raw = response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            raise WebFailure('web_response_too_large')
        yield json.loads(raw)['choices'][0]['message']
        return
    remaining = MAX_BYTES
    while remaining>0:
        line = response.readline(remaining+1)
        if not line:
            raise WebFailure('web_stream_interrupted')
        remaining -= len(line)
        if remaining<0:
            break
        if not line.startswith(b'data:'):
            continue
        data = line[5:].strip()
        if data == b'[DONE]':
            return
        chunk = json.loads(data)
        if 'error' in chunk:
            reason = str(chunk['error']).lower()
            if 'no account is ready' in reason or 'cookie' in reason or 'unauthorized' in reason:
                raise WebFailure('web_auth_unavailable',retry=True)
            raise WebFailure('web_stream_interrupted')
        if chunk.get('choices'):
            yield chunk['choices'][0]['delta']
    raise WebFailure('web_response_too_large')


class WebRouter:
    def __init__(self, settings):
        url = urlsplit(os.getenv('DESKTOP_ACP_WEB2API_URL',settings.get('url','http://127.0.0.1:18007')))
        if (url.scheme not in ('http','https') or url.hostname not in ('127.0.0.1','localhost','::1')
                or url.username is not None or url.query or url.fragment):
            raise ValueError('A local Web Bridge endpoint is required')
        self.url = url
        self.primary = os.getenv('DESKTOP_ACP_DRIVER',settings.get('name',WEB))
        fallback = os.getenv('DESKTOP_ACP_FALLBACK_DRIVER',settings.get('fallback',AX))
        if self.primary not in (WEB,AX) or fallback not in ('','off','none',None,AX):
            raise ValueError('Unsupported Bridge driver')
        self.fallback = fallback == AX
        self.default = os.getenv('DESKTOP_ACP_WEB2API_MODEL',settings.get('model','gemini-neon-task'))
        self.effort = os.getenv('DESKTOP_ACP_WEB2API_EFFORT',settings.get('effort'))
        if self.effort and self.effort not in LEVELS:
            raise ValueError('Unsupported Web effort')
        self._lock = threading.Lock()
        self._active = {}
        self._models = []
        self._expires = 0
        self._reason = None
        self._alert = None

    def _connection(self, timeout):
        cls = http.client.HTTPSConnection if self.url.scheme=='https' else http.client.HTTPConnection
        return cls(self.url.hostname,self.url.port,timeout=timeout)

    def _headers(self):
        headers = {'Content-Type':'application/json'}
        key = os.getenv('DESKTOP_ACP_WEB2API_API_KEY')
        if key:
            headers['Authorization'] = 'Bearer '+key
        return headers

    def _block(self, reason):
        # Never include upstream error bodies, prompts, URLs or headers in diagnostics.
        if self._reason != reason:
            logging.warning('[web2api_alert] reason=%s fallback=%s',reason,self.fallback)
        self._reason = reason
        self._models = []
        self._expires = time.monotonic()+10
        self._alert = dict(reason=reason,cookie_alert=reason=='web_auth_unavailable',time=int(time.time()))

    def health(self):
        with self._lock:
            return dict(driver=self.primary,fallback_driver=AX if self.primary==WEB and self.fallback else None,
                        last_fallback_alert=self._alert)

    def ready(self, native):
        models = self.models()
        use_ax = self.primary==AX or self.fallback and not models
        active = WEB if models else AX if use_ax and native['ready'] else None
        with self._lock:
            reason = self._reason
        return dict(native,ready=bool(active),active_driver=active,primary_driver=self.primary,
                    native_ready=native['ready'],fallback_active=self.primary==WEB and active==AX,
                    primary_block_reason=reason,cookie_alert=reason=='web_auth_unavailable',**self.health())

    def models(self):
        if self.primary!=WEB:
            return []
        with self._lock:
            if time.monotonic()<self._expires:
                return self._models
            conn = self._connection(1.5)
            try:
                conn.request('GET',self.url.path.rstrip('/')+'/v1/models',headers=self._headers())
                with conn.getresponse() as response:
                    _check_response(response)
                    data = json.loads(response.read(512*1024))['data']
                tasks = [m for m in data if isinstance(m,dict) and
                         re.fullmatch(r'gemini-[a-z0-9.-]+-task',str(m.get('id','')))]
                self._models = [dict(id=m['id'],object='model',owned_by=WEB,
                                     efforts=[v for v in (m.get('thinking_levels') or m.get('efforts') or []) if v in LEVELS])
                                for m in tasks if m.get('available_account_count',1)>0]
                if not self._models:
                    raise WebFailure('web_auth_unavailable' if tasks else 'web_no_task_models')
                self._reason = None
                self._expires = time.monotonic()+10
            except WebFailure as exc:
                self._block(exc.code)
            except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError):
                self._block('web_unreachable')
            finally:
                conn.close()
            return self._models

    def select(self, request):
        if not request.get('web_chat') or request.get('session_id') or any(p['type']!='text' for p in request['parts']):
            return None
        asked = normalize_model_name(request.get('model') or 'gemini-auto')
        if asked=='gemini-auto':
            asked = normalize_model_name(self.default.removesuffix('-task'))
        for row in self.models():
            if asked in (row['id'],row['id'].removesuffix('-task')):
                if request.get('effort') in (None,'auto',*row['efforts']):
                    return row
        return None

    def cancel(self, tid):
        with self._lock:
            sock = self._active.get(tid)
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def complete(self, tid, model, message, effort, notify, cancelled):
        body = dict(model=model,messages=[dict(role='user',content=message)],stream=True,user=tid)
        if effort and effort!='auto':
            body['reasoning_effort'] = effort
        conn = self._connection(3)
        output = {'content':[], 'reasoning_content':[]}
        emitted = False
        connected = False
        try:
            conn.connect()
            connected = True
            conn.sock.settimeout(180)
            with self._lock:
                self._active[tid] = conn.sock
            if cancelled():
                raise WebFailure('web_cancelled')
            conn.request('POST',self.url.path.rstrip('/')+'/v1/chat/completions',json.dumps(body).encode(),self._headers())
            with conn.getresponse() as response:
                _check_response(response)
                for chunk in _chunks(response):
                    for key, pieces in output.items():
                        value = chunk.get(key)
                        if isinstance(value,str) and value:
                            emitted = True
                            pieces.append(value)
                            if notify:
                                notify({key:value})
            if not ''.join(output['content']).strip():
                raise WebFailure('web_empty_response')
            return {key:''.join(parts) for key,parts in output.items()}
        except WebFailure as exc:
            if exc.retry:
                with self._lock:
                    self._block(exc.code)
            if emitted:
                raise WebFailure('web_stream_interrupted') from exc
            raise
        except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError,AttributeError,IndexError) as exc:
            # A timeout after writing the POST is ambiguous even before the first delta.
            if connected:
                raise WebFailure('web_stream_interrupted' if emitted else 'web_delivery_unknown') from exc
            with self._lock:
                self._block('web_unreachable')
            raise WebFailure('web_unreachable',retry=True) from exc
        finally:
            with self._lock:
                self._active.pop(tid,None)
            conn.close()
