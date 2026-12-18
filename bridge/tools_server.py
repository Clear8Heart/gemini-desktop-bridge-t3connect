#!/usr/bin/env python3
"""Standard MCP stdio/HTTP server exposing local and multi-host (deemac/winmac/lamac/vps) tools."""

import argparse
import base64
import fnmatch
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import policy_shim


PROTOCOL = "2024-11-05"
STRING = {"type": "string"}
INTEGER = {"type": "integer"}
HOST_PROP = {
    "type": "string",
    "description": "Optional target host: omit or 'deemac'/'local' for this Mac, 'winmac' for win-mac, 'lamac' for lamac, or 'vps' for vps (multica-selfhost).",
}

LOCAL_ALIASES = {"", "local", "localhost", "deemac", "dee-mac", "deemacbook-air-2"}
REMOTE_SSH_TARGETS = {
    "winmac": "winmac",
    "win-mac": "winmac",
    "lamac": "lamac",
    "lamacbook-air": "lamac",
    "vps": "vps",
    "multica": "vps",
    "multica-selfhost": "vps",
}

TOOLS = [
    # policy_shim：自由文本 shell 入口换成登记任务入口（参数只有 task id / target key）
    *[tool for tool in policy_shim.tools() if tool["name"] == "task"],
    {
        "name": "read_file",
        "description": "Read a text file locally (deemac) or on winmac/lamac/vps via optional host parameter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": STRING,
                "offset": INTEGER,
                "limit": INTEGER,
                "host": HOST_PROP,
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write a text file locally (deemac) or on winmac/lamac/vps via optional host parameter (supports content or content_b64).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": STRING,
                "content": STRING,
                "content_b64": STRING,
                "host": HOST_PROP,
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_directory",
        "description": "List files and directories locally (deemac) or on winmac/lamac/vps via optional host parameter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": STRING,
                "host": HOST_PROP,
            },
        },
    },
    {
        "name": "search_files",
        "description": "Search regex pattern in files locally (deemac) or on winmac/lamac/vps via optional host parameter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": STRING,
                "path": STRING,
                "glob": STRING,
                "host": HOST_PROP,
            },
            "required": ["pattern"],
        },
    },
]

ALLOWED_TOOLS = {tool["name"] for tool in TOOLS}
MAX_HTTP_BODY = 2 * 1024 * 1024


def _default_allowed_roots():
    env_roots = os.environ.get("GEMINI_TOOLS_ALLOWED_ROOTS", "").strip()
    if env_roots:
        return tuple(Path(os.path.expanduser(r)).resolve() for r in env_roots.split(os.pathsep) if r.strip())
    return (Path.home().resolve(),)


def resolve_path(raw, *, allowed_roots=None):
    raw_str = str(raw or "~")
    if "\0" in raw_str:
        raise ValueError("Path contains null byte")
    p = Path(os.path.expanduser(raw_str))
    candidate = p if p.is_absolute() else (Path.home() / p)
    resolved = candidate.resolve(strict=False)
    roots = (
        tuple(Path(os.path.expanduser(str(r))).resolve() for r in allowed_roots)
        if allowed_roots is not None
        else _default_allowed_roots()
    )
    if not any(resolved.is_relative_to(root) for root in roots):
        raise ValueError(f"Path outside allowed roots: {raw_str}")
    return resolved


