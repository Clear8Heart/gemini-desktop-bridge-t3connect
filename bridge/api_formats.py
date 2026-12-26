"""Zero-dependency Python 3.9 wire-format compatibility layer for API Bridge 0.3.

Normalizes OpenAI Chat Completions (/v1/chat/completions), OpenAI Responses
(/v1/responses), Anthropic Messages (/v1/messages), and native Bridge turns
(/v1/turns) into Task-only ACP prompt parts, and renders verified completions,
SSE streams, and protocol-native error events.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from typing import Any

SUPPORTED_PATHS = (
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/turns",
)
_SUPPORTED_PATH_SET = frozenset(SUPPORTED_PATHS)

VALID_EFFORTS = ("auto", "low", "medium", "high", "max")

MAX_EMBEDDED_BYTES = 10 * 1024 * 1024
_MAX_B64_LEN = 4 * ((MAX_EMBEDDED_BYTES + 2) // 3)

_IMAGE_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/tif": "image/tiff",
}
SUPPORTED_IMAGE_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/bmp",
    "image/tiff",
})

_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DATA_URL_RE = re.compile(
    r"^data:(?P<mime>[^;,]+)(?:;[^,]*)?;base64,(?P<data>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_WHITESPACE_RE = re.compile(r"\s+")

_FORBIDDEN_TOOL_ROLES = frozenset({"tool", "function"})
_FORBIDDEN_BLOCK_TYPES = frozenset({
    "tool_use",
    "tool_result",
    "function_call",
    "function_call_output",
    "mcp_tool_use",
    "mcp_tool_result",
    "server_tool_use",
})


def _require_path(path: Any) -> str:
    if not isinstance(path, str) or path not in _SUPPORTED_PATH_SET:
        raise ValueError(
            f"Unsupported API path: {path!r}. Supported paths: {', '.join(SUPPORTED_PATHS)}."
        )
    return path


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
    return value.strip()


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3) if text else 0


def _sse_frame(data: Any, *, event: str | None = None, event_id: str | int | None = None) -> bytes:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event is not None:
        lines.append(f"event: {event}")
    if isinstance(data, str):
        payload = data
    else:
        payload = json.dumps(data, ensure_ascii=False)
    lines.append(f"data: {payload}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _validate_environment(value: Any, field: str = "environment") -> str:
    env = _require_non_empty_str(value, field)
    if not _ENV_RE.fullmatch(env):
        raise ValueError(f"Invalid {field}: {env!r}.")
    return env


def _parse_model_and_environment(body: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_mode = body.get("mode")
    if raw_mode is not None:
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() != "task":
            raise ValueError("Only task mode is supported; chat mode is rejected.")

    raw_model = body.get("model")
    model_name: str | None = None
    model_env: str | None = None
    if raw_model is not None:
        model_str = _require_non_empty_str(raw_model, "model")
        if "@" in model_str:
            parts = model_str.split("@")
            if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
                raise ValueError(f"Invalid model@node specification: {model_str!r}.")
            model_name = parts[0].strip()
            model_env = _validate_environment(parts[1], "model environment")
        else:
            model_name = model_str

        lower = model_name.lower()
        if (
            lower == "chat"
            or lower.endswith("-chat")
            or lower.endswith("_chat")
            or lower.endswith(":chat")
        ):
            raise ValueError(
                f"Chat model alias {model_name!r} is not supported; API Bridge runs in Task mode only."
            )

    raw_env = body.get("environment")
    explicit_env: str | None = None
    if raw_env is not None:
        explicit_env = _validate_environment(raw_env, "environment")

    if model_env is not None and explicit_env is not None:
        if model_env.lower() != explicit_env.lower():
            raise ValueError(
                f"Conflicting environment bindings: model specifies {model_env!r} "
                f"but environment specifies {explicit_env!r}."
            )
        return model_name, explicit_env

    return model_name, explicit_env or model_env


def _parse_effort(body: dict[str, Any], path: str, *, web_task=False) -> str | None:
    levels = (*VALID_EFFORTS, 'minimal') if web_task else VALID_EFFORTS
    candidates: list[str] = []

    def add_effort(raw: Any, field: str) -> None:
        if raw is None:
            return
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                f"Unsupported {field}: {raw!r}. Supported values: {', '.join(levels)}."
            )
        normalized = raw.strip().lower()
        if normalized not in levels:
            raise ValueError(
                f"Unsupported {field}: {raw!r}. Supported values: {', '.join(levels)}."
            )
        candidates.append(normalized)

    add_effort(body.get("reasoning_effort"), "reasoning_effort")
    add_effort(body.get("effort"), "effort")

    reasoning = body.get("reasoning")
    if reasoning is not None:
        if not isinstance(reasoning, dict):
            raise ValueError("reasoning must be an object.")
        allowed_reasoning_keys = {"effort"}
        extra = set(reasoning.keys()) - allowed_reasoning_keys
        if extra:
            raise ValueError(f"Unsupported reasoning options: {', '.join(sorted(extra))}.")
        add_effort(reasoning.get("effort"), "reasoning.effort")

    output_config = body.get("output_config")
    if output_config is not None:
        if not isinstance(output_config, dict):
            raise ValueError("output_config must be an object.")
        allowed_oc_keys = {"effort"}
        extra = set(output_config.keys()) - allowed_oc_keys
        if extra:
            raise ValueError(f"Unsupported output_config options: {', '.join(sorted(extra))}.")
        add_effort(output_config.get("effort"), "output_config.effort")

    if len(set(candidates)) > 1:
        raise ValueError("Conflicting effort values specified in request.")
    return candidates[0] if candidates else None


def _parse_session_id(body: dict[str, Any], path: str) -> str | None:
    candidates: list[str] = []

    def add_session(raw: Any, field: str) -> None:
        if raw is None:
            return
        candidates.append(_require_non_empty_str(raw, field))

    add_session(body.get("session_id"), "session_id")
    add_session(body.get("conversation_id"), "conversation_id")

    if path == "/v1/responses":
        add_session(body.get("previous_response_id"), "previous_response_id")
        conv = body.get("conversation")
        if conv is not None:
            if isinstance(conv, str):
                add_session(conv, "conversation")
            elif isinstance(conv, dict):
                add_session(conv.get("id"), "conversation.id")
            else:
                raise ValueError("conversation must be a string or an object with an id.")

    if len(set(candidates)) > 1:
        raise ValueError("Conflicting session identifiers specified in request.")
    return candidates[0] if candidates else None


def _validate_unsupported_options(body: dict[str, Any], path: str) -> None:
    if any(key in body for key in ('path', 'file_path', 'files', 'attachments')):
        raise ValueError('Use file_id references in content blocks or parts.')
    if "stream" in body and body["stream"] is not None:
        if not isinstance(body["stream"], bool):
            raise ValueError("stream must be a boolean.")

    # Reject client-side tool definitions and execution controls.
    for key in ("tools", "functions"):
        if key in body and body[key] is not None:
            val = body[key]
            if not isinstance(val, list):
                raise ValueError(f"{key} must be a list.")
            if len(val) > 0:
                raise ValueError(
                    "Client-side tools are not supported; Gemini Desktop native MCP owns tool execution."
                )

    for key in ("tool_choice", "function_call"):
        if key in body and body[key] is not None:
            val = body[key]
            is_none_choice = (
                (isinstance(val, str) and val.strip().lower() == "none")
                or (isinstance(val, dict) and str(val.get("type") or "").strip().lower() == "none")
            )
            if not is_none_choice:
                raise ValueError(
                    f"{key} is not supported because client-side tools are disabled."
                )

    if "parallel_tool_calls" in body and body["parallel_tool_calls"] is not None:
        if not isinstance(body["parallel_tool_calls"], bool):
            raise ValueError("parallel_tool_calls must be a boolean.")
        if body["parallel_tool_calls"]:
            raise ValueError("parallel_tool_calls is not supported because client-side tools are disabled.")

    for key in ("mcp_servers", "container", "web_search_options", "prediction", "audio"):
        if key in body and body[key] is not None:
            val = body[key]
            if not isinstance(val, list) or len(val) > 0:
                raise ValueError(f"Unsupported option: {key}.")

    if "n" in body and body["n"] is not None:
        n = body["n"]
        if isinstance(n, bool) or not isinstance(n, int) or n != 1:
            raise ValueError("Only n=1 is supported.")

    if body.get("logprobs") not in (None, False):
        raise ValueError("logprobs is not supported.")
    if body.get("top_logprobs") is not None:
        raise ValueError("top_logprobs is not supported.")

    if "modalities" in body and body["modalities"] is not None:
        modalities = body["modalities"]
        if not isinstance(modalities, list) or not modalities or any(m != "text" for m in modalities):
            raise ValueError("Only text output modality is supported.")

    if "response_format" in body and body["response_format"] is not None:
        rf = body["response_format"]
        if not isinstance(rf, dict) or rf.get("type") != "text":
            raise ValueError("Structured response_format is not supported; only text output is supported.")

    if path == "/v1/responses" and "text" in body and body["text"] is not None:
        text_cfg = body["text"]
        if not isinstance(text_cfg, dict):
            raise ValueError("text option must be an object.")
        fmt = text_cfg.get("format")
        if fmt is not None and (not isinstance(fmt, dict) or fmt.get("type") != "text"):
            raise ValueError("Structured text.format is not supported; only text output is supported.")

    if path == "/v1/responses" and body.get("background") is True:
        raise ValueError("background=true is not supported on /v1/responses; use /v1/turns.")

    if path == "/v1/messages" and body.get("thinking") is not None:
        raise ValueError("Anthropic thinking config is not supported; use effort or reasoning_effort.")


def _make_image_part(mime_type: Any, b64_data: Any) -> dict[str, str]:
    if not isinstance(mime_type, str) or not mime_type.strip():
        raise ValueError("Image attachment is missing a valid MIME type.")
    mime = mime_type.strip().lower()
    mime = _IMAGE_MIME_ALIASES.get(mime, mime)
    if mime not in SUPPORTED_IMAGE_MIMES:
        raise ValueError(
            f"Unsupported image MIME type: {mime!r}. "
            f"Supported types: {', '.join(sorted(SUPPORTED_IMAGE_MIMES))}."
        )
    if not isinstance(b64_data, str):
        raise ValueError("Image attachment data must be a base64 string.")
    cleaned = _WHITESPACE_RE.sub("", b64_data)
    if not cleaned:
        raise ValueError("Image attachment data is empty.")
    if len(cleaned) > _MAX_B64_LEN:
        raise ValueError("Image attachment exceeds the 10 MiB size limit.")
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Image attachment contains invalid base64 data.") from exc
    if not decoded:
        raise ValueError("Image attachment decoded to empty bytes.")
    if len(decoded) > MAX_EMBEDDED_BYTES:
        raise ValueError("Image attachment exceeds the 10 MiB size limit.")
    return {"type": "image", "mimeType": mime, "data": cleaned}


def _parse_data_url_image(url: Any) -> dict[str, str]:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Image URL must be a non-empty data URL.")
    stripped = url.strip()
    match = _DATA_URL_RE.match(stripped)
    if not match:
        raise ValueError(
            "Only base64 image data URLs (data:image/<type>;base64,...) are supported; "
            "remote URLs and non-base64 URLs are rejected."
        )
    return _make_image_part(match.group("mime"), match.group("data"))


def _file_part(block: dict[str, Any]) -> dict[str, str]:
    source = block
    expected = {'type', 'file_id'}
    if block.get('type') == 'document':
        source = block.get('source')
        if (set(block) != {'type', 'source'} or not isinstance(source, dict)
                or source.get('type') != 'file'):
            raise ValueError('Document requires a file source.')
    elif 'file' in block:
        source = block['file']
        expected = {'file_id'}
        if block.get('type') != 'file' or set(block) != {'type', 'file'} or not isinstance(source, dict):
            raise ValueError('Invalid file reference.')
    file_id = source.get('file_id')
    if (set(source) != expected or not isinstance(file_id, str)
            or not re.fullmatch(r'file_[A-Za-z0-9_-]{1,128}', file_id)):
        raise ValueError('A file reference requires only an uploaded file_id.')
    return {'type': 'file', 'file_id': file_id}


def _parse_chat_content(content: Any, *, allow_extended: bool = False) -> tuple[str, list[dict[str, str]]]:
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise ValueError("Message content must be a string or a list of content blocks.")
    texts: list[str] = []
    images: list[dict[str, str]] = []
    for block in content:
        if not isinstance(block, dict):
            raise ValueError("Content block must be an object.")
        btype = block.get("type")
        if btype in _FORBIDDEN_BLOCK_TYPES:
            raise ValueError(f"Client tool content block {btype!r} is not supported.")
        if btype == "text" or (allow_extended and btype in ("input_text", "output_text")):
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError(f"Content block {btype!r} requires a string text field.")
            if text:
                texts.append(text)
        elif btype == 'file' or (allow_extended and btype == 'input_file'):
            images.append(_file_part(block))
        elif btype == "image_url":
            raw_img = block.get("image_url")
            if isinstance(raw_img, dict):
                url = raw_img.get("url")
            elif isinstance(raw_img, str):
                url = raw_img
            else:
                raise ValueError("image_url block requires a url string.")
            images.append(_parse_data_url_image(url))
        elif allow_extended and btype == "input_image":
            if block.get("file_id") is not None and block.get("image_url") is None:
                raise ValueError("input_image file_id references are not supported; provide a base64 data URL.")
            raw_img = block.get("image_url")
            url = raw_img.get("url") if isinstance(raw_img, dict) else raw_img
            images.append(_parse_data_url_image(url))
        elif allow_extended and btype == "image":
            if isinstance(block.get("source"), dict):
                images.append(_parse_anthropic_image_source(block["source"]))
            elif "mimeType" in block and "data" in block:
                images.append(_make_image_part(block["mimeType"], block["data"]))
            else:
                raise ValueError("image block must provide mimeType/data or a base64 source.")
        else:
            raise ValueError(f"Unsupported content block type: {btype!r}.")
    return "\n".join(texts), images


def _parse_responses_content(content: Any) -> tuple[str, list[dict[str, str]]]:
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise ValueError("Responses message content must be a string or a list of content blocks.")
    texts: list[str] = []
    images: list[dict[str, str]] = []
    for block in content:
        if not isinstance(block, dict):
            raise ValueError("Responses content block must be an object.")
        btype = block.get("type")
        if btype in _FORBIDDEN_BLOCK_TYPES:
            raise ValueError(f"Client tool content block {btype!r} is not supported.")
        if btype in ("input_text", "output_text", "text"):
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError(f"Content block {btype!r} requires a string text field.")
            if text:
                texts.append(text)
        elif btype == 'input_file':
            images.append(_file_part(block))
        elif btype == "input_image":
            if block.get("file_id") is not None and block.get("image_url") is None:
                raise ValueError("input_image file_id references are not supported; provide a base64 data URL.")
            raw_img = block.get("image_url")
            url = raw_img.get("url") if isinstance(raw_img, dict) else raw_img
            images.append(_parse_data_url_image(url))
        else:
            raise ValueError(f"Unsupported Responses content block type: {btype!r}.")
    return "\n".join(texts), images


def _parse_anthropic_image_source(source: Any) -> dict[str, str]:
    if not isinstance(source, dict):
        raise ValueError("Anthropic image block requires a source object.")
    stype = source.get("type")
    if stype != "base64":
        raise ValueError(
            f"Unsupported Anthropic image source type: {stype!r}; only 'base64' is supported."
        )
    return _make_image_part(source.get("media_type"), source.get("data"))


def _parse_anthropic_content(content: Any) -> tuple[str, list[dict[str, str]]]:
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise ValueError("Anthropic message content must be a string or a list of content blocks.")
    texts: list[str] = []
    images: list[dict[str, str]] = []
    for block in content:
        if not isinstance(block, dict):
            raise ValueError("Anthropic content block must be an object.")
        btype = block.get("type")
        if btype in _FORBIDDEN_BLOCK_TYPES:
            raise ValueError(f"Client tool content block {btype!r} is not supported.")
        if btype == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError("Anthropic text block requires a string text field.")
            if text:
                texts.append(text)
        elif btype == 'document':
            images.append(_file_part(block))
        elif btype == "image":
            images.append(_parse_anthropic_image_source(block.get("source")))
        else:
            raise ValueError(f"Unsupported Anthropic content block type: {btype!r}.")
    return "\n".join(texts), images


def _assemble_parts(
    system_texts: list[str],
    turns: list[tuple[str, str, list[dict[str, str]]]],
    *,
    continuing_session: bool,
) -> list[dict[str, Any]]:
    if continuing_session:
        # Keep only trailing user turn(s) after the last assistant turn.
        last_assistant = -1
        for idx, (role, _text, _imgs) in enumerate(turns):
            if role == "assistant":
                last_assistant = idx
        new_turns = turns[last_assistant + 1:]
        if not new_turns or any(role != "user" for role, _t, _i in new_turns):
            raise ValueError("Session continuation requires a new user message.")
        texts = [text.strip() for _r, text, _i in new_turns if text.strip()]
        images = [img for _r, _t, imgs in new_turns for img in imgs]
        parts: list[dict[str, Any]] = []
        if texts:
            parts.append({"type": "text", "text": "\n\n".join(texts)})
        parts.extend(images)
        if not parts:
            raise ValueError("Session continuation message must contain text or an image.")
        return parts

    # New session: preserve system instructions and full multi-turn context.
    clean_systems = [s.strip() for s in system_texts if s.strip()]
    non_empty_turns: list[tuple[str, str, list[dict[str, str]]]] = []
    for role, text, imgs in turns:
        cleaned = text.strip()
        if cleaned or imgs:
            non_empty_turns.append((role, cleaned, imgs))

    if not non_empty_turns:
        raise ValueError("Request must contain at least one non-empty message or image.")

    blocks: list[str] = []
    if clean_systems:
        blocks.append("[System Instructions]\n" + "\n\n".join(clean_systems))

    all_images: list[dict[str, str]] = []
    if len(non_empty_turns) == 1 and non_empty_turns[0][0] == "user":
        _role, text, imgs = non_empty_turns[0]
        if text:
            blocks.append(text)
        all_images.extend(imgs)
    else:
        for role, text, imgs in non_empty_turns:
            label = "User" if role == "user" else "Assistant"
            if text:
                blocks.append(f"[{label}]\n{text}")
            elif imgs:
                label_type = 'File' if any(p['type'] == 'file' for p in imgs) else 'Image'
                blocks.append(f"[{label}]\n[{label_type} attached]")
            all_images.extend(imgs)

    parts = []
    combined_text = "\n\n".join(blocks).strip()
    if combined_text:
        parts.append({"type": "text", "text": combined_text})
    parts.extend(all_images)
    if not parts:
        raise ValueError("Request must contain non-empty text or at least one image.")
    return parts


def _normalize_chat_messages(
    messages: Any,
    *,
    continuing_session: bool,
    allow_extended: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list.")
    system_texts: list[str] = []
    turns: list[tuple[str, str, list[dict[str, str]]]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ValueError("Each message must be an object.")
        if msg.get("tool_calls") or msg.get("function_call") or msg.get("tool_call_id"):
            raise ValueError("Client tool calls and tool results are not supported.")
        role = _require_non_empty_str(msg.get("role"), "message.role").lower()
        if role in _FORBIDDEN_TOOL_ROLES:
            raise ValueError(f"Message role {role!r} is not supported because client tools are disabled.")
        if role not in ("system", "developer", "user", "assistant"):
            raise ValueError(f"Unsupported message role: {role!r}.")
        text, images = _parse_chat_content(msg.get("content"), allow_extended=allow_extended)
        if role in ("system", "developer"):
            if images:
                raise ValueError(f"Images are not supported in {role!r} messages.")
            if text.strip():
                system_texts.append(text)
        else:
            turns.append((role, text, images))
    return _assemble_parts(system_texts, turns, continuing_session=continuing_session)


def _normalize_responses_input(body: dict[str, Any], *, continuing_session: bool) -> list[dict[str, Any]]:
    system_texts: list[str] = []
    instructions = body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise ValueError("instructions must be a string.")
        if instructions.strip():
            system_texts.append(instructions)

    if "input" not in body or body["input"] is None:
        raise ValueError("Responses request requires an input field.")
    raw_input = body["input"]
    if isinstance(raw_input, str):
        turns = [("user", raw_input, [])]
        return _assemble_parts(system_texts, turns, continuing_session=continuing_session)
    if not isinstance(raw_input, list) or not raw_input:
        raise ValueError("input must be a non-empty string or list of items.")

    turns = []
    for item in raw_input:
        if not isinstance(item, dict):
            raise ValueError("Each Responses input item must be an object.")
        itype = item.get("type")
        if itype is not None and itype != "message":
            if itype in _FORBIDDEN_BLOCK_TYPES:
                raise ValueError(f"Client tool item type {itype!r} is not supported.")
            raise ValueError(f"Unsupported Responses input item type: {itype!r}.")
        role = _require_non_empty_str(item.get("role"), "input[].role").lower()
        if role in _FORBIDDEN_TOOL_ROLES:
            raise ValueError(f"Input role {role!r} is not supported because client tools are disabled.")
        if role not in ("system", "developer", "user", "assistant"):
            raise ValueError(f"Unsupported Responses input role: {role!r}.")
        text, images = _parse_responses_content(item.get("content"))
        if role in ("system", "developer"):
            if images:
                raise ValueError(f"Images are not supported in {role!r} input items.")
            if text.strip():
                system_texts.append(text)
        else:
            turns.append((role, text, images))
    return _assemble_parts(system_texts, turns, continuing_session=continuing_session)


def _normalize_anthropic_messages(body: dict[str, Any], *, continuing_session: bool) -> list[dict[str, Any]]:
    system_texts: list[str] = []
    raw_system = body.get("system")
    if raw_system is not None:
        if isinstance(raw_system, str):
            if raw_system.strip():
                system_texts.append(raw_system)
        elif isinstance(raw_system, list):
            for block in raw_system:
                if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
                    raise ValueError("Anthropic system blocks must be text objects.")
                if block["text"].strip():
                    system_texts.append(block["text"])
        else:
            raise ValueError("Anthropic system must be a string or a list of text blocks.")

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list.")
    turns: list[tuple[str, str, list[dict[str, str]]]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ValueError("Each message must be an object.")
        role = _require_non_empty_str(msg.get("role"), "message.role").lower()
        if role in _FORBIDDEN_TOOL_ROLES:
            raise ValueError(f"Message role {role!r} is not supported because client tools are disabled.")
        if role not in ("user", "assistant"):
            raise ValueError(f"Unsupported Anthropic message role: {role!r}.")
        text, images = _parse_anthropic_content(msg.get("content"))
        turns.append((role, text, images))
    return _assemble_parts(system_texts, turns, continuing_session=continuing_session)


def _normalize_acp_parts(raw_parts: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("parts must be a non-empty list.")
    result: list[dict[str, Any]] = []
    for part in raw_parts:
        if not isinstance(part, dict):
            raise ValueError("Each ACP part must be an object.")
        ptype = part.get("type")
        if ptype == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise ValueError("ACP text part requires a string text field.")
            if text.strip():
                result.append({"type": "text", "text": text})
        elif ptype == 'file':
            result.append(_file_part(part))
        elif ptype == "image":
            if "mimeType" in part and "data" in part:
                result.append(_make_image_part(part["mimeType"], part["data"]))
            elif "url" in part:
                result.append(_parse_data_url_image(part["url"]))
            else:
                raise ValueError("ACP image part requires mimeType and data.")
        else:
            raise ValueError(f"Unsupported ACP part type: {ptype!r}.")
    if not result:
        raise ValueError("parts must contain non-empty text or at least one image.")
    return result


def _normalize_turns_input(body: dict[str, Any], *, continuing_session: bool) -> list[dict[str, Any]]:
    present = [k for k in ("messages", "parts", "input") if body.get(k) is not None]
    if not present:
        raise ValueError("/v1/turns requires one of: messages, parts, or input.")
    if len(present) > 1:
        raise ValueError(f"Specify only one of messages, parts, or input (got {', '.join(present)}).")
    key = present[0]
    if key == "messages":
        return _normalize_chat_messages(
            body["messages"],
            continuing_session=continuing_session,
            allow_extended=True,
        )
    if key == "parts":
        return _normalize_acp_parts(body["parts"])
    raw_input = body["input"]
    if not isinstance(raw_input, str) or not raw_input.strip():
        raise ValueError("/v1/turns input must be a non-empty string.")
    return [{"type": "text", "text": raw_input.strip()}]


def normalize(path: str, body: dict[str, Any], *, web_task=False) -> dict[str, Any]:
    """Normalize a client API request into Task-only ACP dispatch fields."""
    norm_path = _require_path(path)
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")

    _validate_unsupported_options(body, norm_path)
    model, environment = _parse_model_and_environment(body)
    effort = _parse_effort(body, norm_path, web_task=web_task)
    session_id = _parse_session_id(body, norm_path)
    continuing = session_id is not None

    if norm_path == "/v1/chat/completions":
        parts = _normalize_chat_messages(body.get("messages"), continuing_session=continuing)
    elif norm_path == "/v1/responses":
        parts = _normalize_responses_input(body, continuing_session=continuing)
    elif norm_path == "/v1/messages":
        parts = _normalize_anthropic_messages(body, continuing_session=continuing)
    else:
        parts = _normalize_turns_input(body, continuing_session=continuing)

    return {
        "model": model,
        "environment": environment,
        "effort": effort,
        "session_id": session_id,
        "parts": parts,
    }


def completion(path: str, turn_id: str, model: str, text: str) -> dict[str, Any]:
    """Render a verified completed turn into the requested wire format."""
    norm_path = _require_path(path)
    tid = _require_non_empty_str(turn_id, "turn_id")
    mdl = _require_non_empty_str(model, "model")
    if not isinstance(text, str):
        raise ValueError("text must be a string.")

    now = int(time.time())
    out_tokens = _estimate_tokens(text)

    if norm_path == "/v1/chat/completions":
        return {
            "id": tid,
            "object": "chat.completion",
            "created": now,
            "model": mdl,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": out_tokens,
                "total_tokens": out_tokens,
            },
        }

    if norm_path == "/v1/responses":
        msg_id = f"msg_{tid}"
        return {
            "id": tid,
            "object": "response",
            "created_at": now,
            "status": "completed",
            "model": mdl,
            "output": [
                {
                    "id": msg_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text,
                            "annotations": [],
                        }
                    ],
                }
            ],
            "output_text": text,
            "usage": {
                "input_tokens": 0,
                "output_tokens": out_tokens,
                "total_tokens": out_tokens,
            },
        }

    if norm_path == "/v1/messages":
        return {
            "id": tid,
            "type": "message",
            "role": "assistant",
            "model": mdl,
            "content": [
                {
                    "type": "text",
                    "text": text,
                }
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": 0,
                "output_tokens": out_tokens,
            },
        }

    return {
        "turn_id": tid,
        "status": "completed",
        "model": mdl,
        "text": text,
    }


def stream(path: str, turn_id: str, model: str, text: str) -> list[bytes]:
    """Render complete SSE frames for a verified final result."""
    norm_path = _require_path(path)
    tid = _require_non_empty_str(turn_id, "turn_id")
    mdl = _require_non_empty_str(model, "model")
    if not isinstance(text, str):
        raise ValueError("text must be a string.")

    now = int(time.time())
    out_tokens = _estimate_tokens(text)
    frames: list[bytes] = []

    if norm_path == "/v1/chat/completions":
        frames.append(_sse_frame({
            "id": tid,
            "object": "chat.completion.chunk",
            "created": now,
            "model": mdl,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
        }))
        if text:
            frames.append(_sse_frame({
                "id": tid,
                "object": "chat.completion.chunk",
                "created": now,
                "model": mdl,
                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
            }))
        frames.append(_sse_frame({
            "id": tid,
            "object": "chat.completion.chunk",
            "created": now,
            "model": mdl,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }))
        frames.append(_sse_frame("[DONE]"))
        return frames

    if norm_path == "/v1/responses":
        msg_id = f"msg_{tid}"
        in_progress_resp = {
            "id": tid,
            "object": "response",
            "created_at": now,
            "status": "in_progress",
            "model": mdl,
            "output": [],
        }
        completed_item = {
            "id": msg_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        completed_resp = {
            "id": tid,
            "object": "response",
            "created_at": now,
            "status": "completed",
            "model": mdl,
            "output": [completed_item],
            "output_text": text,
            "usage": {
                "input_tokens": 0,
                "output_tokens": out_tokens,
                "total_tokens": out_tokens,
            },
        }
        seq = 0

        def emit(event_name: str, payload: dict[str, Any]) -> None:
            nonlocal seq
            frames.append(_sse_frame({"type": event_name, "sequence_number": seq, **payload}, event=event_name))
            seq += 1

        emit("response.created", {"response": in_progress_resp})
        emit("response.in_progress", {"response": in_progress_resp})
        emit("response.output_item.added", {
            "output_index": 0,
            "item": {"id": msg_id, "type": "message", "status": "in_progress", "role": "assistant", "content": []},
        })
        emit("response.content_part.added", {
            "item_id": msg_id,
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        })
        if text:
            emit("response.output_text.delta", {
                "item_id": msg_id,
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            })
        emit("response.output_text.done", {
            "item_id": msg_id,
            "output_index": 0,
            "content_index": 0,
            "text": text,
        })
        emit("response.content_part.done", {
            "item_id": msg_id,
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": text, "annotations": []},
        })
        emit("response.output_item.done", {"output_index": 0, "item": completed_item})
        emit("response.completed", {"response": completed_resp})
        return frames

    if norm_path == "/v1/messages":
        frames.append(_sse_frame({
            "type": "message_start",
            "message": {
                "id": tid,
                "type": "message",
                "role": "assistant",
                "model": mdl,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        }, event="message_start"))
        frames.append(_sse_frame({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }, event="content_block_start"))
        if text:
            frames.append(_sse_frame({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            }, event="content_block_delta"))
        frames.append(_sse_frame({
            "type": "content_block_stop",
            "index": 0,
        }, event="content_block_stop"))
        frames.append(_sse_frame({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": out_tokens},
        }, event="message_delta"))
        frames.append(_sse_frame({
            "type": "message_stop",
        }, event="message_stop"))
        return frames

    seq = 1
    if text:
        frames.append(_sse_frame({
            "seq": seq,
            "turn_id": tid,
            "type": "turn.delta",
            "model": mdl,
            "delta": text,
        }, event="turn.delta", event_id=seq))
        seq += 1
    frames.append(_sse_frame({
        "seq": seq,
        "turn_id": tid,
        "type": "turn.completed",
        "model": mdl,
        "status": "completed",
        "text": text,
    }, event="turn.completed", event_id=seq))
    return frames


def error_event(path: str, turn_id: str, code: str, message: str) -> bytes:
    """Render a protocol-native SSE failure event (never disguised as a successful completion)."""
    norm_path = _require_path(path)
    tid = _require_non_empty_str(turn_id, "turn_id")
    err_code = _require_non_empty_str(code, "code")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string.")
    err_msg = message.strip()

    if norm_path == "/v1/chat/completions":
        return _sse_frame({
            "error": {
                "message": err_msg,
                "type": "server_error",
                "code": err_code,
                "turn_id": tid,
            }
        }, event="error")

    if norm_path == "/v1/responses":
        return _sse_frame({
            "type": "response.failed",
            "response": {
                "id": tid,
                "object": "response",
                "status": "failed",
                "error": {
                    "code": err_code,
                    "message": err_msg,
                },
            },
        }, event="response.failed")

    if norm_path == "/v1/messages":
        return _sse_frame({
            "type": "error",
            "turn_id": tid,
            "error": {
                "type": err_code,
                "code": err_code,
                "message": err_msg,
            },
        }, event="error")

    return _sse_frame({
        "turn_id": tid,
        "type": "turn.failed",
        "status": "failed",
        "error": {
            "code": err_code,
            "message": err_msg,
        },
    }, event="turn.failed")
