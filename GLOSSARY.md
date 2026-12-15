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

**BridgeGate**:
The readiness gate in `bridge/server.py` that holds submissions while Gemini Desktop is re-registering MCP tools (`register_in_flight`) or genuinely cold-starting after a relaunch, calibrated per-host against observed steady-state tool counts.
_Avoid_: startup delay, tool lock

**Submission Unknown**:
The intentional `verifying_delivery` status returned on a bound submit when the press succeeded but post-submit AX readback has not yet confirmed the new turn; callers poll rather than blindly resubmitting.
_Avoid_: submit failure, timeout error

**TCC Signing Identity**:
The host-specific code-signing certificate leaf SHA-1 and designated requirement (`identifier "local.gemini.desktop.bridge" and certificate leaf = H"..."`) that keeps macOS Accessibility permission intact across binary rebuilds.
_Avoid_: ad-hoc sign, dev cert

**Sync Cursor**:
The last message snapshot of a **Native Task** confirmed to have been delivered to its **ACP Thread**, used by `/sync` and **Auto-Sync Watch** to compute incremental replies without replaying history.
_Avoid_: read offset, history checkpoint

**Local Tool Loop**:
The emergency fallback text-protocol cycle inside a single **ACP Thread** turn—used only when native MCP (`terminal` / `task`) is unavailable or denied—where the bridge executes local `tool_call` blocks emitted by a **Native Task** and feeds `<tool_result>` back as internal **Bridge Turns** until a user-facing reply is produced.
_Avoid_: tool follow-up chain, agent loop

**Self-Healing Fallback**:
An internal recovery path executed automatically by the bridge—transparent to the user—to resolve a transient UI, scheduling, synchronization, or process fault without surfacing an error or asking the user to intervene.
_Avoid_: user fallback, error prompt, manual workaround

**Conversation Re-homing**:
Automatically opening a fresh **Native Task** (carrying compact recent context when prior replies exist) and re-pointing the existing **ACP Thread** binding to it when the original **Native Task** is missing from the sidebar/search or unreachable on a locked node in a multi-node pool.
_Avoid_: session reset, blind resend

**Pre-flight Sync**:
The lightweight reconciliation run automatically right before submitting a new user prompt in an **ACP Thread**, flushing any undelivered prior reply past the **Sync Cursor** and re-homing a missing **Native Task** so the user does not need a separate `/sync` turn.
_Avoid_: pre-check, prompt hook

**Hard Blocker**:
An unrecoverable external boundary (such as expired login, missing macOS Accessibility permission, a system security/keychain dialog, or a locked screen on a single-host setup with no healthy failover node) where the bridge must not auto-override and may surface at most one concise, plain-language action sentence to the **ACP Thread**.
_Avoid_: fatal error, verbose error message, troubleshooting guide
