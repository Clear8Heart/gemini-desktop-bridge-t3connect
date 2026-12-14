# Make `/sync` Actively Reconcile and Auto-Resend Unlanded Turns

`/sync` previously acted as a passive read-only check that returned a dead-end "Check Gemini before retrying" message whenever a **Bridge Turn** entered **Submission Unknown** or failed. That broke remote mobile workflows where the user cannot inspect Gemini Desktop directly. `/sync` now performs live reconciliation against the **Native Task**: it reads current UI state first, automatically resends the exact unlanded payload (at most once per `/sync`) when the **Native Task** is confirmed `ready` without that turn in history, automatically continues/recovers when the turn landed but stopped or errored, and forwards `user_input_required` prompts via elicitation. When the bridge cannot read the live **Native Task** (locked screen, missing window, AX timeout, or `conversation_not_found`), `/sync` refuses to blind-resend and returns a Chinese diagnostic summary instead.

## Considered Options

- **Keep bare `/sync` strictly read-only and require `/sync retry`**: Maximizes safety against duplicate sends, but forces a two-step manual loop on mobile for the most common recovery path.
- **Unconditionally resend on any failed or unknown turn**: Simplest to implement, but risks duplicate messages and corrupted conversation context when Gemini is still running or temporarily unreadable.
- **Live-verified auto-resend with blind-state refusal and single-attempt cap (chosen)**: Eliminates the manual two-step retry when live history proves the turn never landed, while preserving idempotency whenever Gemini is running or unreadable.

## Consequences

- Failed or unconfirmed **Bridge Turns** must retain staged attachment directories until a subsequent turn succeeds or expires so auto-resend and `/sync retry` remain lossless.
- All `/sync` status, recovery, and diagnostic messages are emitted in Chinese for mobile readability.
- When `/sync` observes a live `running` **Native Task** (even without an active `TRACKING_STATES` bridge task, e.g., after a manual follow-up in `Gemini.app` or a detached/timed-out task), it keeps the T3 Code turn in native `in_progress` state via `tool_call_update` until Gemini settles and delivers the delta reply. Cancelling in T3 Code detaches cleanly without stopping the **Native Task** and arms **Auto-Sync Watch**.
- **Auto-Sync Watch** (`--watch-daemon`) stays resident in local mode and reconciles all bound conversations visible in **Bridge Daemon** `sidebar-status`: when a bound **Native Task** is `running`/`attention` (or transitions to finished) while its **ACP Thread** is idle, it dispatches `t3 thread send <thread> "/sync"` once per episode so T3 Code's native status stays aligned.
