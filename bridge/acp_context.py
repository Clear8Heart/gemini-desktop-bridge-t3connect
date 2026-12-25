"""ACP prompt/handoff assembly, attachment staging, and unsynced-message diffing."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import server

THREAD_PREFIX = "thread:provider:acpRegistry:provider-instance:gemini-desktop-bridge:native-thread:"
HISTORY_ITEM = re.compile(
    r"(?m)^\[Historical (?:user|assistant); ([\w-]+); thread=([^;\n]+); run=[^;\n]+; "
    r"item=([^;\n]+); provider-thread=([^;\n]+); status=[^]\n]+\]\n"
)
HISTORY_LABELS = {
    "user_message": "Earlier request", "assistant_message": "Previous agent response",
    "file_change": "Changed files", "command_execution": "Command result",
    "proposed_plan": "Plan", "error": "Error", "run_interrupt_result": "Run interruption",
}
T3_ATTACHMENT = re.compile(
    r'(?m)^\[Attached (?:file|image) "(?P<name>[^\n]+)" is saved at: (?P<path>/[^\n]+?)'
    r'(?: \(text extracted to: /[^\n]+\))?\]$'
)
T3_THREAD_CONTEXT = re.compile(r'(?ms)^<context kind="thread" id="[^"\n]+">\n(.*?)\n</context>[ \t]*$')
THREAD_CONTEXT_CHARS = 10_000
HANDOFF_DIFF_BYTES = 128 * 1024
MAX_EMBEDDED_BYTES = 10 * 1024 * 1024
HANDOFF_DIR_NAME = ".gemini-handoff"


def unwrap_t3_prompt(message):
    if message.startswith(("<t3_code_instructions>", "<t3_code_orchestration_instructions>")):
        wrapped = re.search(r"\n<user_request>\n(.*)\n</user_request>(?:\s*<|\s*$)", message, re.DOTALL)
        if wrapped:
            return wrapped[1]
    return message


def split_handoff(message, session):
    if session and message.startswith("Context handoff ("):
        context, separator, body = message.rpartition("\n\nUser message:\n")
        threads = {THREAD_PREFIX + session, os.environ.get("T3CODE_THREAD_ID")} - {None, ""}
        if separator and any(
            f"Provider context handoff. Thread: {thread}." in context
            or re.search(rf"(?m)^Provider context handoff\. Thread: {re.escape(thread)}$", context)
            or f't3_thread_read({{threadId:"{thread}"' in context
            for thread in threads
        ):
            return context, body
    return "", message


_EXTERNAL_T3_PREFIX_RE = re.compile(
    r'^\[T3 Code: (?:this message came through T3 Code\'s tools, not from the user typing in this chat'
    r'|the agent in T3 thread "[^"\n]+" sent this message, not the user)\.\]\n\n'
)


def is_external_t3_sender(message, session=None) -> bool:
    """Return True if the prompt originated from another T3 thread/tool rather than direct human input."""
    _, body = split_handoff(unwrap_t3_prompt(message), session)
    body = unwrap_t3_prompt(body)
    return bool(_EXTERNAL_T3_PREFIX_RE.match(body))


def user_prompt(message, session=None):
    _, message = split_handoff(unwrap_t3_prompt(message), session)
    message = unwrap_t3_prompt(message)
    return _EXTERNAL_T3_PREFIX_RE.sub("", message, count=1)


def _is_own_provider_thread(provider_thread, session, threads, has_prior_turns):
    """Return True if a T3 historical item came from this same Gemini Desktop session."""
    if not provider_thread:
        return False
    thread = THREAD_PREFIX + session
    own = {
        thread,
        "provider-" + thread,
        f"provider-thread:provider:acpRegistry:native-thread:{session}",
        f"thread:provider:acpRegistry:native-thread:{session}",
    }
    if provider_thread in own:
        return True
    if has_prior_turns and provider_thread.startswith("provider-thread:provider:acpRegistry:"):
        marker = ":native-thread:pending%3Arun%3Athread%3A"
        idx = provider_thread.find(marker)
        if idx >= 0:
            rest = provider_thread[idx + len(marker):]
            tid = rest.split("%3A", 1)[0]
            if tid and tid in threads:
                return True
    return False


def handoff_history(context, session, *, acp_mod):
    matches = list(HISTORY_ITEM.finditer(context))
    if not matches:
        return [], []
    has_prior_turns = False
    with server.read_journal() as db:
        if db is not None:
            has_prior_turns = db.execute(
                "SELECT 1 FROM task WHERE json_extract(item, '$.binding_id')=? AND "
                "(json_extract(item, '$.status')='completed' OR json_extract(item, '$.turn_observed')=1) LIMIT 1",
                (session,),
            ).fetchone() is not None
        sent = {
            item_id
            for (encoded,) in db.execute(
                "SELECT item FROM task WHERE json_extract(item, '$.binding_id')=? AND "
                "(json_extract(item, '$.status')='completed' OR json_extract(item, '$.turn_observed')=1) "
                "AND json_type(item, '$.handoff_items')='array'", (session,)
            )
            for item_id in json.loads(encoded)["handoff_items"]
        } if db is not None else set()
    items = []
    paragraphs = []
    thread = THREAD_PREFIX + session
    resolved_tid = None if acp_mod.remote_mode() else acp_mod.resolve_t3_thread_id(session, persist=False)
    threads = {thread, os.environ.get("T3CODE_THREAD_ID"), resolved_tid} - {None, ""}
    pending = [
        match for match in matches
        if match[3] not in sent and not _is_own_provider_thread(match[4], session, threads, has_prior_turns)
    ]
    diffs = acp_mod.handoff_diffs(pending, threads)
    diff_bytes = 0
    for index, match in enumerate(matches):
        kind, _, item_id, provider_thread = match.groups()
        if (item_id in sent
                or _is_own_provider_thread(provider_thread, session, threads, has_prior_turns)
                or kind not in HISTORY_LABELS):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(context)
        content = context[match.end():end].strip()
        if kind == "user_message":
            content = user_prompt(content)
        if kind in {"user_message", "assistant_message"}:
            content = sanitize_conversation_text(content)
        if kind == "file_change" and (diff := diffs.get(item_id)):
            length = len(diff.encode("utf-8"))
            if diff_bytes + length <= HANDOFF_DIFF_BYTES:
                fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", diff)), default=3))
                content += f"\n\n{fence}diff\n{diff.rstrip()}\n{fence}"
                diff_bytes += length
        if content:
            items.append(item_id)
            paragraphs.append(f"### {HISTORY_LABELS[kind]}\n\n{content}")
            sent.add(item_id)
    omitted = re.search(r"(?m)^Selected \d+ intact items; omitted ([1-9]\d*) items\.", context[:matches[0].start()])
    if omitted and paragraphs:
        paragraphs.append(f"T3 Code omitted {omitted[1]} historical items from this handoff.")
    return items, paragraphs


def fallback_t3_thread_history(thread_id, current_message, *, acp_mod):
    """Synthesize handoff history from local T3 statev2.sqlite when starting a new Gemini session for an existing thread."""
    if not thread_id or thread_id.startswith(THREAD_PREFIX) or acp_mod.remote_mode():
        return [], None
    userdata = acp_mod.t3_userdata()
    try:
        _, rows_by_role = acp_mod.local_t3_thread_history(userdata, thread_id)
    except Exception:  # noqa: BLE001
        return [], None
    combined = []
    for role in ("user", "assistant"):
        for order, text in rows_by_role.get(role) or ():
            cleaned = (text or "").replace("\0", "").strip()
            if not cleaned:
                continue
            if role == "user":
                cleaned = user_prompt(cleaned)
            cleaned = sanitize_conversation_text(cleaned)
            if cleaned:
                combined.append((order, role, cleaned))
    if not combined:
        return [], None
    combined.sort(key=lambda entry: entry[0])
    # T3 usually persists the current user message to statev2.sqlite before calling ACP; drop a duplicate tail entry.
    cur_norm = (current_message or "").strip()
    if cur_norm and combined and combined[-1][1] == "user" and combined[-1][2].strip() == cur_norm:
        combined.pop()
    if not combined:
        return [], None
    paragraphs = []
    for _, role, text in combined:
        label = HISTORY_LABELS["user_message"] if role == "user" else HISTORY_LABELS["assistant_message"]
        paragraphs.append(f"### {label}\n\n{text}")
    ref = {"threadId": thread_id}
    try:
        env_id = (userdata / "environment-id").read_text(encoding="utf-8").strip()
        if env_id:
            ref["environmentId"] = env_id
    except OSError:
        pass
    return paragraphs, ref


def local_resource(uri):
    if not isinstance(uri, str):
        raise ValueError("The ACP resource is missing its URI.")
    parsed = urlsplit(uri)
    path = Path(unquote(parsed.path))
    if parsed.scheme == "file" and parsed.netloc in {"", "localhost"} and path.is_absolute():
        return path
    return None


_IMAGE_EXTENSIONS = {
    'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp',
    'image/heic': '.heic', 'image/heif': '.heif', 'image/bmp': '.bmp', 'image/tiff': '.tiff',
}


def prompt_attachments(parts, staging):
    files = []
    references = []

    def ensure_staging_directory():
        staging.mkdir(parents=True, exist_ok=True)
        if staging.is_symlink() or not staging.is_dir():
            raise ValueError("The ACP attachment staging path is not a directory.")

    def attachment_name(raw_name, fallback):
        if not isinstance(raw_name, str) or not raw_name or "\0" in raw_name:
            return fallback
        leaf = Path(raw_name).name
        if not leaf or leaf in {".", ".."} or leaf.startswith("."):
            return fallback
        return leaf

    for part in parts:
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            continue
        if kind == "resource_link":
            uri = part.get("uri")
            if not isinstance(uri, str):
                raise ValueError("The ACP resource is missing its URI.")
            path = local_resource(uri)
            if path is None:
                references.append(uri)
                continue
            if not path.is_file():
                raise ValueError(f"The ACP attachment is unavailable on this Mac: {path.name}")
            files.append(str(path.resolve()))
            continue
        if kind == "image":
            mime = str(part.get('mimeType') or '').lower()
            if mime not in _IMAGE_EXTENSIONS or not part.get('data'):
                raise ValueError('Unsupported or empty ACP image.')
            kind = 'resource'
            part = {'resource': {'name': 'image' + _IMAGE_EXTENSIONS[mime],
                                 'blob': part['data'], 'mimeType': mime}}
        if kind == "resource" and isinstance(part.get("resource"), dict):
            resource = part["resource"]
            uri = resource.get("uri")
            path = local_resource(uri) if uri is not None else None
            raw_name = resource.get("name")
            if not isinstance(raw_name, str) or not raw_name:
                raw_name = path.name if path else Path(unquote(urlsplit(uri).path)).name if isinstance(uri, str) else ""
            text = resource.get("text")
            blob = resource.get("blob")
            if isinstance(text, str):
                data = text.encode("utf-8")
            elif isinstance(blob, str) and len(blob) <= 4 * ((MAX_EMBEDDED_BYTES + 2) // 3):
                data = base64.b64decode(blob, validate=True)
            else:
                raise ValueError("The ACP attachment has no supported embedded content.")
            if len(data) > MAX_EMBEDDED_BYTES:
                raise ValueError("The embedded ACP attachment exceeds 10 MiB.")
            name = attachment_name(
                raw_name,
                "resource.txt" if isinstance(text, str) else "resource.bin",
            )
            image_extension = _IMAGE_EXTENSIONS.get(str(resource.get('mimeType') or '').lower())
            if image_extension and not isinstance(text, str) and Path(name).suffix.lower() not in server.NATIVE_IMAGE_EXTENSIONS:
                name += image_extension
            ensure_staging_directory()
            folder = staging / str(len(files))
            if folder.exists() or folder.is_symlink():
                raise ValueError("The ACP attachment staging path is not empty.")
            folder.mkdir(exist_ok=False)
            path = folder / name
            with path.open("xb") as output:
                output.write(data)
            files.append(str(path))
            continue
        raise ValueError(f"Gemini Desktop ACP does not support the {kind!r} prompt block.")
    return list(dict.fromkeys(files)), references


def t3_saved_attachments(message, files, *, remote=False):
    if remote:
        return message
    if not T3_ATTACHMENT.search(message):
        return message

    def attach(match):
        path = Path(match["path"]).resolve()
        if not path.is_file():
            return match[0]
        resolved = str(path)
        if resolved not in files:
            if len(files) >= server.FILES["maxItems"]:
                return match[0]
            files.append(resolved)
        if path.suffix.lower() == ".zip":
            return f'ZIP attachment "{match["name"]}" on this Mac: {resolved}'
        return ""

    return T3_ATTACHMENT.sub(attach, message).rstrip()


def _git_dir_for(directory):
    """Return the .git metadata directory for a git repo or worktree, or None."""
    try:
        current = Path(directory).resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            try:
                first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if first.startswith("gitdir:"):
                    target = Path(first[len("gitdir:"):].strip())
                    if not target.is_absolute():
                        target = (candidate / target).resolve()
                    if target.is_dir():
                        commondir_file = target / "commondir"
                        if commondir_file.is_file():
                            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                            if common_raw:
                                common = Path(common_raw)
                                if not common.is_absolute():
                                    common = (target / common).resolve()
                                if common.is_dir():
                                    return common
                        return target
            except (OSError, IndexError):
                return None
    return None


def _ensure_git_info_exclude(git_dir, entry=HANDOFF_DIR_NAME + "/"):
    """Idempotently add entry to .git/info/exclude without modifying tracked .gitignore."""
    try:
        info_dir = Path(git_dir) / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude = info_dir / "exclude"
        existing = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.is_file() else []
        if any(line.strip() in {entry, entry.rstrip("/")} for line in existing):
            return True
        prefix = "" if not existing or (exclude.is_file() and exclude.read_text(encoding="utf-8", errors="replace").endswith("\n")) else "\n"
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{entry}\n")
        return True
    except OSError:
        return False


def handoff_pack_path(staging, *, cwd, path_folder, task_id):
    """Place handoff inside <cwd>/.gemini-handoff/<task_id>/ (hidden via .git/info/exclude) when inside shared folder."""
    fallback = Path(staging) / "t3-code-handoff.md"
    if not cwd or not path_folder:
        return fallback
    try:
        cwd_path = Path(cwd).resolve()
        shared_path = Path(path_folder).resolve()
        if not cwd_path.is_dir() or not cwd_path.is_relative_to(shared_path):
            return fallback
    except (OSError, ValueError):
        return fallback
    git_dir = _git_dir_for(cwd_path)
    if git_dir is None or not _ensure_git_info_exclude(git_dir):
        return fallback
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(task_id or "handoff")).strip("-") or "handoff"
    return cwd_path / HANDOFF_DIR_NAME / safe_id / "t3-code-handoff.md"


def _handoff_source_thread(context, session, *, acp_mod):
    """Extract originating T3 Code threadId (and optional environmentId) for MCP fallback."""
    thread_id = ""
    env_id = ""
    if context:
        m_call = re.search(r"t3_thread_read\(\{([^}]*)\}\)", context)
        if m_call:
            m_tid = re.search(r'threadId\s*:\s*"([^"]+)"', m_call.group(1))
            if m_tid:
                thread_id = m_tid.group(1).strip()
            m_env = re.search(r'environmentId\s*:\s*"([^"]+)"', m_call.group(1))
            if m_env:
                env_id = m_env.group(1).strip()
        if not thread_id:
            m_hdr = re.search(r"(?m)^Provider context handoff\.\s+Thread:\s+(\S+?)\.?\s*$", context)
            if m_hdr:
                thread_id = m_hdr.group(1).strip()
    if not thread_id:
        thread_id = (os.environ.get("T3CODE_THREAD_ID") or "").strip()
    if not thread_id and session and not acp_mod.remote_mode():
        thread_id = (acp_mod.resolve_t3_thread_id(session, persist=False) or "").strip()
    if not thread_id:
        return None
    if not env_id:
        env_id = (os.environ.get("T3CODE_ENVIRONMENT_ID") or "").strip()
    if not env_id and not acp_mod.remote_mode():
        try:
            env_id = (acp_mod.t3_userdata() / "environment-id").read_text(encoding="utf-8").strip()
        except OSError:
            env_id = ""
    ref = {"threadId": thread_id}
    if env_id:
        ref["environmentId"] = env_id
    return ref


def build_t3_thread_ref(thread_id, *, acp_mod):
    """Build a t3_thread_read argument dict for `thread_id` including environmentId when available."""
    tid = (thread_id or "").strip()
    if not tid or tid.startswith(THREAD_PREFIX):
        return None
    ref = {"threadId": tid}
    env_id = (os.environ.get("T3CODE_ENVIRONMENT_ID") or "").strip()
    if not env_id and not acp_mod.remote_mode():
        try:
            env_id = (acp_mod.t3_userdata() / "environment-id").read_text(encoding="utf-8").strip()
        except OSError:
            env_id = ""
    if env_id:
        ref["environmentId"] = env_id
    return ref


def bridge_prompt(message, files, references, history, cwd, staging, *, compact=False, steer=False, handoff_thread=None, switch_back_thread=None, acp_mod):
    if len(files) > server.FILES["maxItems"]:
        raise ValueError("An ACP prompt cannot contain more than 10 attachments.")
    if not message.strip() and not files and not references:
        raise ValueError("Gemini Desktop ACP requires a text or attachment prompt.")
    if "\0" in message or len(message) > server.MAX_MESSAGE_CHARS:
        raise ValueError(f"Gemini request exceeds {server.MAX_MESSAGE_CHARS} characters or contains NUL.")
    if steer and not files and not references and not history:
        message = acp_mod.expand_t3_thread_references(
            message,
            reserved_chars=1,
            local_terminal=not acp_mod.remote_mode(),
        )
        if not message.strip():
            message = "Use the provided resources as context."
        if len(message) > server.MAX_MESSAGE_CHARS:
            raise ValueError("The steer prompt exceeds the Gemini prompt limit.")
        return message
    if steer:
        prefix = server.bridge_file_prefix(files) if files else ""
    elif compact and not files:
        if cwd:
            location = "T3 client only" if acp_mod.remote_mode() else "Gemini host"
            prefix = f"{server.BRIDGE_FILE_HEADER_COMPACT.rstrip()} | cwd ({location}): {json.dumps(cwd, ensure_ascii=False)}\n"
        else:
            prefix = server.BRIDGE_FILE_HEADER_COMPACT
    else:
        prefix = server.bridge_file_prefix(files)
        if cwd:
            location = "T3 client only" if acp_mod.remote_mode() else "Gemini host"
            prefix += f"cwd ({location}): {json.dumps(cwd, ensure_ascii=False)}\n"
    if references:
        prefix += "Referenced resources:\n" + "\n".join(references) + "\n"
    message = acp_mod.expand_t3_thread_references(
        message,
        reserved_chars=len(prefix) + 1,
        local_terminal=not acp_mod.remote_mode(),
    )
    if not message.strip():
        message = "Use the provided resources as context."

    def stage_text(name, content):
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        if staging.is_symlink() or not staging.is_dir():
            raise ValueError("The ACP attachment staging path is not a directory.")
        path = staging / name
        with path.open("x", encoding="utf-8") as output:
            output.write(content)
        return json.dumps(str(path), ensure_ascii=False)

    if history:
        thread_tag = ""
        if isinstance(handoff_thread, dict) and handoff_thread.get("threadId"):
            tid = handoff_thread["threadId"]
            mcp_args = json.dumps(handoff_thread, ensure_ascii=False, separators=(",", ":"))
            thread_tag = f" [T3 Thread: {tid}; mcp=t3_thread_read({mcp_args})]"
        handoff = f"Historical context from T3 Code{thread_tag}:\n\n" + "\n\n".join(history)
        if len(prefix) + len(handoff) + len(message) + len("\n\nCurrent request:\n") + 1 <= server.MAX_MESSAGE_CHARS:
            prefix += handoff + "\n\nCurrent request:\n"
        else:
            pack = stage_text("t3-code-handoff.md", handoff)
            if thread_tag:
                prefix += (
                    f"Read historical context with terminal.read_file from {pack}{thread_tag} "
                    "(if the file is unreadable, read this thread via T3 MCP).\nCurrent request:\n"
                )
            else:
                prefix += f"Read historical context with terminal.read_file from {pack}.\nCurrent request:\n"
    elif isinstance(handoff_thread, dict) and handoff_thread.get("threadId"):
        tid = handoff_thread["threadId"]
        mcp_args = json.dumps(
            {**handoff_thread, "view": "messages"},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        prefix += (
            f"[T3 Code 一键转交上下文] 本会话已通过 `/handoff` 转交到全新的 Gemini 会话（T3 Thread: {tid}）。"
            f"请先调用 T3 Code MCP `t3_thread_read({mcp_args})` 读取原线程的完整对话记录后再继续作答。\n"
        )
    elif isinstance(switch_back_thread, dict) and switch_back_thread.get("threadId"):
        tid = switch_back_thread["threadId"]
        mcp_args = json.dumps(
            {**switch_back_thread, "view": "messages"},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        prefix += (
            f"[T3 Code 模型切回上下文] 本会话已切回原 Gemini 对话（T3 Thread: {tid}）。"
            f"切走期间同一线程中可能与其他模型产生了新对话，请调用 T3 Code MCP `t3_thread_read({mcp_args})` "
            "查看切走期间的完整对话记录后再继续作答。\n"
        )
    if len(prefix) + len(message) + 1 > server.MAX_MESSAGE_CHARS:
        request = stage_text("t3-request.txt", message)
        message = f"Read the current user request with terminal.read_file from {request}."
    if len(prefix) + len(message) + 1 > server.MAX_MESSAGE_CHARS:
        raise ValueError("The resource paths exceed the Gemini prompt limit.")
    return prefix.rstrip() + "\n" + message


def _is_tool_result_user_message(message):
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    text = (message.get("markdown") or message.get("text") or "").strip()
    return text.startswith("<tool_result ") or text.startswith("<tool_result>")


def _strip_tool_call_blocks(text: str) -> str:
    cleaned = re.sub(r"(?s)(`{3,4})tool_call\b.*?\1", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?s)<tool_call>.*?</tool_call>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?m)^\s*(?:TOOL_CALL|tool_call)\s*:\s*\{.*\}\s*$", "", cleaned)
    return cleaned.strip()


_LEAKED_TOOL_CALL_RE = re.compile(
    r"(?ims)(?:`{3,4}tool_call\b|<tool_call>|^\s*(?:TOOL_CALL|tool_call)\s*:\s*\{)"
)


def sanitize_conversation_text(text: str) -> str:
    """Strip Bridge control-plane preambles, tool_result tags, and text-protocol tool_call blocks."""
    if not text:
        return ""
    cleaned = re.sub(r"(?is)<tool_result\b[^>]*>.*?</tool_result>", "", str(text))
    cleaned = _strip_tool_call_blocks(cleaned)
    cleaned = re.sub(
        r"(?m)^[ \t]*\[本机工具\][ \t]*\n(?:[ \t]*cwd=[^\n]*\n)?(?:[ \t]*-[ \t][^\n]*\n?)*",
        "",
        cleaned,
    )
    cleaned = re.sub(r"(?m)^\s*\[本机工具\][^\n]*\n?", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*\[Bridge file access\][^\n]*\n?", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*(?:cwd\s*\([^)]*\)|Working directory on the Gemini host)\s*:[^\n]*\n?", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*Read these input files with terminal\.read_file:[^\n]*\n?", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_leaked_text_tool_call(reply: str, *, local_tools_mod=None) -> bool:
    """Return True when reply is a bare deprecated text-protocol tool_call with negligible prose."""
    if not isinstance(reply, str) or not reply.strip():
        return False
    has_call = False
    if local_tools_mod is not None:
        try:
            if local_tools_mod.parse_tool_calls(reply):
                has_call = True
            else:
                detector = getattr(local_tools_mod, "detect_malformed_tool_call", None)
                if callable(detector) and detector(reply):
                    has_call = True
        except Exception:  # noqa: BLE001
            has_call = False
    if not has_call and _LEAKED_TOOL_CALL_RE.search(reply):
        has_call = True
    if not has_call:
        return False
    return len(_strip_tool_call_blocks(reply).strip()) < 40


def _is_internal_tool_message(message, next_message=None, *, local_tools_mod=None):
    """Identify intermediate tool-loop messages (<tool_result> / tool_call) that must not be synced to chat."""
    if not isinstance(message, dict):
        return False
    role = message.get("role")
    text = (message.get("markdown") or message.get("text") or "").strip()
    if not text:
        return False
    if role == "user":
        return _is_tool_result_user_message(message)
    if role == "assistant":
        has_tool_call = False
        if local_tools_mod is not None:
            try:
                if local_tools_mod.parse_tool_calls(text):
                    has_tool_call = True
                else:
                    detector = getattr(local_tools_mod, "detect_malformed_tool_call", None)
                    if callable(detector) and detector(text):
                        has_tool_call = True
            except Exception:  # noqa: BLE001
                pass
        if not has_tool_call and re.search(r"(?m)^\s*(?:`{3,4}tool_call\b|<tool_call>\s*\{)", text, re.IGNORECASE):
            has_tool_call = True
        if not has_tool_call:
            return False
        if _is_tool_result_user_message(next_message):
            return True
        return len(_strip_tool_call_blocks(text)) < 20
    return False


def unsynced_messages(db, session, previous, messages, *, recovered_tail=False, local_tools_mod=None):
    previous_text = map(server.message_identity, previous)
    current_text = map(server.message_identity, messages)
    offset = next((index for index, (old, new) in enumerate(zip(previous_text, current_text)) if old != new), len(previous))
    delivered_turns = {
        (task.get("prompt_text") or task.get("acp_first_prompt"), task.get("prior_matches", task.get("cached_prior_matches", 0)),
         task.get("reply"), task.get("reply_to_native_prompt"))
        for (encoded,) in db.execute(
            "SELECT item FROM task WHERE id LIKE 'acp-%' AND json_extract(item, '$.binding_id')=? "
            "AND json_extract(item, '$.acp_delivered')=1", (session,)
        )
        for task in [json.loads(encoded)]
    }
    observed = {}
    skip = set()
    for index, message in enumerate(messages):
        if message["role"] != "user":
            continue
        text = message["text"]
        count = observed.get(text, 0)
        observed[text] = count + 1
        if index + 1 < len(messages) and messages[index + 1]["role"] == "assistant":
            if (text, count, messages[index + 1]["text"], None) in delivered_turns:
                skip.update((index, index + 1))
        elif (index + 2 < len(messages) and messages[index + 1]["role"] == "user"
              and messages[index + 2]["role"] == "assistant"):
            if (text, count, messages[index + 2]["text"], messages[index + 1]["text"]) in delivered_turns:
                skip.update((index, index + 1, index + 2))
    if recovered_tail and skip:
        offset = max(offset, max(skip) + 1)
    return [
        message for index, message in enumerate(messages)
        if index >= offset and index not in skip
        and not _is_internal_tool_message(
            message,
            messages[index + 1] if index + 1 < len(messages) else None,
            local_tools_mod=local_tools_mod,
        )
    ]
