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
import shlex
import signal
import subprocess
import sys
import threading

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


def remote_command(options):
    values = [
        "/usr/bin/env",
        "-u",
        "T3CODE_HOME",
        "-u",
        "T3CODE_THREAD_ID",
        "GEMINI_BRIDGE_REMOTE=1",
        "PYTHONUNBUFFERED=1",
    ]
    thread = os.environ.get("T3CODE_THREAD_ID")
    if thread:
        values.append(shlex.quote("T3CODE_THREAD_ID=" + thread))
    values.extend([shell_path(options.remote_python), shell_path(options.remote_acp)])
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
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=10",
        "-o",
        "TCPKeepAlive=yes",
    ]
    if options.port is not None:
        arguments.extend(["-p", str(options.port)])
    if options.identity:
        arguments.extend(["-i", options.identity])
    arguments.extend([options.host, remote_command(options)])
    return arguments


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



def expose_t3_mcp(request):
    """Forward T3 Code MCP endpoint metadata on session/new, session/load, and session/prompt."""
    if not isinstance(request, dict) or request.get("method") not in {"session/new", "session/load", "session/prompt"}:
        return request
    params = request.get("params")
    if not isinstance(params, dict):
        return request
    servers = params.get("mcpServers")
    if not isinstance(servers, list):
        return request
    env = {}
    for item in servers:
        if not isinstance(item, dict) or item.get("name") != "t3-code":
            continue
        for entry in item.get("env") or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                env[entry["name"]] = entry.get("value")
    endpoint = env.get("T3_ACP_MCP_ENDPOINT")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return request
    config = {"endpoint": endpoint.strip()}
    auth = env.get("T3_ACP_MCP_AUTHORIZATION")
    if isinstance(auth, str) and auth:
        config["authorization"] = auth
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    return {
        **request,
        "params": {**params, "_meta": {**meta, "t3Mcp": config}},
    }


MAX_RECONNECT_ATTEMPTS = 3
RECONNECT_BACKOFF_SECONDS = (1.0, 2.0, 4.0)


def _send_local_json(payload):
    with STDOUT_LOCK:
        write_line(
            getattr(sys.stdout, "buffer", sys.stdout),
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
        )


