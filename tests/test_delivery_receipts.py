import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

import acp  # noqa: E402
import acp_sync  # noqa: E402
import chatstore  # noqa: E402
import delivery_receipts  # noqa: E402
import server  # noqa: E402


def _make_fake_chatstore(db_path: Path, chat_uuid: str, robin_id: str, turns: list[tuple]):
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


def _turn(idx: int, uid: str, role: str, *, size: int = 50, opt: int = 2, created_at: float = 819184700.0) -> dict:
    return {
        "index": idx,
        "uuid": uid,
        "role": role,
        "bytes": size,
        "opt": opt,
        "created_at": created_at + idx,
    }


class DeliveryReceiptsUnitTests(unittest.TestCase):
    def test_concurrent_app_turns_mark_only_frontier_head_and_duplicate_is_idempotent(self):
        stored = {
            "messages": [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}],
            "sync_cursor": [],
        }
        turns = [
            _turn(0, "u0", "user"),
            _turn(1, "a1", "assistant"),
            _turn(2, "u2", "user"),
            _turn(3, "a3", "assistant"),
        ]

        plan1 = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_turns_count=2,
            identity_fn=server.message_identity,
            now=100.0,
        )
        self.assertEqual(plan1["reason"], "matched_frontier_head")
        self.assertEqual([t["uuid"] for t in plan1["turns_to_mark"]], ["u0", "a1"])
        self.assertIn("u0", stored["synced_uuids"])
        self.assertIn("a1", stored["synced_uuids"])
        self.assertNotIn("u2", stored["synced_uuids"])
        self.assertNotIn("a3", stored["synced_uuids"])

        # Duplicate sync call must NOT advance into concurrent u2/a3.
        plan2 = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_turns_count=2,
            identity_fn=server.message_identity,
            now=101.0,
        )
        self.assertEqual(plan2["turns_to_mark"], [])
        self.assertEqual(plan2["reason"], "duplicate_cursor_unchanged")
        self.assertEqual(set(stored["synced_uuids"].keys()), {"u0", "a1"})

    def test_duplicate_explicit_delivered_messages_does_not_swallow_concurrent_turns(self):
        own_turn = [{"role": "user", "text": "q2"}, {"role": "assistant", "text": "a2"}]
        stored = {
            "messages": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
                *own_turn,
            ],
            "sync_cursor": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
            ],
            "synced_uuids": {
                "u0": {"index": 0, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        }
        turns = [
            _turn(0, "u0", "user"),
            _turn(1, "a1", "assistant"),
            _turn(2, "u2", "user"),
            _turn(3, "a2", "assistant"),
            _turn(4, "u4", "user"),
            _turn(5, "a5", "assistant"),
        ]

        plan1 = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=own_turn,
            identity_fn=server.message_identity,
            now=200.0,
        )
        self.assertEqual([t["uuid"] for t in plan1["turns_to_mark"]], ["u2", "a2"])
        self.assertEqual(set(stored["synced_uuids"].keys()), {"u0", "a1", "u2", "a2"})

        # Replaying the exact same receipt must not advance into u4/a5.
        plan2 = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=own_turn,
            identity_fn=server.message_identity,
            now=201.0,
        )
        self.assertEqual(plan2["turns_to_mark"], [])
        self.assertEqual(plan2["reason"], "duplicate_already_in_cursor")
        self.assertNotIn("u4", stored["synced_uuids"])
        self.assertNotIn("a5", stored["synced_uuids"])

    def test_uncertain_preexisting_gap_conservatively_does_not_advance(self):
        # q_app/a_app happened in Gemini App before own_turn (q2/a2), so msgs != cursor + own_turn.
        own_turn = [{"role": "user", "text": "q2"}, {"role": "assistant", "text": "a2"}]
        stored = {
            "messages": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
                {"role": "user", "text": "q_app"},
                {"role": "assistant", "text": "a_app"},
                *own_turn,
            ],
            "sync_cursor": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
            ],
            "synced_uuids": {
                "u0": {"index": 0, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a1": {"index": 1, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        }
        turns = [
            _turn(0, "u0", "user"),
            _turn(1, "a1", "assistant"),
            _turn(2, "u_app", "user"),
            _turn(3, "a_app", "assistant"),
            _turn(4, "u2", "user"),
            _turn(5, "a2", "assistant"),
        ]

        plan = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=own_turn,
            identity_fn=server.message_identity,
            now=300.0,
        )
        self.assertEqual(plan["turns_to_mark"], [])
        self.assertFalse(plan["advance_sync_cursor"])
        self.assertEqual(plan["reason"], "delta_mismatch_with_delivered")
        self.assertEqual(set(stored["synced_uuids"].keys()), {"u0", "a1"})
        self.assertEqual(len(stored["sync_cursor"]), 2)

    def test_uncertain_frontier_role_mismatch_conservatively_does_not_advance(self):
        stored = {
            "messages": [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}],
            "sync_cursor": [],
        }
        # ChatStore only flushed user turn so far (missing assistant turn).
        turns = [_turn(0, "u0", "user")]
        plan = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=stored["messages"],
            identity_fn=server.message_identity,
        )
        self.assertEqual(plan["turns_to_mark"], [])
        self.assertFalse(plan["advance_sync_cursor"])
        self.assertEqual(plan["reason"], "uncertain_frontier_mismatch")
        self.assertNotIn("synced_uuids", stored)
        self.assertEqual(stored["sync_cursor"], [])

    def test_historical_holes_below_watermark_do_not_misalign_new_delivery(self):
        # Indices 3..18 are legacy historical holes below watermark 20; 21..22 delivered; 23..24 concurrent.
        own_turn = [{"role": "user", "text": "q21"}, {"role": "assistant", "text": "a22"}]
        stored = {
            "messages": [
                {"role": "user", "text": "q19"},
                {"role": "assistant", "text": "a20"},
                *own_turn,
            ],
            "sync_cursor": [
                {"role": "user", "text": "q19"},
                {"role": "assistant", "text": "a20"},
            ],
            "synced_uuids": {
                "u1": {"index": 1, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a2": {"index": 2, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "u19": {"index": 19, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a20": {"index": 20, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        }
        turns = [
            _turn(i, f"{'u' if i % 2 == 1 else 'a'}{i}", "user" if i % 2 == 1 else "assistant")
            for i in range(1, 25)
        ]

        plan = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=own_turn,
            identity_fn=server.message_identity,
            now=400.0,
        )
        self.assertEqual([t["uuid"] for t in plan["turns_to_mark"]], ["u21", "a22"])
        self.assertIn("u21", stored["synced_uuids"])
        self.assertIn("a22", stored["synced_uuids"])
        self.assertNotIn("u23", stored["synced_uuids"])
        self.assertNotIn("a24", stored["synced_uuids"])
        # Historical holes remain untouched by delivery receipt (not confused with new turn).
        self.assertNotIn("u3", stored["synced_uuids"])

    def test_sliding_window_viewport_matches_contiguous_tail_and_preserves_concurrent(self):
        own_turn = [{"role": "user", "text": "q3"}, {"role": "assistant", "text": "a3"}]
        stored = {
            "messages": [
                {"role": "user", "text": "q2"},
                {"role": "assistant", "text": "a2"},
                *own_turn,
            ],
            "sync_cursor": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
                {"role": "user", "text": "q2"},
                {"role": "assistant", "text": "a2"},
            ],
            "synced_uuids": {
                "u1": {"index": 1, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a1": {"index": 2, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "u2": {"index": 3, "role": "user", "opt": 2, "bytes": 50, "synced_at": 1.0},
                "a2": {"index": 4, "role": "assistant", "opt": 2, "bytes": 50, "synced_at": 1.0},
            },
        }
        turns = [
            _turn(1, "u1", "user"),
            _turn(2, "a1", "assistant"),
            _turn(3, "u2", "user"),
            _turn(4, "a2", "assistant"),
            _turn(5, "u3", "user"),
            _turn(6, "a3", "assistant"),
            _turn(7, "u4", "user"),
            _turn(8, "a4", "assistant"),
        ]

        plan = delivery_receipts.apply_delivery_receipt(
            stored,
            turns,
            delivered_messages=own_turn,
            identity_fn=server.message_identity,
        )
        self.assertEqual([t["uuid"] for t in plan["turns_to_mark"]], ["u3", "a3"])
        self.assertNotIn("u4", stored["synced_uuids"])
        self.assertNotIn("a4", stored["synced_uuids"])

    def test_explicit_delivered_uuids_marks_head_only_and_rejects_skip(self):
        stored = {
            "messages": [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}],
            "sync_cursor": [],
        }
        turns = [
            _turn(0, "u0", "user"),
            _turn(1, "a1", "assistant"),
            _turn(2, "u2", "user"),
            _turn(3, "a3", "assistant"),
        ]
        # Attempting to mark u2/a3 while u0/a1 are still unsynced is conservatively rejected.
        skip_plan = delivery_receipts.apply_delivery_receipt(
            stored, turns, delivered_uuids=["u2", "a3"]
        )
        self.assertEqual(skip_plan["turns_to_mark"], [])
        self.assertEqual(skip_plan["reason"], "non_contiguous_delivered_uuids")

        # Marking u0/a1 succeeds, and repeating u0/a1 is idempotent.
        ok_plan = delivery_receipts.apply_delivery_receipt(
            stored, turns, delivered_uuids=["u0", "a1"]
        )
        self.assertEqual([t["uuid"] for t in ok_plan["turns_to_mark"]], ["u0", "a1"])
        dup_plan = delivery_receipts.apply_delivery_receipt(
            stored, turns, delivered_uuids=["u0", "a1"]
        )
        self.assertEqual(dup_plan["turns_to_mark"], [])
        self.assertEqual(dup_plan["reason"], "duplicate_delivered_uuids")
        self.assertNotIn("u2", stored["synced_uuids"])


class FinalizeAndSyncIntegrationTests(unittest.TestCase):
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

    def _seed_conv(self, *, binding_id="gemini-dr0000000000000000000001", conv_id="sidebar.conversation.c_dr123",
                   messages=None, sync_cursor=None, synced_uuids=None):
        rec = {
            "binding_id": binding_id,
            "conversation_id": conv_id,
            "title": "Delivery Receipts Test",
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

    def test_broken_pipe_keeps_original_reply_and_sync_retries_exactly_once(self):
        messages = [{'role':'user','text':'one'}, {'role':'assistant','text':'first answer'}]
        binding = self._seed_conv(messages=messages, sync_cursor=[], synced_uuids={})
        task = 'acp-output-retry'
        with server.journal() as db:
            server.save(db, dict(task_id=task, status='completed', mode='task', binding_id=binding,
                                 prompt_text='one', reply='first answer'))
        turns = [_turn(i, uid, role) for i, (uid, role) in enumerate([
            ('u0', 'user'), ('a1', 'assistant'), ('u2', 'user'), ('a3', 'assistant')])]
        agent = acp.Agent.__new__(acp.Agent)
        emitted = []
        with mock.patch.object(chatstore, 'read_chatstore_turns', return_value={'turns':turns}):
            with self.assertRaises(BrokenPipeError):
                agent.sync_task(binding, task, threading.Event(), emit=mock.Mock(side_effect=BrokenPipeError()))
            with server.read_journal() as db:
                record = server.read_task(db, task)
                self.assertFalse(record.get('acp_delivered'))
                self.assertFalse(record.get('delivery_claimed_at'))
                self.assertEqual(server.binding(db, binding)['sync_cursor'], [])
            for _ in range(2):
                agent.sync_task(binding, task, threading.Event(), emit=emitted.append)
        self.assertEqual(emitted, ['first answer'])
        with server.read_journal() as db:
            self.assertTrue(server.read_task(db, task)['acp_delivered'])
            self.assertEqual(set(server.binding(db,binding)['synced_uuids']), {'u0','a1'})

    def test_finalize_completed_turn_does_not_align_tail_or_mark_concurrent_app_turns(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=[])
        _make_fake_chatstore(
            self.store_path,
            "c_dr123",
            "dr123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        agent = acp.Agent.__new__(acp.Agent)
        agent.state_lock = threading.Lock()
        agent.selections = {}
        agent.active_task_ids = {}
        agent._pending_goal_turn_prefix = {}
        emitted = []
        agent.text = lambda _s, _role, txt: emitted.append(txt)
        agent.update = lambda _s, _payload: None

        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            agent._finalize_completed_turn(
                "sess-1",
                "pend-1",
                binding,
                "acp-task-1",
                "q1",
                {"status": "completed", "reply": "a1", "binding_id": binding},
                {"toolCallId": "tc-1"},
                ("", False),
                threading.Event(),
            )

        self.assertEqual(emitted, ["a1"])
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        synced_map = stored.get("synced_uuids", {})
        self.assertIn("u0", synced_map)
        self.assertIn("a1", synced_map)
        self.assertNotIn("u2", synced_map)
        self.assertNotIn("a3", synced_map)

        # Calling _finalize_completed_turn again (duplicate) must still leave u2/a3 unsynced.
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            agent._finalize_completed_turn(
                "sess-1",
                "pend-1",
                binding,
                "acp-task-1",
                "q1",
                {"status": "completed", "reply": "a1", "binding_id": binding},
                {"toolCallId": "tc-1"},
                ("", False),
                threading.Event(),
            )
        with server.read_journal() as db:
            stored2 = server.binding(db, binding)
        self.assertEqual(set(stored2.get("synced_uuids", {}).keys()), {"u0", "a1"})

    def test_advance_sync_cursor_duplicate_call_leaves_concurrent_turns_unsynced_for_delta(self):
        msgs = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
        binding = self._seed_conv(messages=msgs, sync_cursor=[])
        _make_fake_chatstore(
            self.store_path,
            "c_dr123",
            "dr123",
            [
                (0, "u0", 1, 10, 1),
                (1, "a1", 0, 50, 2),
                (2, "u2", 1, 12, 1),
                (3, "a3", 0, 120, 4),
            ],
        )
        with mock.patch.object(chatstore, "discover_chatstore_path", return_value=self.store_path):
            acp_sync.SyncMixin._advance_sync_cursor(binding, delivered_turns_count=2)
            # Duplicate call immediately after: must NOT mark u2/a3.
            acp_sync.SyncMixin._advance_sync_cursor(binding, delivered_turns_count=2)
            out = acp_sync.SyncMixin._deliver_stored_delta(
                binding,
                live_messages=[{"role": "user", "text": "q2"}, {"role": "assistant", "text": "a3 from app"}],
                is_history_gap=True,
                allow_scroll_reveal=False,
            )
        self.assertIn("a3 from app", out)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
        self.assertEqual(set(stored.get("synced_uuids", {}).keys()), {"u0", "a1", "u2", "a3"})


if __name__ == "__main__":
    unittest.main()
