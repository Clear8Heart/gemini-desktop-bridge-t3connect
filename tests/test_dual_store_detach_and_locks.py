"""Regression tests for dual-store thread detachment and bounded _session_locks."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import acp_pool
import pool_state


class DualStoreDetachTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pool_db = self.dir / "pool-state.sqlite3"
        self.tasks_db = self.dir / "tasks.sqlite3"
        self.store = pool_state.PoolStateStore(self.pool_db)

    def _seed_tasks_db(self, rows: list[tuple[str, dict]]) -> None:
        conn = sqlite3.connect(str(self.tasks_db))
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL)")
                for row_id, item in rows:
                    conn.execute(
                        "INSERT INTO conversation(id, item) VALUES (?, ?)",
                        (row_id, json.dumps(item, ensure_ascii=False)),
                    )
        finally:
            conn.close()

    def _read_conv(self, row_id: str) -> dict:
        conn = sqlite3.connect(str(self.tasks_db))
        try:
            row = conn.execute("SELECT item FROM conversation WHERE id=?", (row_id,)).fetchone()
            self.assertIsNotNone(row)
            return json.loads(row[0])
        finally:
            conn.close()

    def test_detach_thread_binding_clears_both_stores_and_preserves_history(self):
        thread_id = "42107111-60cc-48cd-8c56-3d80264434bb"
        other_thread = "99999999-aaaa-bbbb-cccc-111111111111"
        self.store.record_sticky(
            [f"thread:{thread_id}", "session:sess-1"],
            "win-mac",
            binding_id="gemini-c06aaf412111fcd3797f9076",
            conversation_id="sidebar.conversation.c_afc8786129bbca9f",
            title="ADHD 巡检",
        )
        self._seed_tasks_db([
            (
                "gemini-c06aaf412111fcd3797f9076",
                {
                    "binding_id": "gemini-c06aaf412111fcd3797f9076",
                    "conversation_id": "sidebar.conversation.c_afc8786129bbca9f",
                    "t3_thread_id": thread_id,
                    "t3_thread_ids": [thread_id, other_thread],
                    "acp_session_id": "sess-1",
                    "messages": [{"role": "assistant", "text": "preserved history"}],
                },
            ),
        ])

        result = self.store.detach_thread_binding(
            [f"thread:{thread_id}", "session:sess-1"],
            acp_session="sess-1",
        )
        self.assertEqual(result, {"sticky_keys": 2, "tasks_detached": 1})

        sticky = self.store.lookup_sticky([f"thread:{thread_id}"])
        self.assertIsNotNone(sticky)
        self.assertIsNone(sticky["binding_id"])
        self.assertIsNone(sticky["conversation_id"])

        conv = self._read_conv("gemini-c06aaf412111fcd3797f9076")
        self.assertNotIn("t3_thread_id", conv)
        self.assertEqual(conv["t3_thread_ids"], [other_thread])
        self.assertNotIn("acp_session_id", conv)
        self.assertEqual(conv["messages"], [{"role": "assistant", "text": "preserved history"}])

    def test_detach_is_noop_when_tasks_db_missing(self):
        res = self.store.detach_thread_binding(["thread:missing-db"], thread_id="missing-db")
        self.assertEqual(res, {"sticky_keys": 1, "tasks_detached": 0})


class SessionLockPruningTests(unittest.TestCase):
    def test_session_locks_prune_oldest_inactive_unlocked_entries(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = pool_state.PoolConfig(nodes=[], state_db=Path(tmp.name) / "pool.sqlite3")
        router = acp_pool.ACPPoolRouter(cfg)
        router.MAX_SESSION_LOCKS = 8

        # Mark s0 active in session_nodes and hold lock on s1; both must survive pruning.
        router.session_nodes["s0"] = "win-mac"
        lock0 = router._session_lock("s0")
        lock1 = router._session_lock("s1")
        self.assertTrue(lock1.acquire(blocking=False))
        self.addCleanup(lock1.release)

        for idx in range(2, 12):
            router._session_lock(f"s{idx}")

        self.assertLessEqual(len(router._session_locks), 8)
        self.assertIs(router._session_locks.get("s0"), lock0)
        self.assertIs(router._session_locks.get("s1"), lock1)
        self.assertIn("s11", router._session_locks)


if __name__ == "__main__":
    unittest.main()
