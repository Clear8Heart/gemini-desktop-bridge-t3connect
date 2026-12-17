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
            out = acp_sync.SyncMixin._deliver_stored_delta(binding, live_messages=[], is_history_gap=True)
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
            out = acp_sync.SyncMixin._deliver_stored_delta(binding, live_messages=live_msgs, is_history_gap=True)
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


if __name__ == "__main__":
    unittest.main()
