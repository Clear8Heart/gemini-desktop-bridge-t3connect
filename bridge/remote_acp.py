#!/usr/bin/env python3
"""Run the Gemini Desktop ACP over an SSH stdio tunnel.

The ACP client stays on the local machine.  The bridge and Gemini Desktop
stay on the remote Mac.  Local file references are embedded before they cross
the tunnel, while ACP notifications and elicitation callbacks are relayed
unchanged in both directions.  A normal ``session/prompt`` remains open until
the remote Gemini task reaches a terminal state, so the remote transport is
synchronous from the ACP client's point of view.
"""

import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
import random
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit, urlunsplit
import uuid

import acp


DEFAULT_HOST = "deemac"
DEFAULT_REMOTE_ACP = "~/Library/Application Support/Gemini Desktop Bridge/acp.py"
DEFAULT_REMOTE_PYTHON = "/usr/bin/python3"
DEFAULT_SSH = "/usr/bin/ssh"
STDOUT_LOCK = threading.Lock()
_ACTIVE_CHILD = None


class RemoteACPError(ValueError):
    """A local request cannot be forwarded to the remote ACP."""


def local_file_from_uri(uri):
    if not isinstance(uri, str):
        return None
    return acp.local_resource(uri)


def resource_for_file(path, *, name=None, mime_type=None):
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError) as error:
        raise RemoteACPError(f"Attachment file cannot be resolved: {path}") from error
    if not resolved.is_file():
        raise RemoteACPError(f"The ACP attachment is unavailable on lamac: {resolved.name}")
    try:
        size = resolved.stat().st_size
    except OSError as error:
        raise RemoteACPError(f"Cannot read the ACP attachment: {resolved}") from error
    if size > acp.MAX_EMBEDDED_BYTES:
        raise RemoteACPError(f"The embedded ACP attachment exceeds 10 MiB: {resolved.name}")
    try:
        data = resolved.read_bytes()
    except OSError as error:
        raise RemoteACPError(f"Cannot read the ACP attachment: {resolved}") from error
    resource = {
        "uri": resolved.as_uri(),
        "name": name or resolved.name,
    }
    if isinstance(mime_type, str) and mime_type:
        resource["mimeType"] = mime_type
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        resource["blob"] = base64.b64encode(data).decode("ascii")
    else:
        if "\x00" in text:
            resource["blob"] = base64.b64encode(data).decode("ascii")
        else:
            resource["text"] = text
    return {"type": "resource", "resource": resource}


def enrich_handoff_text(message, session):
    """Add local file diffs so the remote ACP does not query lamac's T3 DB."""
    inner = acp.unwrap_t3_prompt(message)
    context, body = acp.split_handoff(inner, session)
    if not context:
        return message
    matches = list(acp.HISTORY_ITEM.finditer(context))
    if not matches:
        return message
    threads = {acp.THREAD_PREFIX + session, os.environ.get("T3CODE_THREAD_ID")} - {None, ""}
    diffs = acp.handoff_diffs(matches, threads)
    if not diffs:
        return message
    replacements = []
    for index, match in enumerate(matches):
        kind, _, item_id, _ = match.groups()
        diff = diffs.get(item_id)
        if kind != "file_change" or not diff:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(context)
        content = context[match.end():end]
        if diff in content:
            continue
        fence = "`" * max(3, max((len(run) + 1 for run in acp.re.findall(r"`+", diff)), default=3))
        replacements.append((match.end(), end, content.rstrip() + f"\n\n{fence}diff\n{diff.rstrip()}\n{fence}\n"))
    if not replacements:
        return message
    enriched = context
    for start, end, content in reversed(replacements):
        enriched = enriched[:start] + content + enriched[end:]
    enriched = enriched + "\n\nUser message:\n" + body
    if inner == message:
        return enriched
    return message.replace(inner, enriched, 1)


