import fcntl
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import gemini_watchdog  # noqa: E402
import pool_failover  # noqa: E402
import pool_state  # noqa: E402
import pool_transport  # noqa: E402
import remote_acp  # noqa: E402


class _FakePipe:
    def __init__(self, lines=()):
        self._lines = list(lines)
        self.closed = False

    def __iter__(self):
        return iter(self._lines)

    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, *, wait_raises=False):
        self.stdin = _FakePipe()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.wait_raises = wait_raises
        self.terminated = False
        self.killed = False
        self._rc = None

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self._rc = -9

    def wait(self, timeout=None):
        if self.wait_raises and not self.killed:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        self._rc = -15 if self._rc is None else self._rc
        return self._rc


class TestBugloopWave2Pool(unittest.TestCase):
    def test_pool_worker_write_does_not_hold_state_lock(self):
        node = pool_state.NodeConfig(id="n1", hosts=["local"], is_local=True)
        router = mock.Mock()
        worker = pool_transport.PoolWorker(node, router)
        proc = _FakeProc()
        worker.proc = proc
        worker.alive = True

        entered_write = threading.Event()
        release_write = threading.Event()
        state_lock_acquired = threading.Event()

        def blocking_write(_stream, _data):
            entered_write.set()
            release_write.wait(timeout=2.0)

        with mock.patch.object(remote_acp, "write_line", side_effect=blocking_write):
            t = threading.Thread(target=worker.send, args=({"jsonrpc": "2.0", "id": 1, "method": "ping"},))
            t.start()
            self.assertTrue(entered_write.wait(timeout=1.0))

            def grab_state_lock():
                with worker.lock:
                    state_lock_acquired.set()

            t2 = threading.Thread(target=grab_state_lock)
            t2.start()
            self.assertTrue(state_lock_acquired.wait(timeout=1.0), "worker.lock was held during write_line")
            release_write.set()
            t.join(timeout=2.0)
            t2.join(timeout=2.0)

    def test_pool_worker_concurrent_ensure_started_sends_single_init(self):
        node = pool_state.NodeConfig(id="n1", hosts=["local"], is_local=True)
        router = mock.Mock()
        written_inits = []
        write_gate = threading.Event()

        class _InitProc:
            def __init__(self):
                self.stdin = _FakePipe()
                self.stdout = self._gen()
                self.stderr = _FakePipe()
                self._rc = None

            def _gen(self):
                self._ready = write_gate.wait(timeout=2.0)
                if written_inits:
                    yield json.dumps({"jsonrpc": "2.0", "id": written_inits[0], "result": {}}).encode("utf-8") + b"\n"

            def poll(self):
                return self._rc

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

            def wait(self, timeout=None):
                self._rc = -15 if self._rc is None else self._rc
                return self._rc

        def fake_popen(*_a, **_kw):
            return _InitProc()

        def capture_write(_stream, data):
            msg = json.loads(data)
            if msg.get("method") == "initialize":
                written_inits.append(msg["id"])

        worker = pool_transport.PoolWorker(node, router, popen=fake_popen)
        errors = []

        def caller():
            try:
                worker.ensure_started({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            except Exception as err:
                errors.append(err)

        with mock.patch.object(remote_acp, "write_line", side_effect=capture_write):
            threads = [threading.Thread(target=caller) for _ in range(3)]
            for t in threads:
                t.start()
            time.sleep(0.15)
            write_gate.set()
            for t in threads:
                t.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(written_inits), 1)
        self.assertTrue(worker.initialized)

    def test_pool_worker_terminate_kills_and_closes_streams(self):
        node = pool_state.NodeConfig(id="n1", hosts=["local"], is_local=True)
        worker = pool_transport.PoolWorker(node, mock.Mock())
        proc = _FakeProc(wait_raises=True)
        worker.proc = proc
        worker.alive = True
        worker.terminate()
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertTrue(proc.stdin.closed)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)

    def test_remote_tunnel_write_lock_and_stale_stdout_ignored(self):
        opts = mock.Mock(host="h", ssh="ssh", port=None, fallback_local_acp=None)
        tunnel = remote_acp.RemoteTunnel(opts)
        old_child = _FakeProc()
        old_child.stdout = _FakePipe([b'{"jsonrpc":"2.0","id":9,"result":{}}\n'])
        new_child = _FakeProc()
        tunnel.child = new_child

        with mock.patch.object(tunnel, "_track_response") as track:
            tunnel._stdout_loop(old_child)
            track.assert_not_called()

        entered_write = threading.Event()
        release_write = threading.Event()
        lock_ok = threading.Event()

        def blocking_write(_stream, _data):
            entered_write.set()
            release_write.wait(timeout=2.0)

        old_stdin = sys.stdin
        sys.stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        try:
            with mock.patch.object(remote_acp, "write_line", side_effect=blocking_write):
                with mock.patch.object(tunnel, "_prepare_request", side_effect=lambda r: r):
                    t = threading.Thread(target=tunnel._stdin_loop)
                    t.start()
                    self.assertTrue(entered_write.wait(timeout=1.0))

                    def grab():
                        with tunnel.lock:
                            lock_ok.set()

                    t2 = threading.Thread(target=grab)
                    t2.start()
                    self.assertTrue(lock_ok.wait(timeout=1.0), "tunnel.lock was held during write_line")
                    release_write.set()
                    t.join(timeout=2.0)
                    t2.join(timeout=2.0)
        finally:
            sys.stdin = old_stdin

    def test_record_sticky_ignores_older_timestamp_update(self):
        with tempfile.TemporaryDirectory() as td:
            store = pool_state.PoolStateStore(Path(td) / "pool.sqlite3")
            store.record_sticky(["k1"], "lamac", preferred_node="lamac", updated_at=200.0)
            store.record_sticky(["k1"], "win-mac", preferred_node="win-mac", updated_at=150.0)
            row = store.lookup_sticky(["k1"])
            self.assertEqual(row["node_id"], "lamac")
            self.assertEqual(row["preferred_node"], "lamac")
            self.assertEqual(row["updated_at"], 200.0)

    def test_failover_probe_timeout_uses_daemon_thread(self):
        started = threading.Event()
        blocker = threading.Event()
        captured_daemon = []

        def slow_probe(_sid):
            captured_daemon.append(threading.current_thread().daemon)
            started.set()
            blocker.wait(timeout=5.0)
            return {"status": "completed"}

        try:
            res = pool_failover.verify_origin_before_goal_failover(slow_probe, "s1", timeout_s=0.1)
            self.assertEqual(res["reason"], "origin_probe_timeout")
            self.assertTrue(started.wait(timeout=1.0))
            self.assertEqual(captured_daemon, [True])
        finally:
            blocker.set()

    def test_watchdog_nudge_peek_vs_consume_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            support = Path(td)
            nudge_file = support / "watchdog-nudge.json"
            now = 1000.0
            nudge_file.write_text(json.dumps({"ts": now, "reason": "manual"}), encoding="utf-8")
            data = gemini_watchdog.peek_nudge(support, now=now + 10.0)
            self.assertIsNotNone(data)
            self.assertTrue(nudge_file.is_file(), "peek_nudge must not delete fresh nudge")
            gemini_watchdog.consume_nudge(support)
            self.assertFalse(nudge_file.exists())

            nudge_file.write_text(json.dumps({"ts": now - 500.0}), encoding="utf-8")
            self.assertIsNone(gemini_watchdog.peek_nudge(support, now=now, max_age_s=120.0))
            self.assertFalse(nudge_file.exists(), "expired nudge must be deleted")

            nudge_file.write_text("{corrupt", encoding="utf-8")
            self.assertIsNone(gemini_watchdog.peek_nudge(support, now=now))
            self.assertFalse(nudge_file.exists(), "corrupt nudge must be deleted")

            marker = gemini_watchdog.write_restarting_marker("test", support_dir=support)
            self.assertTrue(marker.is_file())
            self.assertEqual(list(support.glob("*.tmp")), [])

    def test_watchdog_run_once_flock_prevents_concurrent_run(self):
        with tempfile.TemporaryDirectory() as td:
            support = Path(td)
            lock_path = support / "watchdog.lock"
            with mock.patch.object(gemini_watchdog.server, "SUPPORT", support):
                with mock.patch.object(gemini_watchdog, "STOP_FILE", support / "STOP"):
                    with lock_path.open("a+", encoding="utf-8") as fh:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        res = gemini_watchdog.run_once(dry_run=False)
                        self.assertEqual(res, {"action": "noop", "reason": "already_running"})

    def test_watchdog_ps_uses_lc_all_c_and_bootstrap_retries(self):
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / "bin"
            binary.write_text("x", encoding="utf-8")
            seen_env = {}

            def fake_run(cmd, **kwargs):
                seen_env["env"] = kwargs.get("env")
                return mock.Mock(returncode=0, stdout="Fri Dec 18 10:00:00 2026\n", stderr="")

            with mock.patch.object(gemini_watchdog.subprocess, "run", side_effect=fake_run):
                gemini_watchdog.is_bridge_daemon_binary_stale({"pid": 42}, binary_path=binary)
            self.assertEqual(seen_env["env"]["LC_ALL"], "C")

            calls = []
            logs = []

            def fake_boot(cmd, **kwargs):
                calls.append(cmd)
                if "bootstrap" in cmd and sum(1 for c in calls if "bootstrap" in c) == 1:
                    return mock.Mock(returncode=1, stdout="", stderr="transient failure")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(gemini_watchdog.subprocess, "run", side_effect=fake_boot):
                with mock.patch.object(gemini_watchdog, "maintain_offline_chat_store"):
                    with mock.patch.object(gemini_watchdog, "write_restarting_marker"):
                        with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append):
                            with mock.patch.object(gemini_watchdog.os, "kill", side_effect=ProcessLookupError):
                                with mock.patch.object(gemini_watchdog.time, "sleep"):
                                    gemini_watchdog.restart_gemini(99999, launcher="maclator", reason="test")
            boot_cmds = [c for c in calls if "bootstrap" in c]
            self.assertEqual(len(boot_cmds), 2)
            self.assertTrue(any("transient failure" in msg for msg in logs))


if __name__ == "__main__":
    unittest.main()
