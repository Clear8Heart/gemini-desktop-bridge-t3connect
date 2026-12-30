"""Loopback Task driver for unbound Chat Completions. No browser state is read."""
from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import json
import logging
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from api_scheduler import normalize_model_name
import model_identity
from web_errors import WebFailure

WEB = 'web2api_gemini'
EGO = 'ego_browser_gemini'
AX = 'macos_gemini'
MAX_BYTES = 8 * 1024 * 1024
LEVELS = ('minimal','low','medium','high','max')
MCP_PROTOCOL_VERSION = '2025-06-18'
MCP_MAX_TOOLS = 256
MCP_PARALLEL_TOOL_CALLS = 8
MCP_TOOL_RESULT_MAX_BYTES = 256 * 1024
MCP_CONTEXT_MAX_BYTES = 768 * 1024
UPSTREAM_MODELS = {
    'gemini-helium-task': 'gemini-4-hydrogen-thinking',
    'gemini-neon-task': 'gemini-4-neon-thinking',
    'gemini-carbon-task': 'gemini-4-argon-thinking',
}
TIER_TASK_NAMES = {'fast': 'helium', 'deep': 'neon', 'complex': 'carbon'}
DESKTOP_TO_TASK = {
    model_id: f'gemini-{TIER_TASK_NAMES[tier]}-task'
    for tier, (model_id, _label) in model_identity.TIERS.items()
}


def _backend_task_id(model):
    """Derive the public task tier from a backend model catalog row."""
    if not isinstance(model, dict):
        return None
    raw = ' '.join(str(model.get(key) or '') for key in ('id', 'display_name', 'label', 'description')).casefold()
    if raw.endswith('-task'):
        for tier, name in TIER_TASK_NAMES.items():
            if name in raw or tier in raw:
                return f'gemini-{name}-task'
    for tier, names in (("fast", ("helium", "hydrogen")),
                        ("deep", ("neon",)),
                        ("complex", ("carbon", "argon"))):
        if any(name in raw for name in names):
            return f'gemini-{TIER_TASK_NAMES[tier]}-task'
    return None


def _mcp_configs(force=False):
    """Load all persisted MCP endpoints, preserving Cloud and T3 Code separately."""
    enabled = os.getenv('DESKTOP_ACP_WEB_MCP_ENABLED', '').lower()
    if enabled in {'0', 'false', 'no', 'off'} or (not force and enabled not in {'1', 'true', 'yes', 'on'}):
        return []
    endpoint = os.getenv('DESKTOP_ACP_WEB_MCP_URL', '').strip()
    authorization = os.getenv('DESKTOP_ACP_WEB_MCP_AUTH', '').strip()
    candidates = []
    configured = os.getenv('DESKTOP_ACP_WEB_MCP_CONFIG', '').strip()
    if configured:
        candidates.append(configured)
    candidates += [
        os.path.expanduser('~/Library/Application Support/Gemini Desktop Bridge/cloud-mcp.json'),
        os.path.expanduser('~/Library/Application Support/Gemini Desktop Bridge/t3-acp-mcp.json'),
    ]
    configs = []
    if endpoint and authorization:
        candidates = []
        configs.append((endpoint, authorization))
    for path in candidates:
        try:
            with open(path, encoding='utf-8') as fh:
                saved = json.load(fh)
        except (OSError, ValueError, TypeError):
            continue
        saved_items = [saved] if isinstance(saved, dict) else []
        if path.endswith('t3-acp-mcp.json') and isinstance(saved, dict):
            current_thread = os.getenv('T3CODE_THREAD_ID', '').strip()
            sessions = saved.get('sessions') if isinstance(saved.get('sessions'), list) else []
            matching = [s for s in sessions if isinstance(s, dict) and str(s.get('thread_id') or '') == current_thread]
            saved_items = matching if current_thread else []
        for saved in saved_items:
            if not isinstance(saved, dict):
                continue
            endpoint = str(saved.get('endpoint') or '').strip()
            authorization = str(saved.get('authorization') or '').strip()
            parsed = urlsplit(endpoint)
            if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                    or parsed.username or parsed.password or not authorization.startswith('Bearer ')):
                continue
            pair = (endpoint, authorization)
            if pair not in configs:
                configs.append(pair)
    return configs