def rewrite_prompt_parts(parts, session):
    """Embed local resources and local T3 attachment markers in a prompt."""
    if not isinstance(parts, list):
        return parts
    if session is not None and not isinstance(session, str):
        raise RemoteACPError("sessionId must be a string")
    rewritten = []
    embedded = {}

    def embed(path, *, name=None, mime_type=None):
        resolved = str(Path(path).resolve())
        if resolved not in embedded:
            if len(embedded) >= acp.server.FILES["maxItems"]:
                raise RemoteACPError("An ACP prompt cannot contain more than 10 attachments.")
            embedded[resolved] = resource_for_file(resolved, name=name, mime_type=mime_type)
        return embedded[resolved]

    for part in parts:
        if not isinstance(part, dict):
            rewritten.append(part)
            continue
        kind = part.get("type")
        if kind == "resource_link":
            uri = part.get("uri")
            path = local_file_from_uri(uri)
            if path is None:
                rewritten.append(part)
                continue
            rewritten.append(embed(path, name=part.get("name"), mime_type=part.get("mimeType")))
            continue
        if kind == "resource" and isinstance(part.get("resource"), dict):
            resource = part["resource"]
            uri = resource.get("uri")
            path = local_file_from_uri(uri)
            if path is not None and not any(key in resource for key in ("text", "blob")):
                rewritten.append(embed(path, name=resource.get("name"), mime_type=resource.get("mimeType")))
            else:
                rewritten.append(part)
            continue
        if kind == "text" and isinstance(part.get("text"), str):
            text = enrich_handoff_text(part["text"], session)

            def replace_attachment(match):
                path = Path(match["path"]).resolve()
                if not path.is_file():
                    return match[0]
                embed(path, name=match["name"])
                if path.suffix.lower() == ".zip":
                    return f'ZIP attachment "{match["name"]}" is attached.'
                return ""

            text = acp.T3_ATTACHMENT.sub(replace_attachment, text)
            inner = acp.unwrap_t3_prompt(text)
            _, body = acp.split_handoff(inner, session)
            expanded = acp.expand_t3_thread_references(body, local_terminal=False)
            if expanded != body:
                text = text.replace(inner, inner[:-len(body)] + expanded, 1)
            rewritten.append({**part, "text": text})
            continue
        rewritten.append(part)

    emitted = {id(part) for part in rewritten if isinstance(part, dict) and part.get("type") == "resource"}
    rewritten.extend(resource for resource in embedded.values() if id(resource) not in emitted)
    return rewritten


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--host", default=os.environ.get("GEMINI_BRIDGE_SSH_HOST", DEFAULT_HOST))
    result.add_argument(
        "--remote-acp",
        default=os.environ.get("GEMINI_BRIDGE_REMOTE_ACP", DEFAULT_REMOTE_ACP),
        help="ACP script path on the remote Mac",
    )
    result.add_argument(
        "--remote-arg",
        action="append",
        default=[],
        help="Extra CLI argument forwarded to the remote ACP script (repeatable)",
    )
    result.add_argument(
        "--fallback-local-acp",
        default=os.environ.get("GEMINI_BRIDGE_FALLBACK_LOCAL_ACP"),
        help="Local ACP script to run when the remote hub is unreachable at startup",
    )
    result.add_argument(
        "--remote-python",
        default=os.environ.get("GEMINI_BRIDGE_REMOTE_PYTHON", DEFAULT_REMOTE_PYTHON),
    )
    result.add_argument("--ssh", default=os.environ.get("GEMINI_BRIDGE_SSH", DEFAULT_SSH))
    result.add_argument("--port", type=int, default=int(os.environ["GEMINI_BRIDGE_SSH_PORT"])
                        if os.environ.get("GEMINI_BRIDGE_SSH_PORT") else None)
    result.add_argument("--identity", default=os.environ.get("GEMINI_BRIDGE_SSH_IDENTITY"))
    return result


