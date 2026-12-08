# Gemini Desktop Bridge

Bridges local MCP and ACP clients, such as T3 Code, with the signed-in macOS Gemini Desktop application.

## Language

**Native Task**:
A distinct task conversation in Gemini Desktop's sidebar with its own history, model selection, and folder access.
_Avoid_: task ID, session, thread

**Bridge Turn**:
A single prompt submission and its end-to-end observation and reply delivery lifecycle inside a **Native Task** or regular chat.
_Avoid_: task, request, job

**ACP Thread**:
A T3 Code thread mapped to at most one **Native Task**, forwarding prompts, user questions, and replies over ACP.
_Avoid_: native session, conversation

**Bridge Daemon**:
The long-lived local background service that owns Gemini Desktop UI coordination, automatic confirmation, and shared sidebar observation across callers.
_Avoid_: helper, allow daemon, background script

**Auto-Sync Watch**:
A background subscription that detects completed replies in a **Native Task** and delivers them to its **ACP Thread** when no prompt is actively waiting.
_Avoid_: sync agent, poller