class RemoteTunnel:
    """Self-healing SSH stdio tunnel that reconnects and reattaches in-flight prompts via /sync."""

    def __init__(self, options, popen=subprocess.Popen):
        self.options = options
        self.popen = popen
        self.lock = threading.Lock()
        self.child = None
        self.stdin_eof = False
        self.init_request = None
        self.loaded_session_request = None
        self.active_session_id = None
        self.inflight_prompt = None  # (request_id, session_id)
        self.internal_ids = set()

    def _spawn(self):
        global _ACTIVE_CHILD
        child = self.popen(
            ssh_arguments(self.options),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with self.lock:
            self.child = child
        _ACTIVE_CHILD = child
        return child

    def _write_child(self, payload_bytes):
        with self.lock:
            child = self.child
        if child is None or child.stdin is None:
            raise BrokenPipeError("SSH tunnel is not connected")
        write_line(child.stdin, payload_bytes)

    def _prepare_request(self, request):
        request = expose_t3_mcp(request)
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
            request = {
                **request,
                "params": {
                    **params,
                    "prompt": rewrite_prompt_parts(params.get("prompt"), params.get("sessionId")),
                },
            }
            if "id" in request and isinstance(params.get("sessionId"), str):
                with self.lock:
                    self.active_session_id = params["sessionId"]
                    self.inflight_prompt = (request["id"], params["sessionId"])
        return request

    def _track_response(self, line_bytes):
        try:
            msg = json.loads(line_bytes)
        except (UnicodeDecodeError, ValueError):
            return True
        if not isinstance(msg, dict):
            return True
        msg_id = msg.get("id")
        with self.lock:
            if msg_id in self.internal_ids:
                self.internal_ids.discard(msg_id)
                return False
            if self.inflight_prompt is not None and msg_id == self.inflight_prompt[0] and ("result" in msg or "error" in msg):
                self.inflight_prompt = None
            result = msg.get("result")
            if isinstance(result, dict) and isinstance(result.get("sessionId"), str):
                self.active_session_id = result["sessionId"]
        return True

    def _replay_after_reconnect(self, child):
        with self.lock:
            init_req = self.init_request
            session_id = self.active_session_id
            load_req = self.loaded_session_request
            inflight = self.inflight_prompt
        if init_req is not None:
            replay_id = f"remote-reconnect-init-{os.getpid()}-{id(child)}"
            with self.lock:
                self.internal_ids.add(replay_id)
            write_line(
                child.stdin,
                (json.dumps({**init_req, "id": replay_id}, ensure_ascii=False) + "\n").encode("utf-8"),
            )
        if session_id and acp.BINDING_ID.fullmatch(session_id):
            replay_load = load_req or {"jsonrpc": "2.0", "method": "session/load", "params": {"sessionId": session_id}}
            replay_load_id = f"remote-reconnect-load-{os.getpid()}-{id(child)}"
            with self.lock:
                self.internal_ids.add(replay_load_id)
            write_line(
                child.stdin,
                (json.dumps({**replay_load, "id": replay_load_id}, ensure_ascii=False) + "\n").encode("utf-8"),
            )
        if inflight is not None:
            req_id, prompt_session = inflight
            if acp.BINDING_ID.fullmatch(prompt_session):
                reattach = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": prompt_session,
                        "prompt": [{"type": "text", "text": "/sync"}],
                    },
                }
                write_line(child.stdin, (json.dumps(reattach, ensure_ascii=False) + "\n").encode("utf-8"))
                return True
        return False

    def _stdin_loop(self):
        source = getattr(sys.stdin, "buffer", sys.stdin)
        try:
            for raw_line in source:
                if isinstance(raw_line, str):
                    raw_line = raw_line.encode("utf-8")
                try:
                    request = json.loads(raw_line)
                except (UnicodeDecodeError, ValueError):
                    with contextlib.suppress(BrokenPipeError, OSError):
                        self._write_child(raw_line)
                    continue
                try:
                    request = self._prepare_request(request)
                except (OSError, RemoteACPError, RuntimeError, ValueError) as error:
                    if isinstance(request, dict) and "id" in request:
                        send_json_error(request["id"], str(error))
                        continue
                    raise
                encoded = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
                try:
                    self._write_child(encoded)
                except (BrokenPipeError, OSError):
                    pass
        finally:
            self.stdin_eof = True
            with self.lock:
                child = self.child
            if child is not None and child.stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    child.stdin.close()

    def _stdout_loop(self, child):
        destination = getattr(sys.stdout, "buffer", sys.stdout)
        for line in child.stdout:
            if self._track_response(line):
                with STDOUT_LOCK:
                    write_line(destination, line)

    def _stderr_loop(self, child):
        destination = getattr(sys.stderr, "buffer", sys.stderr)
        for line in child.stderr:
            write_line(destination, line)

    def run(self):
        try:
            child = self._spawn()
        except OSError as error:
            print(f"Unable to start SSH ACP tunnel: {error}", file=sys.stderr)
            return 1
        stdin_thread = threading.Thread(target=self._stdin_loop, daemon=True)
        stdin_thread.start()
        reconnects = 0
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
                        continue
                out_thread.join(timeout=2)
                err_thread.join(timeout=2)
                rc = child.returncode or 0
                with self.lock:
                    has_inflight = self.inflight_prompt is not None
                    can_reattach = (
                        not self.stdin_eof
                        and reconnects < MAX_RECONNECT_ATTEMPTS
                        and (has_inflight or (rc != 0 and self.active_session_id is not None))
                    )
                if not can_reattach:
                    return rc
                delay = RECONNECT_BACKOFF_SECONDS[min(reconnects, len(RECONNECT_BACKOFF_SECONDS) - 1)]
                reconnects += 1
                print(
                    f"[remote_acp] SSH tunnel exited (code={rc}); reconnecting ({reconnects}/{MAX_RECONNECT_ATTEMPTS}) in {delay}s...",
                    file=sys.stderr,
                )
                import time
                time.sleep(delay)
                if self.stdin_eof:
                    return rc
                try:
                    child = self._spawn()
                    self._replay_after_reconnect(child)
                except OSError as error:
                    print(f"[remote_acp] reconnect failed: {error}", file=sys.stderr)
                    return rc
        finally:
            with self.lock:
                active = self.child
            if active is not None and active.poll() is None:
                with contextlib.suppress(OSError):
                    active.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    active.wait(timeout=2)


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
    sys.exit(main())
