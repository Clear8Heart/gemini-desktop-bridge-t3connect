import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

import acp  # noqa: E402
import acp_sync  # noqa: E402
import chatstore  # noqa: E402
import server  # noqa: E402
import t3_adapter  # noqa: E402


def _make_fake_chatstore(db_path: Path, chat_uuid: str, robin_id: str, turns: list[tuple]):
    """Create a minimal Gemini ChatInfo2.store SQLite database for testing."""
    con = sqlite3.connect(str(db_path))
    con.execute("""
        CREATE TABLE ZCHATINFOSTOREDMODEL (
            Z_PK INTEGER PRIMARY KEY,
            ZCHATUUID VARCHAR,
            ZROBINCONVERSATIONID VARCHAR,
            ZLASTUPDATEDTIME TIMESTAMP
        )
    """)
    con.execute("""
        CREATE TABLE ZCHATMESSAGESTOREDMODEL (
            Z_PK INTEGER PRIMARY KEY,
            ZCHATUUID VARCHAR,
            ZMESSAGEINDEX INTEGER,
            ZMESSAGEUUID VARCHAR,
            ZISUSERTURN INTEGER,
            ZBYTESIZE INTEGER,
            Z_OPT INTEGER,
            ZCREATEDTIME TIMESTAMP
        )
    """)
    con.execute(
        "INSERT INTO ZCHATINFOSTOREDMODEL VALUES (1, ?, ?, ?)",
        (chat_uuid, robin_id, 819184778.0),
    )
    for pk, (idx, uid, is_user, size, opt) in enumerate(turns, start=1):
        con.execute(
            "INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (pk, chat_uuid, idx, uid, is_user, size, opt, 819184700.0 + idx),
        )
    con.commit()
    con.close()


class ChatStoreSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir()
        self.store_path = Path(self.tmp.name) / "ChatInfo2.store"
        self.orig_support = server.SUPPORT
        server.SUPPORT = self.support

    def tearDown(self):
        server.SUPPORT = self.orig_support
        self.tmp.cleanup()

    def _seed_conv(self, *, binding_id="gemini-cs0000000000000000000001", conv_id="sidebar.conversation.c_abc123",
                   messages=None, sync_cursor=None, synced_uuids=None):
        rec = {
            "binding_id": binding_id,
            "conversation_id": conv_id,
            "title": "ChatStore Test",
            "messages": messages or [],
            "unreadable_rows": 0,
            "sync_cursor": sync_cursor if sync_cursor is not None else list(messages or []),
            "updated_at": time.time(),
        }
        if synced_uuids is not None:
            rec["synced_uuids"] = synced_uuids
        with server.journal() as db:
            server.save_conversation(db, rec)
        return binding_id

    def test_id_normalization_matches_sidebar_c_and_bare_hex(self):
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [(0, "u0", 1, 20, 1), (1, "a1", 0, 80, 2)],
        )
        for cand in ("sidebar.conversation.c_abc123", "c_abc123", "abc123"):
            res = chatstore.read_chatstore_turns(cand, store_path=self.store_path)
            self.assertIsNotNone(res)
            self.assertEqual(len(res["turns"]), 2)
            self.assertEqual(res["turns"][0]["uuid"], "u0")
            self.assertEqual(res["turns"][1]["role"], "assistant")

    def test_detects_missing_turns_when_sync_cursor_stale_and_does_not_advance_on_unreadable_viewport(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=msgs)
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=[], is_history_gap=True, allow_scroll_reveal=False
            )
        self.assertIn("2 条新消息尚未同步", out)
        self.assertIn("#3", out)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertNotIn("u2", stored.get("synced_uuids", {}))
        self.assertNotIn("a3", stored.get("synced_uuids", {}))

    def test_advance_sync_cursor_marks_only_delivered_turns_not_newer_app_turns(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=[])
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            acp_sync.SyncMixin._advance_sync_cursor(binding, delivered_turns_count=2)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        synced_map = stored.get("synced_uuids", {})
        self.assertIn("u0", synced_map)
        self.assertIn("a1", synced_map)
        self.assertNotIn("u2", synced_map)
        self.assertNotIn("a3", synced_map)

    def test_prevents_duplicate_replay_when_ax_text_upgrades_to_copy_markdown(self):
        old_msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1 plain"}]
        new_msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1 **markdown**", "markdown_source": "copy"}]
        binding = self._seed_conv(
            messages=new_msgs,
            sync_cursor=old_msgs,
            synced_uuids={
                "u0": {"index": 0, "role": "user", "opt": 1, "bytes": 10, "synced_at": 1.0},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        )
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [(0, "u0", 1, 10, 1), (1, "a1", 0, 50, 2)],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            out = acp_sync.SyncMixin._deliver_stored_delta(binding)
        self.assertEqual(out, "当前 Gemini 任务没有新的可读消息。")

    def test_delivers_partial_tail_and_marks_only_delivered_uuids(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=msgs)
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
                (4, "u4", 1, 15, 1),
                (5, "a5", 0, 200, 6),
            ],
        )
        live_msgs = [{"role": "user", "text": "q4"}, {"role": "assistant", "text": "a5 text"}]
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=live_msgs, is_history_gap=True, allow_scroll_reveal=False
            )
        self.assertIn("a5 text", out)
        self.assertIn("仍有 2 条更早未同步消息", out)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        synced_map = stored.get("synced_uuids", {})
        self.assertIn("u4", synced_map)
        self.assertIn("a5", synced_map)
        self.assertNotIn("u2", synced_map)
        self.assertNotIn("a3", synced_map)

    def test_graceful_fallback_when_chatstore_unavailable(self):
        old_msgs = [{"role": "user", "text": "q1"}]
        new_msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1 fallback"}]
        binding = self._seed_conv(messages=new_msgs, sync_cursor=old_msgs)
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=None):
            out = acp_sync.SyncMixin._deliver_stored_delta(binding)
        self.assertIn("a1 fallback", out)

    def test_phase2_auto_scroll_reveal_recovers_missing_turns(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=msgs)
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        recovered_live = {
            "status": "ready",
            "messages": [
                {"role": "user", "text": "q2"},
                {"role": "assistant", "text": "a3 recovered via scroll"},
            ],
        }
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path), \
             mock.patch.object(server, "read_conversation", return_value=recovered_live) as read_mock:
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=[], is_history_gap=True, allow_scroll_reveal=True
            )
        read_mock.assert_called_once()
        self.assertFalse(read_mock.call_args.kwargs.get("allow_scroll_reveal"))
        self.assertIn("a3 recovered via scroll", out)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertIn("u2", stored.get("synced_uuids", {}))
        self.assertIn("a3", stored.get("synced_uuids", {}))

    def _make_fake_t3_db(self, userdata: Path, *, runs=(), attempts=(), messages=()):
        userdata.mkdir(parents=True, exist_ok=True)
        db_path = userdata / "statev2.sqlite"
        con = sqlite3.connect(str(db_path))
        con.execute("""
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY,
                thread_id TEXT,
                provider_instance_id TEXT,
                status TEXT,
                ordinal INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE orchestration_v2_projection_run_attempts (
                attempt_id TEXT PRIMARY KEY,
                run_id TEXT,
                status TEXT
            )
        """)
        con.execute("""
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT PRIMARY KEY,
                thread_id TEXT,
                role TEXT,
                streaming INTEGER
            )
        """)
        for row in runs:
            con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?)", row)
        for row in attempts:
            con.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES (?, ?, ?)", row)
        for row in messages:
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?)", row)
        con.commit()
        con.close()

    def test_phase3a_reconcile_prunes_rolled_back_completed_run_and_replays(self):
        msgs = [
            {"role": "user", "text": "q1"},
            {"role": "assistant", "text": "a1"},
            {"role": "user", "text": "q2"},
            {"role": "assistant", "text": "a3 rolled back reply"},
        ]
        binding = self._seed_conv(
            messages=msgs,
            sync_cursor=msgs,
            synced_uuids={
                "u0": {"index": 0, "role": "user", "opt": 1, "bytes": 10, "synced_at": 1.0},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "u2": {"index": 2, "role": "user", "opt": 1, "bytes": 12, "synced_at": 1.0},
                "a3": {"index": 3, "role": "assistant", "opt": 4, "bytes": 120, "synced_at": 1.0},
            },
        )
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        userdata = Path(self.tmp.name) / "t3_userdata"
        self._make_fake_t3_db(
            userdata,
            runs=[
                ("run1", "thr-1", "gemini-desktop-bridge", "completed", 1),
                ("run2", "thr-1", "gemini-desktop-bridge", "rolled_back", 2),
            ],
            attempts=[
                ("att1", "run1", "completed"),
                ("att2", "run2", "completed"),
            ],
            messages=[
                ("m1", "thr-1", "assistant", 0),
            ],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path), \
             mock.patch.object(acp, "t3_userdata", return_value=userdata), \
             mock.patch.object(acp, "resolve_t3_thread_id", return_value="thr-1"):
            out = acp_sync.SyncMixin._deliver_stored_delta(binding, allow_scroll_reveal=False)
        self.assertIn("a3 rolled back reply", out)

    def test_phase3a_reconcile_prunes_assistant_uuids_when_t3_has_zero_assistant_messages(self):
        userdata = Path(self.tmp.name) / "t3_userdata_empty"
        self._make_fake_t3_db(
            userdata,
            runs=[("run1", "thr-2", "gemini-desktop-bridge", "completed", 1)],
            attempts=[("att1", "run1", "completed")],
            messages=[],
        )
        stored = {
            "synced_uuids": {
                "u0": {"index": 0, "role": "user", "opt": 1, "bytes": 10},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50},
            }
        }
        pruned = t3_adapter.reconcile_synced_uuids_with_t3(
            "gemini-test", stored, userdata=userdata, resolve_thread_fn=lambda b, persist=False: "thr-2"
        )
        self.assertEqual(pruned, ["a1"])
        self.assertIn("u0", stored["synced_uuids"])
        self.assertNotIn("a1", stored["synced_uuids"])

    def test_phase3b_flush_completed_history_before_running_emits_prior_turns_only(self):
        old_msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        all_msgs = [
            {"role": "user", "text": "q1"},
            {"role": "assistant", "text": "a1"},
            {"role": "user", "text": "q2"},
            {"role": "assistant", "text": "a3 completed prior"},
            {"role": "user", "text": "q4 running prompt"},
            {"role": "assistant", "text": "a5 partial streaming"},
        ]
        binding = self._seed_conv(
            messages=all_msgs,
            sync_cursor=old_msgs,
            synced_uuids={
                "u0": {"index": 0, "role": "user", "opt": 1, "bytes": 10, "synced_at": 1.0},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        )
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
                (4, "u4", 1, 15, 1),
                (5, "a5", 0, 30, 1),
            ],
        )
        emitted = []
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            flushed = acp_sync.SyncMixin._flush_completed_history_before_running(
                binding, live_messages=all_msgs, is_history_gap=False, emit=emitted.append
            )
        self.assertTrue(flushed)
        self.assertEqual(len(emitted), 1)
        self.assertIn("a3 completed prior", emitted[0])
        self.assertNotIn("a5 partial streaming", emitted[0])
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        synced_map = stored.get("synced_uuids", {})
        self.assertIn("u2", synced_map)
        self.assertIn("a3", synced_map)
        self.assertNotIn("u4", synced_map)
        self.assertNotIn("a5", synced_map)

    def test_bootstrap_long_conversation_uses_timestamp_cutoff_not_head_quota(self):
        base_unix = 1797500000.0
        base_apple = base_unix - chatstore.APPLE_EPOCH_OFFSET
        cursor = [
            {"role": "user" if i % 2 == 0 else "assistant", "text": f"m{i}"}
            for i in range(12)
        ]
        turns = [
            {
                "index": i + 1,
                "uuid": f"t_{i}",
                "role": "user" if i % 2 == 0 else "assistant",
                "bytes": 100,
                "opt": 2,
                "created_at": base_apple + i * 10.0,
            }
            for i in range(30)
        ]
        # Conversation updated_at is after turn 27 (index 28), leaving only the last 2 turns genuinely newer.
        conv = {"sync_cursor": cursor, "updated_at": base_unix + 27 * 10.0}
        boot = chatstore.bootstrap_synced_uuids(conv, turns)
        self.assertEqual(len(boot), 28)
        self.assertIn("t_27", boot)
        self.assertNotIn("t_28", boot)
        self.assertNotIn("t_29", boot)

    def test_compute_unsynced_ignores_opt_bytes_churn_on_historical_assistant_turn(self):
        turns = [
            {"index": 869, "uuid": "a869", "role": "assistant", "bytes": 8660, "opt": 58, "created_at": 819195329.0},
            {"index": 870, "uuid": "u870", "role": "user", "bytes": 1295, "opt": 72, "created_at": 819195424.0},
            {"index": 871, "uuid": "a871", "role": "assistant", "bytes": 10539, "opt": 68, "created_at": 819195436.0},
        ]
        conv = {
            "synced_uuids": {
                "a869": {"index": 869, "role": "assistant", "bytes": 7784, "opt": 51, "synced_at": 1.0},
                "u870": {"index": 870, "role": "user", "bytes": 1295, "opt": 72, "synced_at": 1.0},
                "a871": {"index": 871, "role": "assistant", "bytes": 10539, "opt": 68, "synced_at": 1.0},
            }
        }
        # Historical turn a869 grew in opt+bytes due to CoreData churn, but a871 is already synced -> no false positive.
        self.assertEqual(chatstore.compute_unsynced_turns(conv, turns), [])
        # Tail turn a871 growing in opt+bytes still triggers resync.
        turns[-1]["opt"] = 70
        turns[-1]["bytes"] = 12000
        missing = chatstore.compute_unsynced_turns(conv, turns)
        self.assertEqual([t["uuid"] for t in missing], ["a871"])

    def test_deliver_stored_delta_auto_heals_legacy_historical_holes_below_watermark(self):
        msgs = [{"role": "user", "text": "q_latest"}, {"role": "assistant", "text": "a_latest"}]
        # Simulate legacy buggy bootstrap: indices 1..2 synced, 3..18 missing hole, 19..20 already synced.
        raw_turns = [
            (i, f"{'u' if i % 2 == 1 else 'a'}{i}", 1 if i % 2 == 1 else 0, 100, 2)
            for i in range(1, 21)
        ]
        synced = {
            "u1": {"index": 1, "role": "user", "opt": 2, "bytes": 100, "synced_at": 1.0},
            "a2": {"index": 2, "role": "assistant", "opt": 2, "bytes": 100, "synced_at": 1.0},
            "u19": {"index": 19, "role": "user", "opt": 2, "bytes": 100, "synced_at": 1.0},
            "a20": {"index": 20, "role": "assistant", "opt": 2, "bytes": 100, "synced_at": 1.0},
        }
        binding = self._seed_conv(messages=msgs, sync_cursor=msgs, synced_uuids=synced)
        _make_fake_chatstore(self.store_path, "c_abc123", "abc123", raw_turns)
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=msgs, is_history_gap=False, allow_scroll_reveal=False
            )
        self.assertEqual(out, "当前 Gemini 任务没有新的可读消息。")
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertEqual(len(stored.get("synced_uuids", {})), 20)

    def test_deliver_stored_delta_silently_refreshes_tail_metadata_churn_without_scroll(self):
        msgs = [{"role": "user", "text": "q872"}, {"role": "assistant", "text": "a873 final reply"}]
        binding = self._seed_conv(
            messages=msgs,
            sync_cursor=msgs,
            synced_uuids={
                "u872": {"index": 872, "role": "user", "opt": 119, "bytes": 1385, "synced_at": 1.0},
                "a873": {"index": 873, "role": "assistant", "opt": 115, "bytes": 16202, "synced_at": 1.0},
            },
        )
        # ChatInfo2.store bumped opt+bytes on a873 after delivery, while visible text is unchanged.
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [(872, "u872", 1, 1385, 121), (873, "a873", 0, 17367, 117)],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path), \
             mock.patch.object(server, "read_conversation") as read_mock:
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=msgs, is_history_gap=False, allow_scroll_reveal=True
            )
        read_mock.assert_not_called()
        self.assertEqual(out, "当前 Gemini 任务没有新的可读消息。")
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertEqual(stored["synced_uuids"]["a873"]["opt"], 117)
        self.assertEqual(stored["synced_uuids"]["a873"]["bytes"], 17367)

    def test_deliver_stored_delta_silently_heals_small_2_turn_historical_hole(self):
        msgs = [{"role": "user", "text": "q10"}, {"role": "assistant", "text": "a10"}]
        raw_turns = [
            (i, f"{'u' if i % 2 == 1 else 'a'}{i}", 1 if i % 2 == 1 else 0, 100, 2)
            for i in range(1, 11)
        ]
        # Only 2 holes (indices 5, 6) strictly below max_synced (10).
        synced = {
            f"{'u' if i % 2 == 1 else 'a'}{i}": {
                "index": i, "role": "user" if i % 2 == 1 else "assistant", "opt": 2, "bytes": 100, "synced_at": 1.0
            }
            for i in range(1, 11)
            if i not in (5, 6)
        }
        binding = self._seed_conv(messages=msgs, sync_cursor=msgs, synced_uuids=synced)
        _make_fake_chatstore(self.store_path, "c_abc123", "abc123", raw_turns)
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=msgs, is_history_gap=False, allow_scroll_reveal=False
            )
        self.assertEqual(out, "当前 Gemini 任务没有新的可读消息。")
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertEqual(len(stored["synced_uuids"]), 10)

    def test_reconcile_t3_is_idempotent_on_rollback_and_caps_zero_asst_prune(self):
        userdata = Path(self.tmp.name) / "t3_userdata_idempotent"
        self._make_fake_t3_db(
            userdata,
            runs=[
                ("run1", "thr-3", "gemini-desktop-bridge", "completed", 1),
                ("run2", "thr-3", "gemini-desktop-bridge", "rolled_back", 2),
            ],
            attempts=[("att1", "run1", "completed"), ("att2", "run2", "completed")],
            messages=[("m1", "thr-3", "assistant", 0)],
        )
        stored = {
            "synced_uuids": {
                "u0": {"index": 0, "role": "user", "opt": 1, "bytes": 10},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50},
                "u2": {"index": 2, "role": "user", "opt": 1, "bytes": 10},
                "a3": {"index": 3, "role": "assistant", "opt": 2, "bytes": 50},
            }
        }
        first = t3_adapter.reconcile_synced_uuids_with_t3(
            "gemini-test", stored, userdata=userdata, resolve_thread_fn=lambda b, persist=False: "thr-3"
        )
        self.assertEqual(set(first), {"u2", "a3"})
        # Second call with same rolled_back ordinal must be a no-op (does not chew into u0/a1).
        second = t3_adapter.reconcile_synced_uuids_with_t3(
            "gemini-test", stored, userdata=userdata, resolve_thread_fn=lambda b, persist=False: "thr-3"
        )
        self.assertEqual(second, [])
        self.assertIn("a1", stored["synced_uuids"])

        # Zero assistant messages in T3 should only prune tailmost 1 assistant turn, not entire history.
        userdata_zero = Path(self.tmp.name) / "t3_userdata_zero_cap"
        self._make_fake_t3_db(userdata_zero, runs=[], attempts=[], messages=[])
        stored2 = {
            "synced_uuids": {
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50},
                "a3": {"index": 3, "role": "assistant", "opt": 2, "bytes": 50},
                "a5": {"index": 5, "role": "assistant", "opt": 2, "bytes": 50},
            }
        }
        pruned_zero = t3_adapter.reconcile_synced_uuids_with_t3(
            "gemini-test", stored2, userdata=userdata_zero, resolve_thread_fn=lambda b, persist=False: "thr-4"
        )
        self.assertEqual(pruned_zero, ["a5"])
        self.assertIn("a1", stored2["synced_uuids"])
        self.assertIn("a3", stored2["synced_uuids"])
        # Second call with same zero-asst thread must be idempotent (no further pruning).
        pruned_zero_again = t3_adapter.reconcile_synced_uuids_with_t3(
            "gemini-test", stored2, userdata=userdata_zero, resolve_thread_fn=lambda b, persist=False: "thr-4"
        )
        self.assertEqual(pruned_zero_again, [])
        self.assertIn("a3", stored2["synced_uuids"])
        # Internal reconciliation keys must not leak through expose_conversation.
        exposed = server.expose_conversation(stored2, "ready")
        self.assertNotIn("reconciled_zero_asst_thread", exposed)
        self.assertNotIn("reconciled_rolled_back_ordinal", exposed)

    def test_scrolled_away_midstream_turn_is_not_swallowed_as_metadata_churn(self):
        msgs = [
            {"role": "user", "text": "q1"},
            {"role": "assistant", "text": "a1 old"},
            {"role": "user", "text": "q2"},
            {"role": "assistant", "text": "a2 partial"},
        ]
        binding = self._seed_conv(
            messages=msgs,
            sync_cursor=msgs,
            synced_uuids={
                "u1": {"index": 1, "role": "user", "opt": 1, "bytes": 10, "synced_at": 1.0},
                "a1": {"index": 2, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "u2": {"index": 3, "role": "user", "opt": 1, "bytes": 10, "synced_at": 1.0},
                "a2": {"index": 4, "role": "assistant", "opt": 5, "bytes": 500, "synced_at": 1.0},
            },
        )
        _make_fake_chatstore(
            self.store_path,
            "c_abc123",
            "abc123",
            [
                (1, "u1", 1, 10, 1),
                (2, "a1", 0, 50, 2),
                (3, "u2", 1, 10, 1),
                (4, "a2", 0, 15000, 50),
            ],
        )
        # Viewport is scrolled up to [q1, a1 old] (tail does not match a2 partial), so must NOT swallow a2!
        scrolled_up_live = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1 old"}]
        refreshed_live = {
            "status": "ready",
            "messages": [{"role": "user", "text": "q2"}, {"role": "assistant", "text": "a2 full completed reply"}],
        }
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path), \
             mock.patch.object(server, "read_conversation", return_value=refreshed_live) as read_mock:
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding, live_messages=scrolled_up_live, is_history_gap=True, allow_scroll_reveal=True
            )
        read_mock.assert_called_once()
        self.assertFalse(read_mock.call_args.kwargs.get("allow_scroll_reveal"))
        self.assertIn("a2 full completed reply", out)


if __name__ == "__main__":
    unittest.main()
