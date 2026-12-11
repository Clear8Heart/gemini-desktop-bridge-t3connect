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
import subprocess
import sys
import threading

import acp


DEFAULT_HOST = "deemac"
DEFAULT_REMOTE_ACP = "~/Library/Application Support/Gemini Desktop Bridge/acp.py"
DEFAULT_REMOTE_PYTHON = "/usr/bin/python3"
DEFAULT_SSH = "/usr/bin/ssh"
STDOUT_LOCK = threading.Lock()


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
    try:
        child = subprocess.Popen(
            ssh_arguments(options),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        print(f"Unable to start SSH ACP tunnel: {error}", file=sys.stderr)
        return 1

    threads = [
        threading.Thread(target=forward_stdin, args=(child,), daemon=True),
        threading.Thread(target=forward_stdout, args=(child,), daemon=True),
        threading.Thread(target=forward_stderr, args=(child,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        while child.poll() is None:
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if child.poll() is None:
            with contextlib.suppress(OSError):
                child.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=2)
    return child.returncode or 0


def main(argv=None):
    return run(parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