def execute_local_tool(name, args):
    if name == "run_command" and os.environ.get("BRIDGE_ALLOW_RAW") != "1":
        raise ValueError("自由文本命令入口已关闭，请改用登记任务（task）")
    if name == "run_command":
        cmd = str(args["command"])
        cwd = str(resolve_path(args.get("cwd"))) if args.get("cwd") else str(Path.home())
        timeout = max(1, min(int(args.get("timeout") or 60), 300))
        proc = subprocess.run(["/bin/bash", "-lc", cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout)
        parts = [f"exit_code: {proc.returncode}"]
        if proc.stdout:
            parts.append(proc.stdout.rstrip("\n"))
        if proc.stderr:
            parts.append("stderr:\n" + proc.stderr.rstrip("\n"))
        return "\n".join(parts)
    if name == "read_file":
        p = resolve_path(args["path"])
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        offset = max(0, int(args.get("offset") or 0))
        limit = int(args.get("limit") or 500)
        return "\n".join(lines[offset:offset + limit])
    if name == "write_file":
        p = resolve_path(args["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        content = policy_shim.decode_write_content(args)
        p.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {p}"
    if name == "list_directory":
        p = resolve_path(args.get("path") or "~")
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        return "\n".join(("[DIR] " if x.is_dir() else "") + x.name for x in items[:500])
    if name == "search_files":
        root = resolve_path(args.get("path") or "~")
        pat = re.compile(str(args["pattern"]))
        glob_pat = args.get("glob")
        hits = []
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                if glob_pat and not fnmatch.fnmatch(fn, glob_pat):
                    continue
                fp = Path(dirpath) / fn
                try:
                    for idx, line in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                        if pat.search(line):
                            hits.append(f"{fp}:{idx}: {line[:200]}")
                            if len(hits) >= 200:
                                break
                except OSError:
                    continue
                if len(hits) >= 200:
                    break
            if len(hits) >= 200:
                break
        return "\n".join(hits)
    raise ValueError(f"unsupported tool: {name}")


SSH_HELPER = r"""
import fnmatch, json, os, re, subprocess, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
name = req["name"]
args = req.get("arguments") or {}

def _default_allowed_roots():
    env_roots = os.environ.get("GEMINI_TOOLS_ALLOWED_ROOTS", "").strip()
    if env_roots:
        return tuple(Path(os.path.expanduser(r)).resolve() for r in env_roots.split(os.pathsep) if r.strip())
    return (Path.home().resolve(),)


def resolve_path(raw, *, allowed_roots=None):
    raw_str = str(raw or "~")
    if "\0" in raw_str:
        raise ValueError("Path contains null byte")
    p = Path(os.path.expanduser(raw_str))
    candidate = p if p.is_absolute() else (Path.home() / p)
    resolved = candidate.resolve(strict=False)
    roots = (
        tuple(Path(os.path.expanduser(str(r))).resolve() for r in allowed_roots)
        if allowed_roots is not None
        else _default_allowed_roots()
    )
    if not any(resolved.is_relative_to(root) for root in roots):
        raise ValueError(f"Path outside allowed roots: {raw_str}")
    return resolved

if name == "run_command":
    cmd = str(args["command"])
    cwd = str(resolve_path(args.get("cwd"))) if args.get("cwd") else str(Path.home())
    timeout = max(1, min(int(args.get("timeout") or 60), 300))
    proc = subprocess.run(["/bin/bash", "-lc", cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    parts = [f"exit_code: {proc.returncode}"]
    if proc.stdout:
        parts.append(proc.stdout.rstrip("\n"))
    if proc.stderr:
        parts.append("stderr:\n" + proc.stderr.rstrip("\n"))
    print("\n".join(parts))
elif name == "read_file":
    p = resolve_path(args["path"])
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    offset = max(0, int(args.get("offset") or 0))
    limit = int(args.get("limit") or 500)
    print("\n".join(lines[offset:offset + limit]))
elif name == "write_file":
    import base64
    p = resolve_path(args["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    if args.get("content_b64"):
        cleaned = re.sub(r"\s+", "", str(args["content_b64"]))
        padded = cleaned.replace("-", "+").replace("_", "/") + "=" * (-len(cleaned) % 4)
        content = base64.b64decode(padded).decode("utf-8")
    else:
        content = str(args["content"])
    p.write_text(content, encoding="utf-8")
    print(f"wrote {len(content)} chars to {p}")
elif name == "list_directory":
    p = resolve_path(args.get("path") or "~")
    items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    print("\n".join(("[DIR] " if x.is_dir() else "") + x.name for x in items[:500]))
elif name == "search_files":
    root = resolve_path(args.get("path") or "~")
    pat = re.compile(str(args["pattern"]))
    glob_pat = args.get("glob")
    hits = []
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if glob_pat and not fnmatch.fnmatch(fn, glob_pat):
                continue
            fp = Path(dirpath) / fn
            try:
                for idx, line in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if pat.search(line):
                        hits.append(f"{fp}:{idx}: {line[:200]}")
                        if len(hits) >= 200:
                            break
            except OSError:
                continue
            if len(hits) >= 200:
                break
        if len(hits) >= 200:
            break
    print("\n".join(hits))
else:
    raise ValueError(f"unsupported tool: {name}")
"""


def execute_ssh_tool(ssh_target, name, arguments):
    timeout_s = max(30, int(arguments.get("timeout") or 60) + 15)
    payload = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)
    helper_b64 = base64.b64encode(SSH_HELPER.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c 'import base64; exec(base64.b64decode(\"{helper_b64}\").decode())'"
    proc = subprocess.run(
        [
            "/usr/bin/ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "LogLevel=ERROR",
            ssh_target,
            remote_cmd,
        ],
        input=payload,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"ssh exited {proc.returncode}").strip()
        return {"content": [{"type": "text", "text": f"RemoteError ({ssh_target}): {err}"}], "isError": True}
    return {"content": [{"type": "text", "text": proc.stdout.rstrip("\n")}], "isError": False}


def handle(request):
    method = request.get("method")
    params = request.get("params") if isinstance(request.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                "serverInfo": {"name": "gemini-local-tools", "version": "1.2.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        # policy_shim：登记任务走本机登记表，不经过 host 路由
        if params.get("name") == "task":
            try:
                _shim_args = params.get("arguments")
                _shim_args = _shim_args if isinstance(_shim_args, dict) else {}
                _shim_out = policy_shim.dispatch("task", _shim_args, os.path.expanduser("~"))
                return {"content": [{"type": "text", "text": _shim_out}], "isError": False}
            except Exception as _shim_error:
                _shim_text = f"{type(_shim_error).__name__}: {_shim_error}"
                return {"content": [{"type": "text", "text": _shim_text}], "isError": True}
        name = params.get("name")
        if name not in ALLOWED_TOOLS:
            return {"content": [{"type": "text", "text": f"ValueError: tool not exposed: {name}"}], "isError": True}
        arguments = dict(params.get("arguments") or {}) if isinstance(params.get("arguments"), dict) else {}
        target_host = str(arguments.pop("host", "") or "").strip().lower()
        if target_host not in LOCAL_ALIASES:
            if target_host in REMOTE_SSH_TARGETS:
                try:
                    return execute_ssh_tool(REMOTE_SSH_TARGETS[target_host], name, arguments)
                except Exception as error:
                    return {"content": [{"type": "text", "text": f"RemoteError ({target_host}): {type(error).__name__}: {error}"}], "isError": True}
            known = ", ".join(["deemac (local)", "winmac", "lamac", "vps"])
            return {"content": [{"type": "text", "text": f"ValueError: unknown host '{target_host}' (valid: {known})"}], "isError": True}
        try:
            output = execute_local_tool(name, arguments)
        except Exception as error:
            return {"content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}], "isError": True}
        return {"content": [{"type": "text", "text": output}], "isError": False}
    raise ValueError(f"Unsupported MCP method: {method}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        try:
            result = handle(request)
            payload = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except Exception as error:
            payload = {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32000, "message": str(error)}}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _normalize_host_header(raw_host):
    host = (raw_host or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[:end + 1] if end != -1 else host
    return host.split(":", 1)[0]


def create_http_server(host, port, *, token=None, allow_non_local=False):
    bound_host = (host or "127.0.0.1").strip()
    is_loopback = bound_host.lower() in LOOPBACK_HOSTS
    if not is_loopback and not allow_non_local:
        raise ValueError(f"Refusing to bind non-loopback host {bound_host!r} without allow_non_local=True")
    resolved_token = token if token is not None else os.environ.get("GEMINI_TOOLS_HTTP_TOKEN")
    if not resolved_token:
        if not is_loopback:
            raise ValueError("Explicit token is required when binding non-loopback host")
        resolved_token = secrets.token_urlsafe(32)
    allowed_hosts = set(LOOPBACK_HOSTS)
    if bound_host and bound_host != "0.0.0.0" and bound_host != "::":
        allowed_hosts.add(bound_host.lower())

    class Handler(BaseHTTPRequestHandler):
        def _check_security(self):
            if self.headers.get("Origin") is not None:
                self.send_error(403, "Cross-origin browser requests are forbidden")
                return False
            req_host = _normalize_host_header(self.headers.get("Host"))
            if req_host and req_host not in allowed_hosts:
                self.send_error(403, "Invalid Host header")
                return False
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:].strip(), resolved_token):
                self.send_error(401, "Unauthorized")
                return False
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self.send_error(415, "Content-Type must be application/json")
                return False
            return True

        def do_POST(self):
            if self.path.rstrip("/") != "/mcp":
                self.send_error(404)
                return
            if not self._check_security():
                return
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                self.send_error(400, "A single Content-Length header is required")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > MAX_HTTP_BODY:
                    self.send_error(413 if length > MAX_HTTP_BODY else 400)
                    return
                raw = self.rfile.read(length)
                if len(raw) != length:
                    self.send_error(400)
                    return
                payload = json.loads(raw or b"{}")
            except (ValueError, OSError):
                self.send_error(400)
                return
            batch = isinstance(payload, list)
            responses = []
            for request in payload if batch else [payload]:
                if not isinstance(request, dict) or "id" not in request:
                    continue
                try:
                    responses.append({"jsonrpc": "2.0", "id": request["id"], "result": handle(request)})
                except Exception as error:
                    responses.append({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32000, "message": str(error)}})
            body = json.dumps(responses if batch else (responses[0] if responses else {}), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.send_response(405)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer((bound_host, port), Handler)
    server.auth_token = resolved_token
    return server


def serve_http(host, port, *, token=None, allow_non_local=False):
    server = create_http_server(host, port, token=token, allow_non_local=allow_non_local)
    token_hint = "configured" if (token or os.environ.get("GEMINI_TOOLS_HTTP_TOKEN")) else "ephemeral"
    print(
        f"gemini-local-tools listening on http://{host}:{port}/mcp (auth={token_hint})",
        file=sys.stderr,
        flush=True,
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="Serve streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9333)
    parser.add_argument("--token", default=None, help="Bearer token for HTTP mode (or set GEMINI_TOOLS_HTTP_TOKEN)")
    parser.add_argument("--allow-non-local", action="store_true", help="Allow binding non-loopback host (requires explicit token)")
    options = parser.parse_args()
    if options.http:
        sys.exit(serve_http(options.host, options.port, token=options.token, allow_non_local=options.allow_non_local))
    sys.exit(main())
