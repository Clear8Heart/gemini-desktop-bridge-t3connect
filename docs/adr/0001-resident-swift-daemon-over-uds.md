# Merge Allow and Helper Execution into a Resident Swift Daemon over UDS

Cold-launching a fresh Swift `.app` helper via `/usr/bin/open -W -g -n` for every submit and poll adds multi-second latency per submission, triggers LaunchServices overhead under concurrent polling, and contends on cross-process locks against the `--allow-daemon` process. We merged confirmation scanning and UI execution into one resident Swift LaunchAgent (`--daemon`) serving requests over a `0600` Unix Domain Socket (`bridge.sock`) with coalesced sidebar observation, in-process priority scheduling, and graceful `SIGTERM` draining, falling back to `open -W -g -n` only when the daemon or keyboard event access is unavailable.

## Considered Options

- **Keep cold-launched helpers with file locks**: Simple process isolation, but preserves multi-second launch latency, lock contention, and O(N) AX tree scans across N concurrent tasks.
- **Resident Swift Daemon over UDS (chosen)**: Reuses the existing TCC Accessibility grant of the LaunchAgent process, eliminates LaunchServices startup overhead, enables `<5ms` high-priority preemption of Allow, and supports O(1) coalesced sidebar polling.

## Consequences

- Callers must never fall back to `open -W -g -n` after transmitting a `submit` request over UDS unless the daemon explicitly reports `may_have_submitted: false` before attempting submission.
- If macOS LaunchAgent context lacks `CGPreflightPostEventAccess()`, keyboard-dependent operations automatically fall back to the `open -W -g -n` helper path.
