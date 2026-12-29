"""Gemini legacy StreamGenerate driver running inside Ego's browser context.

The request stays inside the browser profile. Device-bound cookies and browser
network credentials are never exported to the Go Web2API process.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import re
import time

from web_errors import WebFailure

EGO_BIN = os.getenv("DESKTOP_ACP_EGO_BIN", os.path.expanduser("~/.local/bin/ego-browser"))
EGO_SPACE = os.getenv("DESKTOP_ACP_EGO_SPACE", "gemini-desktop-bridge")
MODEL_CONFIG = {
    "gemini-helium-task": ("56fdd199312815e2", 1),
    "gemini-neon-task": ("e6fa609c3fa255c0", 3),
    "gemini-carbon-task": ("95a4c0abcba24364", 8),
}


class EgoBrowserDriver:
    def __init__(self):
        self._lock = threading.RLock()
        self._process = None

    def _script(self, model, message, effort, timeout_ms):
        hex_id, mode = MODEL_CONFIG.get(model, MODEL_CONFIG["gemini-neon-task"])
        # The payload follows Web2API's verified legacy StreamGenerate layout.
        # The browser supplies cookies and any device-bound credentials itself.
        think = 2 if effort in {"high", "max"} else 4 if effort == "medium" and mode == 8 else 1
        template = r'''const crypto = await import("node:crypto");
const SPACE = __SPACE__;
const HEX_ID = __HEX_ID__;
const MODE = __MODE__;
const THINK = __THINK__;
const PROMPT = __PROMPT__;
const TIMEOUT = __TIMEOUT__;

async function getSpace() {{
  const spaces = await listTaskSpaces();
  const existing = spaces.find(s => s.name === SPACE && s.ownership !== "user");
  return existing ? await useTaskSpace(SPACE) : await createTaskSpace(SPACE, {{profileId: "Default"}});
}}
function varint(value) {{
  const out = [];
  while (value >= 128) {{ out.push((value & 127) | 128); value >>= 7; }}
  out.push(value); return out;
}}
function parseLegacy(body) {{
  const contents = [], thoughts = [], models = [];
  const lines = body.split("\\n");
  for (let i = 0; i + 1 < lines.length; i++) {{
    if (!/^\\d+$/.test(lines[i].trim())) continue;
    let outer;
    try {{ outer = JSON.parse(lines[++i]); }} catch {{ continue; }}
    const first = outer?.[0];
    if (!Array.isArray(first) || first[0] !== "wrb.fr" || typeof first[2] !== "string") continue;
    let inner;
    try {{ inner = JSON.parse(first[2]); }} catch {{ continue; }}
    const parts = inner?.[4];
    if (!Array.isArray(parts)) continue;
    for (const part of parts) {{
      if (!Array.isArray(part) || !Array.isArray(part[1])) continue;
      for (const item of part[1]) if (typeof item === "string" && item) contents.push(item);
    }}
    const p0 = parts[0];
    const thought = p0?.[37]?.[0]?.[0];
    if (typeof thought === "string" && thought) thoughts.push(thought);
    const model = inner.find?.(x => typeof x === "string" && /(?:Helium|Neon|Carbon|Hydrogen)(?: High)?/.test(x));
    if (model) models.push(model);
  }}
  return {{content: contents.at(-1) || "", reasoning: thoughts.sort((a,b) => b.length-a.length)[0] || "", model: models.find(x => /High/.test(x)) || models.at(-1) || ""}};
}}

const task = await getSpace();
const page = task.page("p1");
let navigationError = null;
for (let attempt = 0; attempt < 3; attempt++) {{
  try {{
    await page.goto("https://gemini.google.com/app", {{waitUntil: "domcontentloaded", timeout: 20000}});
    navigationError = null;
    break;
  }} catch (error) {{
    navigationError = error;
    try {{
      await page.reload({{waitUntil: "domcontentloaded", timeout: 20000}});
      if ((await page.url()).includes("gemini.google.com")) {{
        navigationError = null;
        break;
      }}
    }} catch {{}}
  }}
}}
if (navigationError) throw navigationError;
const app = {{ok: true, status: 200, body: await page.evaluate(() => document.documentElement.outerHTML)}};
const html = app.body;
const cookie = await page.evaluate(() => document.cookie);
const sapisid = (cookie.match(/(?:^|; )SAPISID=([^;]+)/) || [])[1] || "";
if (!sapisid) throw new Error("browser_sapisid_missing");
const timestamp = Math.floor(Date.now() / 1000);
const digest = crypto.createHash("sha1").update(`${{timestamp}} ${{sapisid}} https://gemini.google.com`).digest("hex");
const xsrf = (html.match(/"SNlM0e":"([^\\"]{{10,200}})"/) || [])[1] || "";
if (!xsrf) throw new Error("browser_xsrf_missing");
const bl = (html.match(/boq_gemini-web-uiserver_[^"' ]+/) || [])[0] || "boq_gemini-web-uiserver_20261218.13_p0";
const reqUUID = crypto.randomUUID();
const inner = Array(99).fill(null);
inner[0] = [PROMPT, 0, null, null, null, null, 0];
inner[1] = ["en"];
inner[2] = ["", "", "", null, null, null, null, null, null, ""];
inner[6] = [0]; inner[7] = 1; inner[10] = 1; inner[11] = 0; inner[17] = [[0]];
inner[18] = 0; inner[27] = 1; inner[30] = [4]; inner[41] = [1]; inner[49] = 40;
inner[53] = 0; inner[59] = reqUUID; inner[61] = []; inner[68] = 1; inner[79] = MODE;
inner[80] = THINK; inner[91] = 0; inner[96] = 1;
const form = new URLSearchParams({"f.req": JSON.stringify([null, JSON.stringify(inner)]), at: xsrf});
const modelHeader = JSON.stringify([1, null, null, null, HEX_ID, null, null, 0, [4,5,6,8], null, null, 1, null, null, MODE, THINK, crypto.randomUUID()]);
const sessionHeader = JSON.stringify([reqUUID, 1]);
const url = `https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl=${{encodeURIComponent(bl)}}&hl=en&_reqid=${{Date.now() % 1000000}}&rt=c`;
const response = await page.fetch(url, {{method: "POST", timeout: TIMEOUT, headers: {{
  "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
  "Authorization": `SAPISIDHASH ${{timestamp}}_${{digest}}`, "X-Same-Domain": "1", "X-Goog-AuthUser": "0",
  "x-goog-ext-73010989-jspb": "[0]", "x-goog-ext-73010990-jspb": "[0,0,0]",
  "x-goog-ext-525001261-jspb": modelHeader, "x-goog-ext-525005358-jspb": sessionHeader
}}, body: form.toString()}});
if (!response.ok) throw new Error("stream_http_" + response.status);
const parsed = parseLegacy(response.body);
console.log("__GWB_RESULT__" + JSON.stringify({{...parsed, requestedThink: THINK}}));
'''
        return (template.replace("\\\\", "\\").replace("{{", "{").replace("}}", "}")
                .replace("__SPACE__", json.dumps(EGO_SPACE))
                .replace("__HEX_ID__", json.dumps(hex_id))
                .replace("__MODE__", str(mode))
                .replace("__THINK__", str(think))
                .replace("__PROMPT__", json.dumps(message, ensure_ascii=False))
                .replace("__TIMEOUT__", str(timeout_ms)))

    def _run(self, script, timeout):
        proc = subprocess.Popen(
            [EGO_BIN, "nodejs"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        self._process = proc
        try:
            stdout, stderr = proc.communicate(script, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            raise WebFailure("web_browser_timeout", retry=True) from exc
        finally:
            with self._lock:
                if self._process is proc:
                    self._process = None
        result = None
        for line in reversed(stdout.splitlines()):
            if line.startswith("__GWB_RESULT__"):
                try:
                    result = json.loads(line[len("__GWB_RESULT__"):])
                except ValueError as exc:
                    raise WebFailure("web_browser_invalid_result") from exc
                break
        if proc.returncode != 0 or not isinstance(result, dict):
            detail = "ego_browser_failed"
            if "ERR_CONNECTION" in stderr or "net::ERR" in stderr:
                detail = "web_browser_unreachable"
            raise WebFailure(detail, retry=True)
        return result

    def complete(self, tid, model, message, effort, notify, cancelled, timeout_seconds=None):
        timeout = int(os.getenv("DESKTOP_ACP_EGO_TIMEOUT", "240"))
        if timeout_seconds is not None:
            timeout = min(timeout, max(1, int(timeout_seconds)))
        if cancelled():
            raise WebFailure("web_cancelled")
        result = None
        for attempt in range(2):
            try:
                result = self._run(self._script(model, message, effort, timeout * 1000), timeout + 20)
                break
            except WebFailure as exc:
                if exc.code != "web_browser_unreachable" or attempt:
                    raise
        if result is None:
            raise WebFailure("web_browser_unreachable", retry=True)
        if cancelled():
            raise WebFailure("web_cancelled")
        content = str(result.get("content") or "").strip()
        if not content:
            raise WebFailure("web_browser_empty_response")
        reasoning = str(result.get("reasoning") or "")
        if notify:
            if reasoning:
                notify({"reasoning_content": reasoning})
            notify({"content": content})
        return {"content": content, "reasoning_content": reasoning, "tool_calls": [],
                "browser_thinking_observed": "High" in str(result.get("model") or "") or bool(reasoning),
                "browser_model": result.get("model") or ""}

    def complete_with_mcp(self, tid, model, message, effort, notify, cancelled, tools, owners):
        deadline = time.monotonic() + int(os.getenv("DESKTOP_ACP_EGO_MCP_TIMEOUT", "600"))
        messages = [{'role': 'user', 'content': message}]
        call_counts = {}
        while True:
            if cancelled():
                raise WebFailure("web_cancelled")
            if time.monotonic() >= deadline:
                raise WebFailure("web_mcp_tool_loop_timeout", retry=True)
            definitions = json.dumps(tools, ensure_ascii=False, separators=(',', ':'))
            try:
                from api_web import MCP_CONTEXT_MAX_BYTES, _compact_mcp_messages
                compacted_messages = _compact_mcp_messages(
                    messages,
                    max_bytes=max(
                        16 * 1024,
                        MCP_CONTEXT_MAX_BYTES - len(definitions.encode('utf-8')) - 64 * 1024,
                    ),
                )
            except (ImportError, ValueError, TypeError):
                compacted_messages = messages
            transcript = []
            for item in compacted_messages:
                role = item.get('role')
                content = str(item.get('content') or '')
                if role == 'user':
                    transcript.append('User:\n' + content)
                elif role == 'assistant':
                    transcript.append('Assistant:\n' + content)
                elif role == 'tool':
                    transcript.append('Tool result (' + str(item.get('name') or '') + '):\n' + content)
            prompt = (
                '[System instruction] You have access to the following tools. '
                'When a tool is needed, reply with exactly one fenced block in this format and no other prose.\n'
                '```tool_call\n{"name":"tool_name","arguments":{}}\n```\n'
                'Available tools:\n' + definitions + '\n\n' + '\n\n'.join(transcript) +
                '\n\nContinue the task from the transcript. Do not repeat a successful identical call.'
            )
            result = self.complete(
                tid, model, prompt, effort, notify, cancelled,
                timeout_seconds=max(1, int(deadline - time.monotonic())),
            )
            content = result['content']
            match = re.search(r'```tool_call\s*\n?(\{.*?\})\s*```', content, re.S)
            if not match:
                return result
            try:
                call = json.loads(match.group(1))
                name = str(call.get('name') or '')
                arguments = call.get('arguments') if isinstance(call.get('arguments'), dict) else {}
            except (TypeError, ValueError):
                return result
            owner = owners.get(name)
            if owner is None:
                raise WebFailure('web_mcp_unknown_tool')
            if cancelled():
                raise WebFailure("web_cancelled")
            if time.monotonic() >= deadline:
                raise WebFailure("web_mcp_tool_loop_timeout", retry=True)
            call_key = json.dumps({'name': name, 'arguments': arguments}, ensure_ascii=False, sort_keys=True, default=str)
            if call_key in call_counts:
                tool_result = {
                    'isError': True,
                    'content': [{'type': 'text', 'text': 'Repeated identical tool call detected. Use the existing result and continue with a different action.'}],
                }
            else:
                call_counts[call_key] = True
                tool_result = owner.call_with_retry(name, arguments)
            messages.append({'role': 'assistant', 'content': content})
            messages.append({'role': 'tool', 'name': name,
                             'content': json.dumps(tool_result, ensure_ascii=False, default=str)})

    def cancel(self, _tid):
        with self._lock:
            if self._process is not None:
                try:
                    self._process.terminate()
                except OSError:
                    pass

    def available(self):
        return os.path.isfile(EGO_BIN) and os.access(EGO_BIN, os.X_OK)
