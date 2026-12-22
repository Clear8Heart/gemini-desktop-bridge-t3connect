#!/usr/bin/env python3
"""Regression tests for DaemonWatchStream coalescing, watch identity sync, live-track authority, and watchdog FDs."""

import json
import socket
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

import acp  # noqa: E402
import acp_sync  # noqa: E402
import gemini_watchdog as wd  # noqa: E402
import server  # noqa: E402


class WatchStreamRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def _make_pair_stream(self):
        client_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        client_sock.setblocking(False)
        stream = object.__new__(server.DaemonWatchStream)
        stream.conv_id = "sidebar.conversation.c_test1"
        stream._sock = client_sock
        stream._buf = bytearray()
        stream.closed = False
        stream._eof = False
        self.addCleanup(stream.close)
        self.addCleanup(peer_sock.close)
        return stream, peer_sock

    def test_watch_stream_coalesces_queued_burst_to_latest_valid_snapshot(self):
        stream, peer = self._make_pair_stream()
        burst = [
            {"event": "snapshot", "status": "ready", "version": 1, "payload": {"status": "conversation_not_found"}},
            {"event": "snapshot", "status": "ready", "version": 2, "payload": {"status": "running", "phase": "generating"}},
            # A later rejected snapshot must not overwrite an earlier valid running snapshot.
            {"event": "snapshot", "status": "ready", "version": 3, "payload": {"status": "conversation_not_found"}},
            {"event": "heartbeat", "status": "unchanged", "version": 3, "sidebar_status": "running"},
        ]
        peer.sendall(("".join(json.dumps(ev) + "\n" for ev in burst)).encode("utf-8"))

        ev = stream.next_event(timeout=0.5)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["event"], "snapshot")
        self.assertEqual(ev["version"], 2)
        self.assertEqual(ev["payload"]["status"], "running")
        # Buffer must be fully drained; no stale replay on the next read.
        self.assertIsNone(stream.next_event(timeout=0.06))

    def test_watch_stream_preserves_completed_snapshot_across_timeout_and_restarting(self):
        for ctrl in (
            {"event": "timeout", "status": "unchanged", "version": 9},
            {"event": "daemon_restarting", "status": "daemon_restarting", "version": 9},
        ):
            stream, peer = self._make_pair_stream()
            burst = [
                {"event": "snapshot", "status": "ready", "version": 9, "payload": {"status": "completed", "reply": "done"}},
                ctrl,
            ]
            peer.sendall(("".join(json.dumps(ev) + "\n" for ev in burst)).encode("utf-8"))
            peer.close()

            ev = stream.next_event(timeout=0.5)
            self.assertIsNotNone(ev)
            self.assertEqual(ev["event"], "snapshot")
            self.assertEqual(ev["payload"]["reply"], "done")
            self.assertTrue(stream.closed)

    def test_watch_stream_close_clears_buffered_events(self):
        stream, _peer = self._make_pair_stream()
        stream._buf.extend((json.dumps({"event": "snapshot", "version": 5, "payload": {"status": "running"}}) + "\n").encode("utf-8"))
        stream.close()
        self.assertEqual(len(stream._buf), 0)
        self.assertIsNone(stream.next_event(timeout=0.1))

    def test_watch_stream_drains_large_burst_over_256kb_and_caps_runaway_buffer(self):
        pad = "x" * 70000
        # 5 events * ~70KB = ~350KB (> 256KB single _drain_available slice)
        payload_bytes = "".join(
            json.dumps({
                "event": "snapshot",
                "status": "ready",
                "version": ver,
                "payload": {"status": "running", "stream_sample": pad},
            }) + "\n"
            for ver in range(1, 6)
        ).encode("utf-8")
        self.assertGreater(len(payload_bytes), 262144)

        class FakeBurstSock:
            def __init__(self, data):
                self._mv = memoryview(data)
                self._pos = 0

            def recv(self, size):
                if self._pos >= len(self._mv):
                    raise BlockingIOError()
                chunk = bytes(self._mv[self._pos:self._pos + size])
                self._pos += len(chunk)
                return chunk

            def close(self):
                pass

        stream = object.__new__(server.DaemonWatchStream)
        stream.conv_id = "sidebar.conversation.c_burst"
        stream._sock = FakeBurstSock(payload_bytes)
        stream._buf = bytearray()
        stream.closed = False
        stream._eof = False

        ev = stream.next_event(timeout=0.5)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["version"], 5)

        # Unterminated buffer past MAX_WATCH_BUFFER_BYTES must emit buffer_overflow and close stream cleanly.
        stream2, peer2 = self._make_pair_stream()
        with mock.patch.object(server, "MAX_WATCH_BUFFER_BYTES", 1024):
            peer2.sendall(b"a" * 2048)
            self.assertEqual(stream2.next_event(timeout=0.2), {"event": "buffer_overflow"})
            self.assertIsNone(stream2.next_event(timeout=0.05))
            self.assertTrue(stream2.closed)
            self.assertEqual(len(stream2._buf), 0)

    def test_watch_stream_drain_discards_buffered_events(self):
        stream, peer = self._make_pair_stream()
        peer.sendall((json.dumps({"event": "snapshot", "version": 1, "payload": {"status": "conversation_not_found"}}) + "\n").encode("utf-8"))
        count = stream.drain()
        self.assertEqual(count, 1)
        self.assertIsNone(stream.next_event(timeout=0.06))

    def test_get_result_ignores_pre_observed_and_cached_conversation_not_found(self):
        now = time.time()
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-watch-cnf",
                "mode": "task",
                "status": "running",
                "marker": "[m1]",
                "conversation_id": "sidebar.conversation.c_test1",
                "prompt_text": "hello",
                "turn_observed": True,
                "created_at": now,
                "updated_at": now,
                "expires_at": now + 3600,
                "next_sidebar_lookup": now - 10,
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        live_invoke = mock.Mock(return_value={"status": "running", "phase": "generating", "turn_observed": True})
        with mock.patch.object(server, "invoke", live_invoke):
            res = server.get_result(
                "acp-watch-cnf",
                pre_observed={"status": "conversation_not_found", "detail": "stale"},
            )
        self.assertEqual(res["status"], "running")
        live_invoke.assert_called_once()

        for bad_status in ("conversation_not_found", "result_unavailable"):
            live_invoke.reset_mock()
            snap = {"status": "ready", "version": 4, "payload": {"status": bad_status, "detail": "stale"}}
            with mock.patch.object(server, "daemon_watch_snapshot", return_value=snap), \
                 mock.patch.object(server, "invoke", live_invoke):
                res = server.get_result("acp-watch-cnf", use_watch_snapshot=True, watch_version=1)
            self.assertEqual(res["status"], "running")
            live_invoke.assert_called_once()

        with server.read_journal() as db:
            saved = server.read_task(db, "acp-watch-cnf")
        self.assertEqual(saved.get("not_found_checks", 0), 0)

    def test_track_live_running_verifies_stale_completed_payload_and_advances_cursor(self):
        binding = "gemini-watch-payload"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_watch_payload",
                "title": "Payload Key Test",
                "messages": [
                    {"role": "user", "text": "turn 1"},
                    {"role": "assistant", "text": "stale turn 1 reply"},
                    {"role": "user", "text": "turn 2"},
                ],
                "sync_cursor": [
                    {"role": "user", "text": "turn 1"},
                    {"role": "assistant", "text": "stale turn 1 reply"},
                    {"role": "user", "text": "turn 2"},
                ],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        agent = acp.Agent()
        cancelled = threading.Event()
        # Tick 1: stale completed payload from turn 1 triggers live read -> Gemini still running turn 2!
        # Tick 2: daemon reports running -> skips full read.
        # Tick 3: daemon reports completed -> live read confirms ready and persists turn 2 reply + sync_cursor.
        watch_seq = [
            {"status": "ready", "version": 7, "payload": {"status": "completed", "reply": "stale turn 1 reply"}},
            {"status": "ready", "version": 8, "payload": {"status": "running", "phase": "generating"}},
            {"status": "ready", "version": 9, "payload": {"status": "completed", "reply": "fresh turn 2 reply"}},
        ]
        read_calls = [0]

        def fake_read(bid, **_kwargs):
            read_calls[0] += 1
            if read_calls[0] == 1:
                return {"status": "running", "title": "Payload Key Test", "messages": []}
            with server.journal() as db:
                rec = server.binding(db, bid)
                rec["messages"].append({"role": "assistant", "text": "fresh turn 2 reply"})
                server.save_conversation(db, rec)
            return {"status": "ready", "title": "Payload Key Test", "messages": rec["messages"]}

        with mock.patch.object(cancelled, "wait", return_value=False), \
             mock.patch.object(server, "daemon_watch_snapshot", side_effect=watch_seq), \
             mock.patch.object(server, "read_conversation", side_effect=fake_read):
            out = agent._track_live_running_conversation(binding, cancelled, title="Payload Key Test")

        self.assertIn("fresh turn 2 reply", out)
        self.assertNotIn("stale turn 1 reply", out)
        self.assertEqual(read_calls[0], 2)
        with server.read_journal() as db:
            saved = server.binding(db, binding)
        self.assertEqual(saved["sync_cursor"][-1]["text"], "fresh turn 2 reply")

    def test_populate_query_anchor_unanchored_cached_zero_sets_prior_matches_and_recover(self):
        binding = "gemini-unanchored-0"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_unanchored",
                "title": "Unanchored",
                "messages": [{"role": "user", "text": "older prompt"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
            target = {}
            server.populate_query_anchor(db, {
                "binding_id": binding,
                "prompt_text": "unique new prompt",
                "cached_prior_matches": 0,
            }, target)
        self.assertEqual(target["message"], "unique new prompt")
        self.assertEqual(target["priorMatches"], 0)
        self.assertTrue(target["recoverUniquePrompt"])

    def test_acp_defers_watch_stream_syncs_recovery_marker_and_reconnects_when_closed(self):
        binding = "gemini-defer-watch"
        conv_id = "sidebar.conversation.c_defer1"
        now = time.time()
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": conv_id,
                "title": "Defer Watch Title",
                "messages": [
                    {"role": "user", "text": "old prompt"},
                    {"role": "assistant", "text": "old reply"},
                ],
                "unreadable_rows": 0,
                "updated_at": now,
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        created_streams = []
        register_calls = []
        get_result_calls = []
        saved_tid = [None]

        class FakeWatchStream:
            def __init__(self, cid, **kwargs):
                self.conv_id = str(cid)
                self.kwargs = kwargs
                self.closed = False
                self._events = (
                    [
                        {"event": "snapshot", "version": 2, "payload": {"status": "conversation_not_found"}},
                        {"event": "timeout", "version": 3},
                    ]
                    if not created_streams
                    else [{"event": "snapshot", "version": 5, "payload": {"status": "completed", "reply": "final ok"}}]
                )
                created_streams.append(self)

            def next_event(self, timeout=5.0, *, cancelled=None):
                ev = self._events.pop(0) if self._events else None
                if isinstance(ev, dict) and ev.get("event") == "timeout":
                    self.closed = True
                return ev

            def close(self):
                self.closed = True

        def fake_call(name, args, **_kwargs):
            self.assertEqual(name, "gemini_submit_task")
            tid = args["task_id"]
            saved_tid[0] = tid
            with server.journal() as db:
                server.save(db, {
                    "task_id": tid,
                    "mode": "task",
                    "status": "submission_unknown",
                    "marker": "[m-defer]",
                    "binding_id": binding,
                    "conversation_id": conv_id,
                    "prompt_text": "brand new unique prompt",
                    "cached_prior_matches": 0,
                    "created_at": now,
                    "updated_at": now,
                    "expires_at": now + 3600,
                })
            return {"task_id": tid, "status": "submission_unknown", "binding_id": binding}

        def fake_register(*args, **kwargs):
            register_calls.append((args, kwargs))
            return {"status": "ok", "version": 4}

        poll_seq = [
            # Tick 0 (while submission_unknown): watch_stream MUST NOT exist yet!
            {"status": "running", "turn_observed": True, "binding_id": binding, "phase": "generating"},
            # Tick 1 (stream #1 emits cnf -> rejected; enter native recovery and write native_recovery_marker)
            {"status": "attention_required", "turn_observed": True, "binding_id": binding, "phase": "native_recovery_waiting"},
            # Tick 2 (stream #1 stays open -> watch_extra updates via daemon_watch_register with recoveryMarker; stream #1 then times out & closes)
            {"status": "running", "turn_observed": True, "binding_id": binding, "phase": "generating"},
            # Tick 3 (stream #1 was closed -> MUST immediately reconnect as stream #2 without 30s wait!)
            {"status": "completed", "turn_observed": True, "binding_id": binding, "reply": "final ok"},
        ]

        def fake_get_result(task_id, **kwargs):
            idx = len(get_result_calls)
            get_result_calls.append((idx, len(created_streams), kwargs.get("pre_observed")))
            if idx == 1:
                with server.journal() as db:
                    rec = server.read_task(db, task_id)
                    rec["native_recovery_marker"] = "[m-defer recovery 1]"
                    server.save(db, rec)
            return dict(poll_seq[idx], task_id=task_id)

        frames = []
        agent = acp.Agent(frames.append)
        cancelled = threading.Event()

        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(agent, "preflight_reconcile", return_value=True), \
             mock.patch.object(agent, "ensure_background_watch"), \
             mock.patch.object(server, "call", side_effect=fake_call), \
             mock.patch.object(server, "get_result", side_effect=fake_get_result), \
             mock.patch.object(server, "DaemonWatchStream", FakeWatchStream), \
             mock.patch.object(server, "daemon_watch_register", side_effect=fake_register), \
             mock.patch.object(server, "daemon_watch_unregister"):
            agent.prompt(1, binding, [{"type": "text", "text": "brand new unique prompt"}], cancelled)

        # Tick 0 ran BEFORE DaemonWatchStream opened.
        self.assertEqual(get_result_calls[0][1], 0)
        # Tick 1 ran with stream #1 and rejected conversation_not_found.
        self.assertEqual(get_result_calls[1][1], 1)
        self.assertIsNone(get_result_calls[1][2])
        # Stream #1 received unanchored priorMatches=0 + recoverUniquePrompt=True + title.
        extra1 = created_streams[0].kwargs.get("extra") or {}
        self.assertEqual(extra1.get("priorMatches"), 0)
        self.assertTrue(extra1.get("recoverUniquePrompt"))
        self.assertEqual(extra1.get("conversationTitle"), "Defer Watch Title")
        # Tick 2 pushed recoveryMarker via daemon_watch_register while stream #1 was still open.
        self.assertEqual(len(register_calls), 1)
        self.assertEqual(register_calls[0][1]["extra"].get("recoveryMarker"), "[m-defer recovery 1]")
        # Tick 3 immediately opened stream #2 after stream #1 closed, and got completed payload.
        self.assertEqual(get_result_calls[3][1], 2)
        self.assertEqual(get_result_calls[3][2]["status"], "completed")

    def test_watchdog_count_open_fds_ignores_non_numeric_and_sigkill_waits_for_exit(self):
        fake_lsof = mock.Mock(returncode=0, stdout="p123\nfcwd\nftxt\nftxt\nfrtd\nf0\nf1\nf2\nf42\n")
        with mock.patch.object(wd.subprocess, "run", return_value=fake_lsof):
            self.assertEqual(wd.count_open_fds(123), 4)

        events = []
        kill_state = {"sigkill_sent": False, "zero_after_kill": 0}

        def fake_kill(pid, sig):
            if sig == wd.signal.SIGTERM:
                events.append("sigterm")
                return
            if sig == wd.signal.SIGKILL:
                kill_state["sigkill_sent"] = True
                events.append("sigkill")
                return
            if sig == 0:
                if not kill_state["sigkill_sent"]:
                    return  # alive through SIGTERM timeout
                kill_state["zero_after_kill"] += 1
                if kill_state["zero_after_kill"] >= 2:
                    events.append("exited")
                    raise ProcessLookupError()

        mono_vals = iter([0.0, 5.0, 5.0, 5.1, 5.2, 5.3])
        with mock.patch.object(wd.os, "kill", side_effect=fake_kill), \
             mock.patch.object(wd.time, "monotonic", side_effect=lambda: next(mono_vals, 10.0)), \
             mock.patch.object(wd.time, "sleep"), \
             mock.patch.object(wd, "maintain_offline_chat_store", side_effect=lambda: events.append("wal")), \
             mock.patch.object(wd.subprocess, "run"):
            wd.restart_gemini(123, launcher="native")

        self.assertEqual(events, ["sigterm", "sigkill", "exited", "wal"])

    def test_track_live_running_defers_full_read_when_sidebar_running_and_wakes_on_ready(self):
        binding = "gemini-watch-sb-run"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_sb_run",
                "title": "Sidebar Running Test",
                "messages": [{"role": "user", "text": "hello"}],
                "sync_cursor": [{"role": "user", "text": "hello"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        agent = acp.Agent()
        cancelled = threading.Event()
        clock = [1000.0]

        def fake_monotonic():
            return clock[0]

        def fake_wait(timeout):
            clock[0] += 10.0  # advance 10s per loop iteration
            return False

        # Ticks at +10s, +20s, +30s: unchanged + sidebar_status=running -> must NOT trigger 15s full read!
        # Tick at +40s: sidebar_status flips to ready -> MUST immediately trigger read_conversation().
        watch_seq = [
            {"status": "unchanged", "version": 0, "sidebar_status": "running"},
            {"status": "unchanged", "version": 0, "sidebar_status": "running"},
            {"status": "unchanged", "version": 0, "sidebar_status": "running"},
            {"status": "unchanged", "version": 0, "sidebar_status": "ready"},
        ]
        read_times = []

        def fake_read(bid, **_kwargs):
            read_times.append(clock[0])
            with server.journal() as db:
                rec = server.binding(db, bid)
                rec["messages"].append({"role": "assistant", "text": "done after sidebar ready"})
                server.save_conversation(db, rec)
            return {"status": "ready", "title": "Sidebar Running Test", "messages": rec["messages"]}

        with mock.patch.object(acp_sync.time, "monotonic", side_effect=fake_monotonic), \
             mock.patch.object(cancelled, "wait", side_effect=fake_wait), \
             mock.patch.object(server, "daemon_watch_snapshot", side_effect=watch_seq), \
             mock.patch.object(server, "invoke_daemon") as invoke_mock, \
             mock.patch.object(server, "read_conversation", side_effect=fake_read):
            out = agent._track_live_running_conversation(binding, cancelled, title="Sidebar Running Test")

        self.assertIn("done after sidebar ready", out)
        self.assertEqual(read_times, [1040.0], "Should skip 15s/30s AX reads while sidebar confirms running and wake immediately on ready")
        invoke_mock.assert_not_called()

    def test_track_live_running_backs_off_after_ui_deadline(self):
        binding = "gemini-watch-backoff"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_backoff",
                "title": "Backoff Test",
                "messages": [{"role": "user", "text": "q"}],
                "sync_cursor": [{"role": "user", "text": "q"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        agent = acp.Agent()
        cancelled = threading.Event()
        clock = [2000.0]

        def fake_monotonic():
            return clock[0]

        def fake_wait(timeout):
            clock[0] += 15.0
            return False

        read_times = []

        def fake_read(bid, **_kwargs):
            read_times.append(clock[0])
            if len(read_times) == 1:
                return {"status": "ui_deadline", "detail": "timed out"}
            with server.journal() as db:
                rec = server.binding(db, bid)
                rec["messages"].append({"role": "assistant", "text": "recovered"})
                server.save_conversation(db, rec)
            return {"status": "ready", "title": "Backoff Test", "messages": rec["messages"]}

        with mock.patch.object(acp_sync.time, "monotonic", side_effect=fake_monotonic), \
             mock.patch.object(cancelled, "wait", side_effect=fake_wait), \
             mock.patch.object(server, "daemon_watch_snapshot", return_value=None), \
             mock.patch.object(server, "invoke_daemon", return_value={"status": "ready", "entries": []}), \
             mock.patch.object(server, "read_conversation", side_effect=fake_read):
            out = agent._track_live_running_conversation(binding, cancelled, title="Backoff Test")

        self.assertIn("recovered", out)
        # First read at +15s (2015), gets ui_deadline -> streak=1 -> backoff to 30s -> next read at 2045 (skips 2030).
        self.assertEqual(read_times, [2015.0, 2045.0])

    def test_bridge_daemon_swift_guards_chatuuid_and_watch_identity(self):
        src = "\n".join(
            (BRIDGE_DIR / name).read_text(encoding="utf-8")
            for name in ("BridgeDaemon.swift", "DiagnosticObserver.swift", "WatchHub.swift")
        )
        self.assertIn("COALESCE(NULLIF(c.ZCHATUUID, ''), c.ZROBINCONVERSATIONID)", src)
        self.assertIn("static func isWatchPushableStatus", src)
        self.assertIn("static func sameWatchTarget", src)
        self.assertIn("func watchPayloadLocked", src)
        self.assertNotIn('["running", "attention_required", "result_unavailable", "conversation_not_found"]', src)

    def test_watch_stream_preserves_progress_over_heartbeat_and_attaches_to_snapshot(self):
        stream, peer = self._make_pair_stream()
        burst = [
            {"event": "progress", "status": "unchanged", "version": 2, "progress": {"stage": "thinking", "bytes": 289}},
            {"event": "heartbeat", "status": "unchanged", "version": 2, "sidebar_status": "running"},
        ]
        peer.sendall(("".join(json.dumps(ev) + "\n" for ev in burst)).encode("utf-8"))
        ev = stream.next_event(timeout=0.5)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["event"], "progress")
        self.assertEqual(ev["progress"]["stage"], "thinking")

        # When a progress burst arrives alongside a snapshot, snapshot wins and preserves _progress_events.
        burst2 = [
            {"event": "progress", "status": "unchanged", "version": 3, "progress": {"tool": "view_file", "tool_phase": "running", "tool_seq": 1}},
            {"event": "progress", "status": "unchanged", "version": 3, "progress": {"tool": "view_file", "tool_phase": "completed", "tool_seq": 1, "tool_ms": 420}},
            {"event": "snapshot", "status": "ready", "version": 4, "payload": {"status": "completed", "reply": "ok"}},
        ]
        peer.sendall(("".join(json.dumps(ev) + "\n" for ev in burst2)).encode("utf-8"))
        ev2 = stream.next_event(timeout=0.5)
        self.assertEqual(ev2["event"], "snapshot")
        self.assertEqual(len(ev2.get("_progress_events") or []), 2)

    def test_live_progress_tracker_emits_thoughts_and_tool_lifecycle_cleanly(self):
        emitted = []
        tracker = acp.LiveProgressTracker("acp-task-1", emitted.append)

        # 1. Plan received + thinking (emits fallback thinking line once when no native thought yet)
        t1 = tracker.consume({"app_flow": "plan_received", "stage": "thinking", "bytes": 289})
        self.assertEqual(t1, "Gemini is thinking...")
        thoughts = [e["content"]["text"] for e in emitted if e["sessionUpdate"] == "agent_thought_chunk"]
        self.assertEqual(thoughts, ["Gemini is thinking...\n"])

        # Duplicate thinking update must not emit duplicate thought chunks
        tracker.consume({"app_flow": "plan_received", "stage": "thinking", "bytes": 320})
        self.assertEqual(len(emitted), 1)

        # 2. Tool starts -> detail enriches -> tool finishes
        t2 = tracker.consume({"stage": "thinking", "tool": "terminal:start_process", "tool_phase": "running", "tool_seq": 1})
        self.assertEqual(t2, "Gemini running terminal:start_process")
        self.assertEqual(emitted[-1]["sessionUpdate"], "tool_call")
        self.assertEqual(emitted[-1]["toolCallId"], "acp-task-1:tool:1")
        self.assertEqual(emitted[-1]["kind"], "execute")
        self.assertEqual(emitted[-1]["status"], "in_progress")

        t3 = tracker.consume({
            "stage": "thinking",
            "tool": "terminal:start_process",
            "tool_phase": "running",
            "tool_detail": "npm test",
            "tool_seq": 1,
        })
        self.assertEqual(t3, "Gemini running terminal:start_process (npm test)")
        self.assertEqual(emitted[-1]["sessionUpdate"], "tool_call_update")
        self.assertEqual(emitted[-1]["title"], "terminal:start_process: npm test")

        tracker.consume({
            "stage": "responding",
            "bytes": 6696,
            "tool": "terminal:start_process",
            "tool_phase": "completed",
            "tool_detail": "npm test",
            "tool_seq": 1,
            "tool_ms": 1400,
            "tool_ok": True,
        })
        tool_done = [e for e in emitted if e.get("toolCallId") == "acp-task-1:tool:1"][-1]
        self.assertEqual(tool_done["status"], "completed")
        self.assertEqual(tool_done["title"], "terminal:start_process: npm test (1.4s)")
        self.assertEqual(tracker.latest_title, "Gemini is writing response (6.5 KB)")
        thoughts = [e["content"]["text"] for e in emitted if e["sessionUpdate"] == "agent_thought_chunk"]
        self.assertEqual(thoughts, ["Gemini is thinking...\n", "Gemini is writing response (6.5 KB)...\n"])

        # Growth >= 4 KB emits a streaming KB chunk; small growth (< 4 KB) does not spam
        tracker.consume({"stage": "responding", "bytes": 7500})
        tracker.consume({"stage": "responding", "bytes": 11200})
        thoughts = [e["content"]["text"] for e in emitted if e["sessionUpdate"] == "agent_thought_chunk"]
        self.assertEqual(
            thoughts,
            [
                "Gemini is thinking...\n",
                "Gemini is writing response (6.5 KB)...\n",
                "Gemini streaming response (10.9 KB)...\n",
            ],
        )

        # 3. Unclosed tool closes cleanly on close_open()
        tracker.consume({"stage": "responding", "bytes": 7000, "tool": "view_file", "tool_phase": "running", "tool_seq": 2})
        tracker.close_open(status="completed")
        closed = [e for e in emitted if e.get("toolCallId") == "acp-task-1:tool:2"][-1]
        self.assertEqual(closed["status"], "completed")

    def test_live_progress_tracker_streams_deduped_allow_thought_text(self):
        emitted = []
        tracker = acp.LiveProgressTracker("sync-live-test", emitted.append)
        tracker.consume({
            "thought_text": "正在深入思考\n正在核对实时流式传输的代码更新日志\n整理您的研究步骤\nGemini Cloud Terminal Mesh\n运行命令 · 允许\nThought for 3s\n检查 BridgeDaemon 快照逻辑",
            "thought_seq": 1,
            "thought_source": "allow:允许",
        })
        thoughts = [e["content"]["text"] for e in emitted if e.get("sessionUpdate") == "agent_thought_chunk"]
        self.assertEqual(thoughts, ["检查 BridgeDaemon 快照逻辑\n"])

        # Subsequent Allow press adds a new step: only the new line is streamed
        tracker.consume({
            "thought_text": "正在深入思考\n运行命令 · 允许\n检查 BridgeDaemon 快照逻辑\n编译 Swift 二进制并验证自测",
            "thought_seq": 2,
            "thought_source": "allow:允许",
        })
        thoughts = [e["content"]["text"] for e in emitted if e.get("sessionUpdate") == "agent_thought_chunk"]
        self.assertEqual(
            thoughts,
            [
                "检查 BridgeDaemon 快照逻辑\n",
                "编译 Swift 二进制并验证自测\n",
            ],
        )


if __name__ == "__main__":
    unittest.main()
