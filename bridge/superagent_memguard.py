#!/usr/bin/env python3
"""SuperAgent Subagent Memory Guard: low-memory prompt generator, runtime heap/thread
caps, and macOS/POSIX hard process-group RSS enforcement (default 1024 MB / 1 GB).

Pure stdlib Python 3.9+. Can be imported as a module or invoked directly as a CLI
wrapper around any heavy subagent build/test/script command:

    python3 superagent_memguard.py --limit-mb 1024 -- pytest -q
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Mapping, Sequence


DEFAULT_SUBAGENT_MEMORY_MB = 1024
MIN_SUBAGENT_MEMORY_MB = 128
MAX_SUBAGENT_MEMORY_MB = 4096
OOM_EXIT_CODE = 137
TIMEOUT_EXIT_CODE = 124
MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # Cap in-memory stdout/stderr capture at 2 MB per stream

MEMGUARD_INSTALL_PATH = (
    '$HOME/Library/Application Support/Gemini Desktop Bridge/superagent_memguard.py'
)
MEMORY_PROMPT_MARKER = "Memory Budget & Hard Limit"

_NODE_OLD_SPACE_RE = re.compile(r"--max-old-space-size=(\d+)")


def normalize_memory_limit_mb(value: int | str | None, *, default: int = DEFAULT_SUBAGENT_MEMORY_MB) -> int:
    """Validate and clamp a subagent memory limit (MB) into [128, 4096]."""
    if value is None or value == "":
        return default
    try:
        mb = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid max_memory_mb: {value!r}") from exc
    if mb < MIN_SUBAGENT_MEMORY_MB or mb > MAX_SUBAGENT_MEMORY_MB:
        raise ValueError(
            f"max_memory_mb must be between {MIN_SUBAGENT_MEMORY_MB} and {MAX_SUBAGENT_MEMORY_MB}, got {mb}"
        )
    return mb


def compute_heap_cap_mb(max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB) -> int:
    """Leave 25% headroom for native/runtime overhead so V8/Go heaps stay under the hard RSS cap."""
    limit = normalize_memory_limit_mb(max_memory_mb)
    return max(128, int(limit * 0.75))


def build_low_memory_env(
    base_env: Mapping[str, str] | None = None,
    *,
    max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB,
) -> dict[str, str]:
    """Return an environment dict with strict heap, thread-pool, and allocator memory caps."""
    limit = normalize_memory_limit_mb(max_memory_mb)
    heap_mb = compute_heap_cap_mb(limit)
    env = dict(os.environ if base_env is None else base_env)

    # Cap Node.js V8 old-space size (clamp down if an existing larger value is set).
    existing_node_opts = str(env.get("NODE_OPTIONS") or "").strip()
    m = _NODE_OLD_SPACE_RE.search(existing_node_opts)
    if m:
        cur = int(m.group(1))
        if cur > heap_mb:
            existing_node_opts = _NODE_OLD_SPACE_RE.sub(f"--max-old-space-size={heap_mb}", existing_node_opts)
    else:
        existing_node_opts = f"{existing_node_opts} --max-old-space-size={heap_mb}".strip()
    env["NODE_OPTIONS"] = existing_node_opts

    env["SUPERAGENT_MAX_MEMORY_MB"] = str(limit)
    env["GOMEMLIMIT"] = f"{heap_mb}MiB"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MALLOC_ARENA_MAX"] = "2"
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["VECLIB_MAXIMUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["RAYON_NUM_THREADS"] = "2"
    env["UV_THREADPOOL_SIZE"] = "2"
    env["CARGO_BUILD_JOBS"] = "1"
    env.setdefault("MAKEFLAGS", "-j1")
    return env


MAX_CONSECUTIVE_SAMPLE_FAILURES = 5


def _pgid_rss_kb_checked(pgid: int) -> tuple[int, bool]:
    """Return ``(rss_kb, ok)`` for process group ``pgid`` using ``ps``."""
    if pgid <= 0:
        return 0, True
    try:
        proc = subprocess.run(
            ["ps", "-o", "pgid=,rss=", "-ax"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except Exception:
        return 0, False
    if proc.returncode != 0:
        return 0, False
    total_kb = 0
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            row_pgid = int(parts[0])
            row_rss = int(parts[1])
        except ValueError:
            continue
        if row_pgid == pgid and row_rss > 0:
            total_kb += row_rss
    return total_kb, True


def pgid_rss_kb(pgid: int) -> int:
    """Return aggregate resident set size (KB) across all processes in process group ``pgid``."""
    kb, _ = _pgid_rss_kb_checked(pgid)
    return kb


def _terminate_process_group(pgid: int, *, grace_sec: float = 0.5) -> None:
    """Send SIGTERM then SIGKILL to an entire process group."""
    if pgid <= 0:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        pass
    deadline = time.monotonic() + max(0.05, grace_sec)
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except Exception:
            break
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        pass


@dataclass(frozen=True)
class MemoryGuardedResult:
    """Outcome of a hard memory-guarded subprocess execution."""

    returncode: int
    stdout: str
    stderr: str
    peak_rss_mb: float
    limit_mb: int
    oom_killed: bool = False
    timed_out: bool = False


def run_with_memory_limit(
    cmd: str | Sequence[str],
    *,
    max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    shell: bool = False,
    timeout_sec: float | None = None,
    poll_interval_sec: float = 0.2,
    rss_reader: Callable[[int], int] | None = None,
) -> MemoryGuardedResult:
    """Execute ``cmd`` in an isolated process group with a hard RSS limit in MB."""
    limit_mb = normalize_memory_limit_mb(max_memory_mb)
    limit_kb = limit_mb * 1024
    child_env = build_low_memory_env(env, max_memory_mb=limit_mb)
    reader_fn = rss_reader or pgid_rss_kb

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=child_env,
        shell=shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pgid = proc.pid

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_truncated = False
    err_truncated = False

    def _drain(stream, bucket: list[bytes], is_err: bool) -> None:
        nonlocal out_truncated, err_truncated
        if stream is None:
            return
        total = 0
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if total < MAX_CAPTURE_BYTES:
                    keep = chunk[: MAX_CAPTURE_BYTES - total]
                    bucket.append(keep)
                    total += len(keep)
                    if len(keep) < len(chunk):
                        if is_err:
                            err_truncated = True
                        else:
                            out_truncated = True
                else:
                    if is_err:
                        err_truncated = True
                    else:
                        out_truncated = True
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, False), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, True), daemon=True)
    t_out.start()
    t_err.start()

    peak_kb = 0
    oom_killed = False
    timed_out = False
    sample_failed = False
    consecutive_sample_failures = 0
    forwarded_signal: int | None = None
    t0 = time.monotonic()
    sleep_step = max(0.05, min(float(poll_interval_sec), 1.0))

    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    prev_sigint = None

    def _on_signal(signum, _frame) -> None:
        nonlocal forwarded_signal
        forwarded_signal = signum
        _terminate_process_group(pgid)

    if is_main_thread:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    try:
        while True:
            rc = proc.poll()
            if rss_reader is None:
                cur_kb, sample_ok = _pgid_rss_kb_checked(pgid)
            else:
                try:
                    cur_kb = int(rss_reader(pgid) or 0)
                    sample_ok = True
                except Exception:
                    cur_kb = 0
                    sample_ok = False

            if sample_ok:
                consecutive_sample_failures = 0
            else:
                consecutive_sample_failures += 1

            if cur_kb > peak_kb:
                peak_kb = cur_kb
            if rc is not None:
                break
            if consecutive_sample_failures >= MAX_CONSECUTIVE_SAMPLE_FAILURES:
                sample_failed = True
                _terminate_process_group(pgid)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            if cur_kb > limit_kb:
                oom_killed = True
                _terminate_process_group(pgid)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            if timeout_sec is not None and (time.monotonic() - t0) >= float(timeout_sec):
                timed_out = True
                _terminate_process_group(pgid)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            time.sleep(sleep_step)
    except BaseException:
        _terminate_process_group(pgid)
        try:
            proc.wait(timeout=3.0)
        except Exception:
            pass
        raise
    finally:
        # Clean up any surviving grandchild processes in the same process group.
        _terminate_process_group(pgid)
        if is_main_thread:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)

    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    if out_truncated:
        stdout += "\n[SUPERAGENT_MEMGUARD] stdout truncated at 2 MB cap."
    if err_truncated:
        stderr += "\n[SUPERAGENT_MEMGUARD] stderr truncated at 2 MB cap."

    peak_mb = round(peak_kb / 1024.0, 1)
    if sample_failed:
        note = (
            f"[SUPERAGENT_MEMGUARD] Warning: {consecutive_sample_failures} consecutive RSS sampling "
            f"failures (ps unavailable); terminating process group (fail-closed)."
        )
        stderr = f"{stderr.rstrip()}\n{note}".strip()
        returncode = OOM_EXIT_CODE
    elif oom_killed:
        note = (
            f"[SUPERAGENT_OOM_GUARD] Process group exceeded hard RSS limit {limit_mb} MB "
            f"(peak {peak_mb:.1f} MB); terminated."
        )
        stderr = f"{stderr.rstrip()}\n{note}".strip()
        returncode = OOM_EXIT_CODE
    elif timed_out:
        note = f"[SUPERAGENT_MEMGUARD] Process group timed out after {timeout_sec}s; terminated."
        stderr = f"{stderr.rstrip()}\n{note}".strip()
        returncode = TIMEOUT_EXIT_CODE
    elif forwarded_signal is not None:
        returncode = 128 + int(forwarded_signal)
    else:
        returncode = int(proc.returncode if proc.returncode is not None else 0)

    return MemoryGuardedResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        peak_rss_mb=peak_mb,
        limit_mb=limit_mb,
        oom_killed=oom_killed,
        timed_out=timed_out,
    )


def render_low_memory_prompt_section(max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB) -> str:
    """Render the mandatory low-memory & hard RSS cap guardrail block for every subagent prompt."""
    limit = normalize_memory_limit_mb(max_memory_mb)
    heap_mb = compute_heap_cap_mb(limit)
    return "\n".join(
        [
            f"## {MEMORY_PROMPT_MARKER} (MANDATORY — <= {limit} MB)",
            f"- **Hard RAM Cap**: Keep total child process-tree RSS strictly <= **{limit} MB (1 GB)** at all times.",
            "- **Minimal Context & I/O**: Never load full large files, logs, build artifacts, or binaries into memory. Use targeted `rg`/`grep`, `sed -n`, `head`/`tail`, and narrow line-range reads; keep intermediate output concise.",
            "- **Single-Worker Execution**: Disable parallel test/build fan-out (e.g. `pytest -n 0`, `vitest --maxWorkers=1`, `jest --runInBand`, `cargo test -j 1`, `make -j1`, `OMP_NUM_THREADS=1`).",
            "- **No Heavy Daemons / Leaks**: Do not spawn headless browsers, Electron, Docker, or redundant language servers unless explicitly required; terminate any background child processes before finishing.",
            f"- **Hard-Limit Wrapper (REQUIRED for tests/builds/scripts)**: Run heavy commands through the 1 GB RSS watchdog with heap caps:",
            f'  `NODE_OPTIONS="--max-old-space-size={heap_mb}" GOMEMLIMIT="{heap_mb}MiB" python3 "{MEMGUARD_INSTALL_PATH}" --limit-mb {limit} -- <command>`',
        ]
    )


def ensure_low_memory_prompt(prompt: str, *, max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB) -> str:
    """Idempotently append the low-memory guardrail block to ``prompt`` if not already present."""
    text = str(prompt or "")
    if MEMORY_PROMPT_MARKER in text or "superagent_memguard.py" in text:
        return text
    section = render_low_memory_prompt_section(max_memory_mb)
    return f"{text.rstrip()}\n\n{section}\n" if text.strip() else section


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a command in a process group with a hard RSS memory cap (default 1024 MB)."
    )
    parser.add_argument(
        "--limit-mb",
        type=int,
        default=DEFAULT_SUBAGENT_MEMORY_MB,
        help="Hard process-group RSS memory limit in MB (default: 1024)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional timeout in seconds",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.2,
        help="RSS polling interval in seconds (default: 0.2)",
    )
    parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Command to execute (prefix with --)",
    )
    args = parser.parse_args(argv)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("Missing command to execute after '--'")

    res = run_with_memory_limit(
        cmd,
        max_memory_mb=args.limit_mb,
        timeout_sec=args.timeout,
        poll_interval_sec=args.poll_interval,
    )
    if res.stdout:
        sys.stdout.write(res.stdout)
        sys.stdout.flush()
    if res.stderr:
        sys.stderr.write(res.stderr)
        if not res.stderr.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