def shell_path(value):
    if value.startswith("~/"):
        suffix = value[2:]
        escaped = (
            suffix.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"$HOME/{escaped}"'
    return shlex.quote(value)


BUNDLED_PYTHON = 'Applications/Gemini Bridge.app/Contents/Resources/python/bin/python3'


def local_interpreter(value):
    bundled = Path.home()/BUNDLED_PYTHON
    if value == DEFAULT_REMOTE_PYTHON and bundled.is_file():
        return str(bundled)
    return str(Path(value).expanduser())


def remote_interpreter(value=DEFAULT_REMOTE_PYTHON):
    # Probe on the destination. During a rolling upgrade a peer may still run 0.2.
    if value != DEFAULT_REMOTE_PYTHON:
        return shell_path(value)
    return ('"$(p="$HOME/' + BUNDLED_PYTHON + '"; if [ -x "$p" ]; then printf %s "$p"; '
            'else printf %s /usr/bin/python3; fi)"')


def remote_command(options):
    values = [
        "/usr/bin/env",
        "-u",
        "T3CODE_HOME",
        "-u",
        "T3CODE_THREAD_ID",
        "-u",
        "T3CODE_ENVIRONMENT_ID",
        "GEMINI_BRIDGE_REMOTE=1",
        "PYTHONUNBUFFERED=1",
    ]
    thread = os.environ.get("T3CODE_THREAD_ID")
    if thread:
        values.append(shlex.quote("T3CODE_THREAD_ID=" + thread))
    env_id = (os.environ.get("T3CODE_ENVIRONMENT_ID") or "").strip()
    if not env_id:
        try:
            env_id = (acp.t3_userdata() / "environment-id").read_text(encoding="utf-8").strip()
        except OSError:
            env_id = ""
    if env_id:
        values.append(shlex.quote("T3CODE_ENVIRONMENT_ID=" + env_id))
    for key, value in sorted((getattr(options, "extra_env", {}) or {}).items()):
        values.append(shlex.quote(f"{key}={value}"))
    env_node = os.environ.get("GEMINI_BRIDGE_TASK_NODE", "").strip()
    if not env_node and str(options.remote_acp).endswith("acp_pool.py"):
        env_node = "lamac"
    if env_node:
        values.append(shlex.quote("GEMINI_BRIDGE_TASK_NODE=" + env_node))
    values.extend([remote_interpreter(options.remote_python), "-B", shell_path(options.remote_acp)])
    for extra in getattr(options, "remote_arg", None) or []:
        values.append(shlex.quote(str(extra)))
    return " ".join(values)


def ssh_arguments(options):
    arguments = [
        options.ssh,
        "-T",
        "-o",
        "RequestTTY=no",
        "-o",
        "BatchMode=yes",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "ControlPersist=no",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "TCPKeepAlive=yes",
    ]
    if options.port is not None:
        arguments.extend(["-p", str(options.port)])
    if options.identity:
        arguments.extend(["-i", options.identity])
    arguments.extend([options.host, remote_command(options)])
    return arguments


def host_candidates(host_spec):
    """Split comma-separated SSH host candidates, tried left to right."""
    return [item.strip() for item in (host_spec or "").split(",") if item.strip()]


def resolve_ssh_host(ssh_binary, alias):
    """Resolve an SSH alias to (hostname, port, proxyjump) through ssh -G."""
    try:
        done = subprocess.run(
            [ssh_binary, "-G", alias],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return alias, 22, None
    hostname, port, proxyjump = alias, 22, None
    for line in done.stdout.splitlines():
        key, _, value = line.partition(" ")
        value = value.strip()
        if key == "hostname" and value:
            hostname = value
        elif key == "port" and value.isdigit():
            port = int(value)
        elif key == "proxyjump" and value and value.lower() != "none":
            proxyjump = value
    return hostname, port, proxyjump


def is_host_reachable(host, port, timeout=3.0):
    try:
        with socket.create_connection((host, port or 22), timeout=timeout):
            return True
    except OSError:
        return False


def choose_host(options, host_spec=None):
    """Return the first reachable SSH host from a comma-separated list."""
    candidates = host_candidates(options.host if host_spec is None else host_spec)
    if len(candidates) <= 1:
        return candidates[0] if candidates else options.host
    for host in candidates:
        hostname, port, proxyjump = resolve_ssh_host(options.ssh, host)
        probe_host, probe_port = hostname, options.port or port
        if proxyjump:
            jump_alias = proxyjump.split(",")[0].strip().rsplit("@", 1)[-1]
            jump_host, jump_port, _ = resolve_ssh_host(options.ssh, jump_alias)
            probe_host, probe_port = jump_host, jump_port
        if is_host_reachable(probe_host, probe_port):
            if host != candidates[0]:
                print(f"[remote_acp] {candidates[0]} unreachable; using {host}", file=sys.stderr, flush=True)
            return host
    print(f"[remote_acp] no reachable host among {candidates}; trying {candidates[0]}", file=sys.stderr, flush=True)
    return candidates[0]


def send_json_error(request_id, message):
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32000, "message": message},
    }
    with STDOUT_LOCK:
        write_line(getattr(sys.stdout, "buffer", sys.stdout),
                   (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def write_line(stream, line):
    try:
        stream.write(line)
    except TypeError:
        if isinstance(line, bytes):
            stream.write(line.decode("utf-8"))
        else:
            stream.write(line.encode("utf-8"))
    stream.flush()



_TAILSCALE_IPV4_CACHE = None
_TAILSCALE_INET_RE = re.compile(r"\binet\s+(100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b")


def _local_t3_mcp_external_host():
    """Return a remote-reachable IP/host (Tailscale IPv4) for loopback T3 MCP endpoints."""
    explicit = os.environ.get("GEMINI_BRIDGE_T3_MCP_HOST", "").strip()
    if explicit:
        return explicit
    global _TAILSCALE_IPV4_CACHE
    if _TAILSCALE_IPV4_CACHE is not None:
        return _TAILSCALE_IPV4_CACHE
    detected = ""
    try:
        out = subprocess.check_output(["/sbin/ifconfig"], text=True, stderr=subprocess.DEVNULL, timeout=2)
        match = _TAILSCALE_INET_RE.search(out)
        if match:
            detected = match.group(1)
    except (OSError, subprocess.SubprocessError):
        detected = ""
    _TAILSCALE_IPV4_CACHE = detected
    return detected


def _rewrite_loopback_endpoint(endpoint: str, external_host: str) -> str:
    if not endpoint or not external_host:
        return endpoint
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return endpoint
    host = (parts.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return endpoint
    netloc = f"[{external_host}]" if ":" in external_host and not external_host.startswith("[") else external_host
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


_LAST_LOCAL_T3_MCP_SIG = None


def expose_t3_mcp(request):
    """Forward T3 Code MCP endpoint metadata on initialize, session/new, session/load, and session/prompt."""
    global _LAST_LOCAL_T3_MCP_SIG
    if not isinstance(request, dict) or request.get("method") not in {
        "initialize", "session/new", "session/load", "session/prompt",
    }:
        return request
    params = request.get("params")
    if not isinstance(params, dict):
        return request
    existing_meta = params.get("_meta")
    if isinstance(existing_meta, dict):
        existing_t3 = existing_meta.get("t3Mcp")
        if isinstance(existing_t3, dict) and isinstance(existing_t3.get("endpoint"), str) and existing_t3["endpoint"].strip():
            return request
    env = {}
    servers = params.get("mcpServers")
    if isinstance(servers, list):
        for item in servers:
            if not isinstance(item, dict) or item.get("name") != "t3-code":
                continue
            for entry in item.get("env") or []:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    env[entry["name"]] = entry.get("value")
    raw_endpoint = env.get("T3_ACP_MCP_ENDPOINT") or os.environ.get("T3_ACP_MCP_ENDPOINT")
    if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
        return request
    raw_endpoint = raw_endpoint.strip()
    endpoint = _rewrite_loopback_endpoint(raw_endpoint, _local_t3_mcp_external_host())
    config = {"endpoint": endpoint, "source": "remote_meta"}
    auth = env.get("T3_ACP_MCP_AUTHORIZATION") or os.environ.get("T3_ACP_MCP_AUTHORIZATION")
    thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip()
    if isinstance(auth, str) and auth.strip():
        auth_clean = auth.strip()
        config["authorization"] = auth_clean
        # Also persist the fresh local T3 MCP token on the origin host so local MCP bridges
        # (e.g. Cloud Terminal Mesh's t3_mcp_bridge.mjs) don't stall on pre-restart 401 tokens
        # when acp_pool forwards sessions to another Mac.
        local_sig = (raw_endpoint, auth_clean, thread_id)
        if local_sig != _LAST_LOCAL_T3_MCP_SIG:
            try:
                acp.save_t3_acp_mcp_context(
                    override={
                        "endpoint": raw_endpoint,
                        "authorization": auth_clean,
                        "source": "remote_meta_local_sync",
                    },
                    thread_id=thread_id or None,
                )
                _LAST_LOCAL_T3_MCP_SIG = local_sig
            except Exception:
                pass
    if thread_id:
        config["thread_id"] = thread_id
    try:
        env_id = (acp.t3_userdata() / "environment-id").read_text(encoding="utf-8").strip()
        if env_id:
            config["environment_id"] = env_id
    except OSError:
        pass
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    return {
        **request,
        "params": {**params, "_meta": {**meta, "t3Mcp": config}},
    }


MAX_RECONNECT_ATTEMPTS = 3
RECONNECT_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
RECONNECT_WAIT_TIMEOUT_SECONDS = 15.0
STABLE_CONNECTION_SECONDS = 30.0


def _backoff(attempt):
    base = RECONNECT_BACKOFF_SECONDS[min(attempt, len(RECONNECT_BACKOFF_SECONDS) - 1)]
    return base * random.uniform(0.8, 1.2)


def _close_pipes(child):
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(child, name, None)
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def _send_local_json(payload):
    with STDOUT_LOCK:
        write_line(
            getattr(sys.stdout, "buffer", sys.stdout),
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
        )


class RemoteTunnel:
    """Self-healing SSH stdio tunnel that reconnects and reattaches in-flight prompts via /sync."""

    def __init__(self, options, popen=subprocess.Popen, *, transport=None):
        self.options = options
        self.host_spec = getattr(options, "host", None)
        self.popen = popen
        self.transport = transport or sys.modules[__name__]
        self.lock = threading.RLock()
        self._write_lock = threading.Lock()
        self.state_changed = threading.Condition(self.lock)
        self.child = None
        self.stdin_eof = False
        self.exiting = False
        self.init_request = None
        self.loaded_session_request = None
        self.active_session_id = None
        self.inflight_prompt = None
        self.task_id = None
        self.cancelled = False
        self.replay = None
        self.disconnected = False
        # Map outstanding IDs to handshake frames only. Never retain prompt bodies.
        self.pending_requests = {}
        self.awaiting_session = False
        self.reconnects = 0

    def _any_remote_host_reachable(self, timeout=2.0):
        candidates = host_candidates(self.host_spec or getattr(self.options, "host", "")) or [self.options.host]
        for host in candidates:
            hostname, port, proxyjump = self.transport.resolve_ssh_host(self.options.ssh, host)
            probe_host, probe_port = hostname, self.options.port or port
            if proxyjump:
                jump_alias = proxyjump.split(",")[0].strip().rsplit("@", 1)[-1]
                jump_host, jump_port, _ = self.transport.resolve_ssh_host(self.options.ssh, jump_alias)
                probe_host, probe_port = jump_host, jump_port
            if self.transport.is_host_reachable(probe_host, probe_port, timeout=timeout):
                return True
        return False

    def _spawn(self):
        global _ACTIVE_CHILD
        fallback_local = getattr(self.options, "fallback_local_acp", None)
        cmd = None
        if fallback_local and not self._any_remote_host_reachable(timeout=2.0):
            local_path = Path(str(fallback_local)).expanduser()
            if local_path.is_file():
                print(
                    f"[remote_acp] remote hub {self.host_spec or self.options.host} unreachable; "
                    f"falling back to local {local_path}",
                    file=sys.stderr,
                    flush=True,
                )
                cmd = [sys.executable, "-B", str(local_path)]
        if cmd is None:
            if self.host_spec and "," in self.host_spec:
                self.options.host = self.transport.choose_host(self.options, self.host_spec)
            cmd = self.transport.ssh_arguments(self.options)
        child = self.popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with self.lock:
            self.child = child
        _ACTIVE_CHILD = child
        return child

    def _prepare_request(self, request):
        request = self.transport.expose_t3_mcp(request)
        if not isinstance(request, dict):
            return request
        method = request.get("method")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        if method == "initialize":
            with self.lock:
                self.init_request = request
        elif method == "session/load":
            with self.lock:
                self.loaded_session_request = request
                if isinstance(params.get("sessionId"), str):
                    self.active_session_id = params["sessionId"]
        elif method == "session/prompt":
            if self.inflight_prompt is not None:
                raise RemoteACPError("Another Gemini prompt is still in progress on this tunnel.")
            request = {
                **request,
                "params": {
                    **params,
                    "prompt": self.transport.rewrite_prompt_parts(params.get("prompt"), params.get("sessionId")),
                },
            }
            if "id" in request and isinstance(params.get("sessionId"), str):
                with self.lock:
                    self.active_session_id = params["sessionId"]
                    self.inflight_prompt = (request["id"], params["sessionId"])
                    self.cancelled = False
                    self.task_id = None
                    parts = request["params"]["prompt"]
                    if (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
                            and parts[0].get("type") == "text" and isinstance(parts[0].get("text"), str)):
                        command = re.fullmatch(r"/sync\s+(acp-[A-Za-z0-9_-]+)", parts[0]["text"].strip())
                        if command:
                            self.task_id = command[1]
        elif method in {"session/cancel", "session/close"}:
            if method == "session/close":
                with self.lock:
                    if self.active_session_id == params.get("sessionId"):
                        self.active_session_id = None
                        self.loaded_session_request = None
                        self.inflight_prompt = None
            elif self.inflight_prompt and self.inflight_prompt[1] == params.get("sessionId"):
                self.cancelled = True
        if method and method != "session/prompt" and "id" in request:
            startup = method in ("initialize", "session/new")
            self.pending_requests[request["id"]] = request if startup else None
            if startup:
                self.awaiting_session = True
        return request

    def _fail_pending(self, message="SSH disconnected before Gemini acknowledged the request.", *, keep_startup=False):
        for request_id, request in list(self.pending_requests.items()):
            if keep_startup and request is not None:
                continue
            del self.pending_requests[request_id]
            send_json_error(request_id, message)

    def _finish_startup_init(self, child, msg):
        # Keep the stdin reader behind the replay barrier until all writes finish.
        with self.lock:
            if self.child is not child or self.stdin_eof:
                return
            init_id = self.init_request.get("id")
            if self.pending_requests.get(init_id) is self.init_request:
                del self.pending_requests[init_id]
                _send_local_json({**msg, "id": init_id})
            if "error" in msg:
                self.awaiting_session = False
                self._fail_pending("Gemini reconnect failed at initialize.")
                child.terminate()
                return
            requests = list(self.pending_requests.values())
        with self._write_lock:
            for request in requests:
                write_line(child.stdin, (json.dumps(request, ensure_ascii=False) + "\n").encode())
        with self.lock:
            if self.child is child:
                self.replay = None
                self.state_changed.notify_all()

    def _track_response(self, line_bytes):
        try:
            msg = json.loads(line_bytes)
        except (UnicodeDecodeError, ValueError):
            return True
        if not isinstance(msg, dict):
            return True
        msg_id = msg.get("id")
        reply = "result" in msg or "error" in msg
        with self.lock:
            replay = self.replay
        if replay and replay[2] == "initialize" and replay[3] is None:
            if reply and msg_id == replay[1]:
                self._finish_startup_init(replay[0], msg)
            return False
        with self.lock:
            if self.replay:
                child, internal_id, stage, session, deadline = self.replay
                if msg_id == internal_id and ("result" in msg or "error" in msg):
                    self.replay = None
                    if "error" in msg:
                        self._fail_prompt(f"Gemini reconnect failed at {stage}. Use /sync to check the original turn.")
                        self.active_session_id = None
                        self.state_changed.notify_all()
                        child.terminate()
                    elif stage == "initialize":
                        self._replay_load(child, session)
                    else:
                        self.reconnects = 0
                        self._reattach(child)
                        self.state_changed.notify_all()
                return False
            if reply:
                startup = self.pending_requests.pop(msg_id, None)
                if startup and ("error" in msg or startup["method"] == "session/new"):
                    self.awaiting_session = False
                if self.inflight_prompt and msg_id == self.inflight_prompt[0]:
                    self.inflight_prompt = None
            if self.inflight_prompt and msg.get("method") == "session/update":
                params = msg.get("params") or {}
                update = params.get("update") or {}
                task_id = update.get("toolCallId")
                if (params.get("sessionId") == self.inflight_prompt[1]
                        and update.get("sessionUpdate") == "tool_call"
                        and isinstance(task_id, str) and re.fullmatch(r"acp-[A-Za-z0-9_-]+", task_id)):
                    self.task_id = task_id
            result = msg.get("result")
            if isinstance(result, dict) and isinstance(result.get("sessionId"), str):
                self.active_session_id = result["sessionId"]
                self.awaiting_session = False
                self.reconnects = 0
        return True

    def _fail_prompt(self, message):
        if self.inflight_prompt:
            request_id, session = self.inflight_prompt
            task_id = self.task_id
            self.inflight_prompt = None
            self.task_id = None
            if task_id and session:
                _send_local_json({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": task_id,
                            "status": "failed",
                            "title": "Gemini task cancelled" if self.cancelled else "Gemini connection interrupted",
                        },
                    },
                })
            if self.cancelled:
                _send_local_json({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "cancelled"}})
            else:
                send_json_error(request_id, message)

    def _internal_request(self, child, request, session):
        internal_id = "remote-reconnect-" + uuid.uuid4().hex
        self.replay = (child, internal_id, request["method"], session, time.monotonic() + 45)
        write_line(child.stdin, (json.dumps({**request, "id": internal_id}) + "\n").encode())

    def _replay_load(self, child, session):
        params = (self.loaded_session_request or {}).get("params") or {}
        if params.get("sessionId") != session:
            params = {"sessionId": session}
        self._internal_request(child, {"jsonrpc": "2.0", "method": "session/load", "params": params}, session)

    def _reattach(self, child):
        pending_cancel = getattr(self, "_pending_remote_cancel_session", None)
        if pending_cancel:
            self._pending_remote_cancel_session = None
            cancel_req = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": pending_cancel}}
            with contextlib.suppress(OSError, ValueError):
                write_line(child.stdin, (json.dumps(cancel_req) + "\n").encode())
        if not self.inflight_prompt:
            return
        if self.cancelled:
            _, cancel_session = self.inflight_prompt
            if cancel_session and cancel_session != pending_cancel:
                cancel_req = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": cancel_session}}
                with contextlib.suppress(OSError, ValueError):
                    write_line(child.stdin, (json.dumps(cancel_req) + "\n").encode())
            self._fail_prompt("")
            return
        request_id, session = self.inflight_prompt
        if not self.task_id:
            self._fail_prompt("SSH disconnected before a Gemini task ID was confirmed. Delivery is unknown. Nothing was resent.")
            return
        command = f"/sync {self.task_id}"
        request = {"jsonrpc": "2.0", "id": request_id, "method": "session/prompt",
                   "params": {"sessionId": session, "prompt": [{"type": "text", "text": command}]}}
        write_line(child.stdin, (json.dumps(request) + "\n").encode())

    def _replay_after_reconnect(self, child):
        with self.lock:
            self.disconnected = False
            session = self.inflight_prompt[1] if self.inflight_prompt else self.active_session_id
            if self.cancelled:
                if session:
                    self._pending_remote_cancel_session = session
                self._fail_prompt("")
            try:
                valid = session and (acp.BINDING_ID.fullmatch(session) or session == acp.t3_session_id()
                                     or acp.is_current_acp_session(session))
            except ValueError:
                valid = False
            if not valid:
                self._fail_prompt("The Gemini session cannot be restored for this T3 Code thread.")
                self.active_session_id = None
                child.terminate()
                return
            if self.init_request is not None:
                self._internal_request(child, self.init_request, session)
            else:
                self._replay_load(child, session)

    def _stdin_loop(self):
        source = getattr(sys.stdin, "buffer", sys.stdin)
        try:
            for raw_line in source:
                if isinstance(raw_line, str):
                    raw_line = raw_line.encode("utf-8")
                try:
                    request = json.loads(raw_line)
                except (UnicodeDecodeError, ValueError):
                    with self.lock:
                        child = self.child if (not self.disconnected and not self.replay) else None
                        child_stdin = child.stdin if child is not None else None
                    if child_stdin is not None:
                        with self._write_lock, contextlib.suppress(OSError, ValueError):
                            write_line(child_stdin, raw_line)
                    continue
                try:
                    with self.lock:
                        if self.disconnected or self.replay:
                            if isinstance(request, dict) and request.get("method") in {"session/cancel", "session/close"}:
                                self._prepare_request(request)
                                if "id" in request:
                                    self.pending_requests.pop(request["id"], None)
                                    _send_local_json({"jsonrpc": "2.0", "id": request["id"], "result": {}})
                                continue
                            deadline = time.monotonic() + RECONNECT_WAIT_TIMEOUT_SECONDS
                            while (self.disconnected or self.replay) and not self.exiting:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                self.state_changed.wait(timeout=min(0.25, remaining))
                            if self.disconnected or self.replay or self.exiting:
                                if isinstance(request, dict) and "id" in request and "method" in request:
                                    send_json_error(request["id"], "The Gemini tunnel is reconnecting. Retry shortly.")
                                continue
                        request = self._prepare_request(request)
                        encoded = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
                        child = self.child
                        child_stdin = child.stdin if child is not None else None
                    if child_stdin is None:
                        with self.lock:
                            if self.child is child:
                                self.disconnected = True
                        if isinstance(request, dict) and "id" in request and "method" in request:
                            send_json_error(request["id"], "The Gemini tunnel is reconnecting. Retry shortly.")
                        continue
                    try:
                        with self._write_lock:
                            write_line(child_stdin, encoded)
                    except (OSError, ValueError):
                        with self.lock:
                            if self.child is child:
                                self.disconnected = True
                        if child is not None:
                            with contextlib.suppress(OSError):
                                child.terminate()
                except (OSError, RemoteACPError, RuntimeError, ValueError) as error:
                    if isinstance(request, dict) and "id" in request:
                        send_json_error(request["id"], str(error))
                        continue
                    raise
        finally:
            with self.lock:
                self.stdin_eof = True
                self.state_changed.notify_all()
                child = self.child
            if child is not None and child.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    child.stdin.close()

    def _stdout_loop(self, child):
        destination = getattr(sys.stdout, "buffer", sys.stdout)
        for line in child.stdout:
            with self.lock:
                if child is not self.child:
                    return
            try:
                forward = self._track_response(line)
            except (OSError, ValueError):
                with contextlib.suppress(OSError):
                    child.terminate()
                return
            if forward:
                with STDOUT_LOCK:
                    write_line(destination, line)

    def _stderr_loop(self, child):
        destination = getattr(sys.stderr, "buffer", sys.stderr)
        for line in child.stderr:
            write_line(destination, line)

    def run(self):
        try:
            child = self._spawn()
            spawned_at = time.monotonic()
        except OSError as error:
            print(f"Unable to start SSH ACP tunnel: {error}", file=sys.stderr)
            return 1
        stdin_thread = threading.Thread(target=self._stdin_loop, daemon=True)
        stdin_thread.start()
        try:
            while True:
                out_thread = threading.Thread(target=self._stdout_loop, args=(child,), daemon=True)
                err_thread = threading.Thread(target=self._stderr_loop, args=(child,), daemon=True)
                out_thread.start()
                err_thread.start()
                while child.poll() is None:
                    try:
                        child.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        with self.lock:
                            if self.replay and time.monotonic() >= self.replay[-1]:
                                child.terminate()
                        continue
                out_thread.join(timeout=2)
                err_thread.join(timeout=2)
                rc = child.returncode or 0
                if rc == 0 and not self.stdin_eof:
                    stdin_thread.join(timeout=0.05)
                lived = time.monotonic() - spawned_at
                with self.lock:
                    startup = (self.awaiting_session and self.init_request is not None
                               and self.active_session_id is None and self.inflight_prompt is None)
                    # An acknowledged initialize alone must not renew the retry budget.
                    if not startup and lived >= STABLE_CONNECTION_SECONDS:
                        self.reconnects = 0
                    self.disconnected = True
                    self.replay = None
                    retry = (not self.stdin_eof and self.reconnects < MAX_RECONNECT_ATTEMPTS
                             and (self.inflight_prompt is not None or self.active_session_id is not None
                                  or (startup and (rc in (0, 255) or rc < 0))))
                    self._fail_pending(keep_startup=retry and startup)
                if not retry:
                    return rc
                _close_pipes(child)
                delay = _backoff(self.reconnects)
                self.reconnects += 1
                print(
                    f"[remote_acp] SSH tunnel exited (code={rc}); reconnecting ({self.reconnects}/{MAX_RECONNECT_ATTEMPTS}) in {delay:.2f}s...",
                    file=sys.stderr,
                )
                with self.state_changed:
                    if self.state_changed.wait_for(lambda: self.stdin_eof, timeout=delay):
                        return rc
                try:
                    child = self._spawn()
                    spawned_at = time.monotonic()
                    if self.stdin_eof:
                        return rc
                    if startup:
                        with self.lock:
                            self.disconnected = False
                            try:
                                self._internal_request(child, self.init_request, None)
                            except BrokenPipeError:
                                # SSH exited before reading initialize. Count the exit normally.
                                child.terminate()
                    else:
                        self._replay_after_reconnect(child)
                except (OSError, ValueError) as error:
                    print(f"[remote_acp] reconnect failed: {error}", file=sys.stderr)
                    return rc or 1
        finally:
            with self.lock:
                self.exiting = True
                self._fail_pending()
                active = self.child
                if not self.stdin_eof:
                    self._fail_prompt("SSH disconnected. Use /sync to check the original Gemini turn.")
                self.state_changed.notify_all()
            if active is not None:
                if active.poll() is None:
                    with contextlib.suppress(OSError):
                        active.terminate()
                    try:
                        active.wait(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        with contextlib.suppress(OSError):
                            active.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                            active.wait(timeout=1)
                _close_pipes(active)


def forward_stdin(child):
    source = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        for raw_line in source:
            if isinstance(raw_line, str):
                raw_line = raw_line.encode("utf-8")
            try:
                request = json.loads(raw_line)
            except (UnicodeDecodeError, ValueError):
                write_line(child.stdin, raw_line)
                continue
            request = expose_t3_mcp(request)
            if (
                isinstance(request, dict)
                and request.get("method") == "session/prompt"
                and isinstance(request.get("params"), dict)
            ):
                params = request["params"]
                try:
                    request = {
                        **request,
                        "params": {
                            **params,
                            "prompt": rewrite_prompt_parts(params.get("prompt"), params.get("sessionId")),
                        },
                    }
                except (OSError, RemoteACPError, RuntimeError, ValueError) as error:
                    if "id" in request:
                        send_json_error(request["id"], str(error))
                        continue
                    raise
            write_line(child.stdin, (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
    except BrokenPipeError:
        pass
    finally:
        with contextlib.suppress(OSError, ValueError):
            child.stdin.close()


def forward_stdout(child):
    destination = getattr(sys.stdout, "buffer", sys.stdout)
    for line in child.stdout:
        with STDOUT_LOCK:
            write_line(destination, line)


def forward_stderr(child):
    destination = getattr(sys.stderr, "buffer", sys.stderr)
    for line in child.stderr:
        write_line(destination, line)


def run(options):
    return RemoteTunnel(options).run()


def main(argv=None):
    return run(parser().parse_args(argv))


if __name__ == "__main__":
    def _handle_signal(*_):
        child = _ACTIVE_CHILD
        if child is not None and child.poll() is None:
            with contextlib.suppress(OSError):
                child.terminate()
        os._exit(0)

    for _sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            signal.signal(_sig, _handle_signal)
    try:
        _exit_code = main()
    except SystemExit as _exit_status:
        sys.stdout.flush()
        sys.stderr.flush()
        _exit_code = _exit_status.code
    except BaseException:
        traceback.print_exc()
        _exit_code = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_exit_code if isinstance(_exit_code, int) else 0)
