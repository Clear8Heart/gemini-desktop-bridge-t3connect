# Autonomous `/sync` Self-Healing, Inline Elicitation, and Pre-flight Reconciliation

ADR-0004 made `/sync` actively reconcile live **Native Task** state and auto-resend confirmed-unlanded **Bridge Turns**, while still stopping for manual user intervention on five recurring boundaries: missing conversations (`conversation_not_found`), mid-turn `attention_required` cards discovered during `/sync`, first-turn `submission_unconfirmed` without a captured `binding_id`, partial-tail `history_gap` reads (`landed is None`), and transient `helper_busy` / multi-node `screen_locked` failures.

We extend **Self-Healing Fallback** across all five boundaries while keeping **ADR-0004**'s idempotency guardrail intact:

1. **Conversation Re-homing** (`conversation_not_found`): When a bound **Native Task** cannot be found in sidebar or search and the latest **Bridge Turn** is undelivered/failed (or `/sync retry` is issued), open a fresh **Native Task** (verbatim prompt on a failed first turn; compact recent-history handoff when prior assistant replies exist) and re-point the existing `binding_id` to the new `conversation_id`.
2. **Pre-flight Sync** on `session/prompt`: Before submitting a new prompt in a bound **ACP Thread**, flush any undelivered completed reply or unsynced assistant delta past the **Sync Cursor** (with a clear divider) and continue submitting the new prompt in the same turn; if submission hits `conversation_not_found`, re-home the existing `binding_id` in place instead of creating an orphan binding.
3. **Inline `attention_required` Elicitation on `/sync`**: When `/sync` or `/sync retry` observes a bridgeable Gemini confirmation/input card (`user_input_required` or an active tracked task awaiting input), forward it to the **ACP Thread** via the same elicitation bridge used during normal polling and continue tracking to completion. Non-bridgeable OS dialogs (Keychain, TCC) remain a one-line **Hard Blocker**.
4. **First-Turn `submission_unconfirmed` Claim & Resend**: When a first **Bridge Turn** has no `binding_id` or `conversation_id`, call `server.get_result(..., force_lookup=True)` (which uses `marker` + `captureConversation: True`) to claim any newly created **Native Task** rather than brittle prompt text matching; if still uncaptured and the window is idle, auto-resend once.
5. **Deep `history_gap` Verification, Busy Background Handoff, and Multi-Node `screen_locked` Failover**:
   - On `history_gap` with `landed is None`, run one automatic scroll-reveal deep read + relaxed head/tail fingerprint check before refusing blind resend.
   - On exhausted transient `helper_busy` / `window_busy`, arm **Auto-Sync Watch** and return a concise background-tracking notice instead of asking the user to retry manually.
   - In multi-node `acp_pool`, when a bound node is `screen_locked` during `/sync`, keep casual read-only `/sync` checks non-disruptive if nothing is pending, but fail over and re-home to a healthy peer when there is an active/failed turn or on `/sync retry`.

## Considered Options

- **Keep `/sync` as a manual diagnostic tool for all five edge cases**: Lowest code complexity, but repeatedly forces users on mobile or remote T3 Code threads to switch to the Mac or issue manual `/sync retry` loops.
- **Unconditionally resend or migrate on every unreadable state**: Eliminates all diagnostics, but violates idempotency on `history_gap` and needlessly clones completed conversations when a node is momentarily locked.
- **Targeted Self-Healing Fallback with idempotency & Hard Blocker boundaries (chosen)**: Automates every safe recovery path—reusing `captureConversation`, elicitation, **Auto-Sync Watch**, and `acp_pool` failover—while refusing blind resends when landing remains genuinely unknown and never auto-overriding OS **Hard Blockers**.

## Consequences

- `GLOSSARY.md` adds **Conversation Re-homing** and **Pre-flight Sync**, and narrows `screen_locked` as a **Hard Blocker** to single-host setups without a healthy failover peer.
- `/sync` and `session/prompt` share consistent re-homing semantics so `binding_id` remains stable for the owning **ACP Thread**.
- Transient window contention no longer dead-ends `/sync`; **Auto-Sync Watch** delivers the reply automatically once the **Bridge Daemon** queue clears.