def _mcp_config(force=False):
    """Backward-compatible first MCP endpoint accessor."""
    configs = _mcp_configs(force=force)
    return configs[0] if configs else None


def _web_api_key():
    key = os.getenv('DESKTOP_ACP_WEB2API_API_KEY', '').strip()
    if key:
        return key
    path = Path.home() / 'Library/Application Support/Gemini Desktop Bridge/web2api-api-key'
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


class _MCPClient:
    def __init__(self, endpoint, authorization):
        self.url = urlsplit(endpoint)
        self.authorization = authorization
        self.session = None
        self._next_id = 0
        self._state_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._active_connection = None
        self._cancelled = threading.Event()

    def _connection(self, timeout=15):
        cls = http.client.HTTPSConnection if self.url.scheme == 'https' else http.client.HTTPConnection
        return cls(self.url.hostname, self.url.port, timeout=timeout)

    def _request(self, method, params=None, *, notification=False):
        with self._request_lock:
            if self._cancelled.is_set():
                raise WebFailure('web_cancelled')
            with self._state_lock:
                self._next_id += 1
                ident = self._next_id
                session = self.session
            body = {'jsonrpc': '2.0', 'method': method}
            if not notification:
                body['id'] = ident
            if params is not None:
                body['params'] = params
            headers = {
                'Authorization': self.authorization,
                'Content-Type': 'application/json',
                'Accept': 'application/json, text/event-stream',
                'MCP-Protocol-Version': MCP_PROTOCOL_VERSION,
            }
            if session:
                headers['Mcp-Session-Id'] = session
            path = self.url.path or '/mcp'
            if self.url.query:
                path += '?' + self.url.query
            conn = self._connection()
            with self._state_lock:
                self._active_connection = conn
            try:
                conn.request('POST', path, json.dumps(body).encode(), headers)
                response = conn.getresponse()
                raw = response.read(MAX_BYTES + 1)
                if self._cancelled.is_set():
                    raise WebFailure('web_cancelled')
                if response.status not in (200, 202):
                    raise WebFailure('web_mcp_http_' + str(response.status), retry=response.status >= 500)
                if len(raw) > MAX_BYTES:
                    raise WebFailure('web_mcp_response_too_large')
                if notification:
                    return None
                content_type = response.getheader('Content-Type', '').lower()
                if 'text/event-stream' in content_type:
                    messages = []
                    for line in raw.decode('utf-8', 'replace').splitlines():
                        if line.startswith('data:') and line[5:].strip():
                            messages.append(json.loads(line[5:].strip()))
                    result = messages[-1] if messages else {}
                else:
                    result = json.loads(raw or b'{}')
                if result.get('error'):
                    raise WebFailure('web_mcp_' + str(result['error'].get('code', 'error')))
                if not notification and result.get('id') != ident:
                    raise WebFailure('web_mcp_response_mismatch')
                with self._state_lock:
                    if not self.session:
                        self.session = response.getheader('Mcp-Session-Id')
                return result.get('result') or {}
            except WebFailure:
                raise
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError) as exc:
                if self._cancelled.is_set():
                    raise WebFailure('web_cancelled') from exc
                raise WebFailure('web_mcp_unreachable', retry=True) from exc
            finally:
                with self._state_lock:
                    if self._active_connection is conn:
                        self._active_connection = None
                with contextlib.suppress(OSError):
                    conn.close()

    def cancel(self):
        self._cancelled.set()
        with self._state_lock:
            conn = self._active_connection
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()

    def tools(self):
        self._request('initialize', {
            'protocolVersion': MCP_PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'gemini-desktop-bridge-web', 'version': '0.3'},
        })
        self._request('notifications/initialized', notification=True)
        result = self._request('tools/list')
        tools = result.get('tools') if isinstance(result, dict) else []
        return [tool for tool in tools if isinstance(tool, dict) and isinstance(tool.get('name'), str)][:MCP_MAX_TOOLS]

    def call(self, name, arguments):
        return self._request('tools/call', {'name': name, 'arguments': arguments or {}})

    def call_with_retry(self, name, arguments, retries=2):
        # tools/call may have executed remotely before a response was lost. Replaying
        # it is unsafe for writes, commands, deletes, and submissions.
        return self.call(name, arguments)


def _mcp_tools(client):
    tools = []
    for item in client.tools():
        schema = item.get('inputSchema') or {'type': 'object', 'properties': {}}
        if not isinstance(schema, dict):
            schema = {'type': 'object', 'properties': {}}
        tools.append({'type': 'function', 'function': {
            'name': item['name'][:128],
            'description': str(item.get('description') or '')[:4096],
            'parameters': schema,
        }})
    return tools


def _mcp_result(result):
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False, default=str)
    payload = result.get('structuredContent')
    if payload is None:
        payload = result.get('content', result)
    return json.dumps(payload, ensure_ascii=False, default=str)[:MCP_TOOL_RESULT_MAX_BYTES]


def _mcp_tools_from_clients(clients):
    """Merge tools from all configured MCP servers and fail closed on discovery errors."""
    tools, owners = [], {}
    for client in clients:
        try:
            client_tools = _mcp_tools(client)
        except WebFailure as exc:
            raise WebFailure('web_mcp_discovery_failed', retry=exc.retry) from exc
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise WebFailure('web_mcp_discovery_failed', retry=True) from exc
        for tool in client_tools:
            name = tool['function']['name']
            if name in owners:
                continue
            owners[name] = client
            tools.append(tool)
    return tools, owners


def _compact_mcp_messages(messages, max_bytes=MCP_CONTEXT_MAX_BYTES):
    """Keep MCP messages within a byte budget and always make finite progress."""
    compacted = [dict(item) for item in messages]
    max_bytes = max(1024, int(max_bytes))

    def size():
        return len(json.dumps(compacted, ensure_ascii=False, default=str).encode('utf-8'))

    for item in compacted:
        if item.get('role') != 'tool' or not isinstance(item.get('content'), str):
            continue
        raw = item['content'].encode('utf-8')
        if len(raw) > MCP_TOOL_RESULT_MAX_BYTES:
            item['content'] = raw[:MCP_TOOL_RESULT_MAX_BYTES].decode('utf-8', 'ignore') + \
                '\n[tool result truncated by Bridge]'

    while size() > max_bytes:
        candidates = [
            item for item in compacted
            if item.get('role') in {'tool', 'assistant'}
            and isinstance(item.get('content'), str)
            and item['content'] not in {'[older context compacted]', '[context truncated by Bridge]'}
        ]
        if not candidates:
            break
        candidate = max(candidates, key=lambda item: len(item['content'].encode('utf-8')))
        old = candidate['content'].encode('utf-8')
        overflow = size() - max_bytes
        keep = max(0, len(old) - overflow - 64)
        replacement = old[:keep].decode('utf-8', 'ignore') + '\n[older context compacted]'
        if len(replacement.encode('utf-8')) >= len(old):
            replacement = ''
        candidate['content'] = replacement

    while size() > max_bytes:
        candidates = [item for item in compacted if isinstance(item.get('content'), str)]
        if not candidates:
            break
        candidate = max(candidates, key=lambda item: len(item['content'].encode('utf-8')))
        old = candidate['content'].encode('utf-8')
        overflow = size() - max_bytes
        keep = max(0, len(old) - overflow - 32)
        replacement = old[:keep].decode('utf-8', 'ignore') + '\n[context truncated by Bridge]' if keep else ''
        if len(replacement.encode('utf-8')) >= len(old):
            replacement = ''
        if replacement == candidate['content']:
            break
        candidate['content'] = replacement
    return compacted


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
        browser_enabled = os.getenv('DESKTOP_ACP_EGO_BROWSER', '').lower() in {'1', 'true', 'yes', 'on'}
        self.primary = EGO if browser_enabled else os.getenv('DESKTOP_ACP_DRIVER',settings.get('name',WEB))
        fallback = os.getenv('DESKTOP_ACP_FALLBACK_DRIVER',settings.get('fallback',AX))
        if self.primary not in (WEB, EGO, AX) or fallback not in ('','off','none',None,AX):
            raise ValueError('Unsupported Bridge driver')
        self.fallback = fallback == AX and self.primary != EGO
        self.default = os.getenv('DESKTOP_ACP_WEB2API_MODEL',settings.get('model','gemini-neon-task'))
        self.effort = os.getenv('DESKTOP_ACP_WEB2API_EFFORT',settings.get('effort'))
        if self.effort and self.effort not in LEVELS:
            raise ValueError('Unsupported Web effort')
        self._lock = threading.Lock()
        self._active = {}
        self._active_mcp_clients = set()
        self._models = []
        self._expires = 0
        self._reason = None
        self._alert = None
        self._ego = None
        if self.primary == EGO:
            from ego_web import EgoBrowserDriver
            self._ego = EgoBrowserDriver()
        self._mcp_configs = _mcp_configs(force=bool(settings.get('mcp')))
        self._mcp_config = self._mcp_configs[0] if self._mcp_configs else None

    def _connection(self, timeout):
        cls = http.client.HTTPSConnection if self.url.scheme=='https' else http.client.HTTPConnection
        return cls(self.url.hostname,self.url.port,timeout=timeout)

    def _headers(self):
        headers = {'Content-Type':'application/json'}
        key = _web_api_key()
        if key:
            headers['Authorization'] = 'Bearer ' + key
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
            return dict(driver=self.primary,
                        fallback_driver=AX if self.primary in (WEB, EGO) and self.fallback else None,
                        last_fallback_alert=self._alert)

    def ready(self, native):
        models = self.models()
        if self.primary == EGO:
            use_ax = self.fallback and not models
            active = EGO if models else AX if use_ax and native['ready'] else None
        else:
            use_ax = self.primary==AX or self.fallback and not models
            active = WEB if models else AX if use_ax and native['ready'] else None
        with self._lock:
            reason = self._reason
        return dict(native,ready=bool(active),active_driver=active,primary_driver=self.primary,
                    native_ready=native['ready'],fallback_active=self.primary==WEB and active==AX,
                    primary_block_reason=reason,cookie_alert=reason=='web_auth_unavailable',**self.health())

    def models(self):
        if self.primary == EGO:
            if not self._ego or not self._ego.available():
                self._block('web_browser_unreachable')
                return []
            self._models = [
                {'id': task_id, 'wire_id': task_id, 'object': 'model',
                 'owned_by': EGO, 'efforts': ['minimal', 'low', 'medium', 'high', 'max']}
                for task_id in ('gemini-helium-task', 'gemini-neon-task', 'gemini-carbon-task')
            ]
            self._reason = None
            return self._models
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
                tasks = []
                for m in data:
                    if not isinstance(m, dict):
                        continue
                    task_id = _backend_task_id(m)
                    if not task_id:
                        continue
                    upstream_id = str(m.get('id') or '')
                    if m.get('available_account_count', 1) > 0:
                        tasks.append(dict(m, id=task_id, wire_id=upstream_id or task_id))
                preferred = {
                    task_id: UPSTREAM_MODELS.get(task_id, '')
                    for task_id in DESKTOP_TO_TASK.values()
                }
                chosen = {}
                for item in tasks:
                    task_id = item['id']
                    wire = item.get('wire_id', '')
                    score = (
                        100 if wire == preferred.get(task_id) else 0,
                        80 if wire.endswith('-thinking') else 0,
                        40 if any(token in wire for token in ('neon', 'hydrogen', 'argon', 'carbon')) else 0,
                        len(wire),
                    )
                    if task_id not in chosen or score > chosen[task_id][0]:
                        chosen[task_id] = (score, item)
                self._models = [dict(item, object='model', owned_by=WEB,
                                     efforts=['minimal', 'low', 'medium', 'high', 'max'])
                                for _, item in sorted(chosen.values(), key=lambda pair: pair[1]['id'])]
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

    def refresh_models(self):
        """Drop the short negative cache before an ACP recovery retry."""
        with self._lock:
            self._expires = 0
        return self.models()

    def availability_reason(self):
        with self._lock:
            return self._reason or ('web_no_task_models' if not self._models else None)

    def selection_reason(self, request):
        """Explain why a Web request cannot be selected."""
        if not request.get("web_chat") or request.get("session_id") or any(p["type"] != "text" for p in request["parts"]):
            return "request_ineligible"
        asked = normalize_model_name(request.get("model") or "gemini-auto")
        asked = DESKTOP_TO_TASK.get(asked, asked)
        model_seen = False
        effort = request.get("effort")
        for row in self.models():
            if asked not in (row["id"], row["id"].removesuffix("-task")):
                continue
            model_seen = True
            if effort in (None, "auto", *row["efforts"]):
                return None
        if not model_seen:
            return "web_model_unavailable"
        return "web_effort_unavailable"

    def select(self, request):
        if not request.get('web_chat') or request.get('session_id') or any(p['type']!='text' for p in request['parts']):
            return None
        asked = normalize_model_name(request.get('model') or 'gemini-auto')
        asked = DESKTOP_TO_TASK.get(asked, asked)
        if asked=='gemini-auto':
            asked = normalize_model_name(self.default.removesuffix('-task'))
        for row in self.models():
            if asked in (row['id'],row['id'].removesuffix('-task')):
                if request.get('effort') in (None,'auto',*row['efforts']):
                    return row
        return None

    def cancel(self, tid):
        with self._lock:
            clients = tuple(self._active_mcp_clients)
            sock = self._active.get(tid)
        for client in clients:
            client.cancel()
        if self.primary == EGO and self._ego:
            self._ego.cancel(tid)
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _complete_request(self, tid, body, notify, cancelled, deadline=None):
        conn = self._connection(3)
        output = {'content': [], 'reasoning_content': []}
        tool_calls = {}
        emitted = False
        connected = False
        try:
            conn.connect()
            connected = True
            remaining = 180
            if deadline is not None:
                remaining = max(0.1, min(remaining, deadline - time.monotonic()))
            conn.sock.settimeout(remaining)
            with self._lock:
                self._active[tid] = conn.sock
            if cancelled():
                raise WebFailure('web_cancelled')
            headers = self._headers()
            headers['Idempotency-Key'] = 'gemini-desktop-bridge-' + str(body.get('user') or tid) + '-' + str(len(body.get('messages') or []))
            conn.request('POST', self.url.path.rstrip('/')+'/v1/chat/completions',
                         json.dumps(body).encode(), headers)
            with conn.getresponse() as response:
                _check_response(response)
                for chunk in _chunks(response):
                    if not isinstance(chunk, dict):
                        continue
                    for key, pieces in output.items():
                        value = chunk.get(key)
                        if isinstance(value, str) and value:
                            emitted = True
                            pieces.append(value)
                            if notify:
                                notify({key: value})
                    for item in chunk.get('tool_calls') or []:
                        index = int(item.get('index', 0))
                        call = tool_calls.setdefault(index, {'id': '', 'type': 'function',
                                                              'function': {'name': '', 'arguments': ''}})
                        if item.get('id'):
                            call['id'] += str(item['id'])
                        fn = item.get('function') or {}
                        if fn.get('name'):
                            call['function']['name'] += str(fn['name'])
                        if fn.get('arguments'):
                            call['function']['arguments'] += str(fn['arguments'])
            return {
                **{key: ''.join(parts) for key, parts in output.items()},
                'tool_calls': [tool_calls[key] for key in sorted(tool_calls)],
            }
        except WebFailure as exc:
            if exc.retry:
                with self._lock:
                    self._block(exc.code)
            if emitted:
                raise WebFailure('web_stream_interrupted') from exc
            raise
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            if connected:
                raise WebFailure('web_stream_interrupted' if emitted else 'web_delivery_unknown') from exc
            with self._lock:
                self._block('web_unreachable')
            raise WebFailure('web_unreachable', retry=True) from exc
        finally:
            with self._lock:
                self._active.pop(tid, None)
            conn.close()

    def complete(self, tid, model, message, effort, notify, cancelled, wire_model=None):
        mcp_clients = []
        try:
            for config in self._mcp_configs:
                try:
                    mcp_clients.append(_MCPClient(*config))
                except (OSError, ValueError, TypeError):
                    raise WebFailure('web_mcp_discovery_failed', retry=True)
            if mcp_clients:
                with self._lock:
                    self._active_mcp_clients.update(mcp_clients)

            if self.primary == EGO:
                if mcp_clients:
                    tools, owners = _mcp_tools_from_clients(mcp_clients)
                    return self._ego.complete_with_mcp(
                        tid, model, message, effort, notify, cancelled, tools, owners,
                    )
                return self._ego.complete(tid, model, message, effort, notify, cancelled)

            messages = [dict(role='user', content=message)]
            tool_owners = {}
            tools = []
            deadline = None
            if mcp_clients:
                tools, tool_owners = _mcp_tools_from_clients(mcp_clients)
                deadline = time.monotonic() + max(
                    1.0, float(os.getenv('DESKTOP_ACP_WEB_MCP_TIMEOUT', '600')),
                )
            seen_calls = set()
            while True:
                if cancelled():
                    raise WebFailure('web_cancelled')
                if deadline is not None and time.monotonic() >= deadline:
                    raise WebFailure('web_mcp_tool_loop_timeout', retry=True)
                body = dict(
                    model=wire_model or UPSTREAM_MODELS.get(model, model),
                    messages=_compact_mcp_messages(
                        messages,
                        max_bytes=max(
                            16 * 1024,
                            MCP_CONTEXT_MAX_BYTES - len(json.dumps(tools, ensure_ascii=False).encode('utf-8')) - 64 * 1024,
                        ),
                    ),
                    stream=True,
                    user=tid,
                )
                if effort and effort != 'auto':
                    body['reasoning_effort'] = effort
                if tools:
                    body['tools'] = tools
                    body['tool_choice'] = 'auto'
                result = self._complete_request(tid, body, notify, cancelled, deadline)
                calls = result.get('tool_calls') or []
                if not calls:
                    if not result['content'].strip():
                        raise WebFailure('web_empty_response')
                    return {key: result[key] for key in ('content', 'reasoning_content')}
                if not tool_owners:
                    raise WebFailure('web_tool_call_without_mcp')
                assistant = {
                    'role': 'assistant',
                    'content': result['content'] or None,
                    'tool_calls': calls,
                }
                messages.append(assistant)
                pending_calls = []
                for call in calls:
                    try:
                        arguments = json.loads(call['function'].get('arguments') or '{}')
                    except (TypeError, ValueError) as exc:
                        raise WebFailure('web_mcp_invalid_arguments') from exc
                    call_key = json.dumps({
                        'name': call['function'].get('name'),
                        'arguments': arguments,
                    }, ensure_ascii=False, sort_keys=True, default=str)
                    owner = tool_owners.get(call['function']['name'])
                    if owner is None:
                        raise WebFailure('web_mcp_unknown_tool')
                    if call_key in seen_calls:
                        target = {
                            'isError': True,
                            'content': [{
                                'type': 'text',
                                'text': 'Repeated identical tool call detected. Use the existing result and continue with a different action.',
                            }],
                        }
                    else:
                        seen_calls.add(call_key)
                        target = (owner, arguments)
                    pending_calls.append((call, target))
                executable = [
                    (call, target) for call, target in pending_calls
                    if isinstance(target, tuple)
                ]
                results = {}
                if executable:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(MCP_PARALLEL_TOOL_CALLS, len(executable)),
                        thread_name_prefix='gemini-mcp',
                    ) as executor:
                        futures = {
                            executor.submit(owner.call_with_retry, call['function']['name'], arguments): call
                            for call, (owner, arguments) in executable
                        }
                        for future in concurrent.futures.as_completed(futures):
                            if cancelled():
                                raise WebFailure('web_cancelled')
                            results[id(futures[future])] = future.result()
                for call, target in pending_calls:
                    tool_result = target if isinstance(target, dict) else results[id(call)]
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': call.get('id') or f'web-mcp-{len(messages)}',
                        'name': call['function']['name'],
                        'content': _mcp_result(tool_result),
                    })
        finally:
            if mcp_clients:
                with self._lock:
                    self._active_mcp_clients.difference_update(mcp_clients)
