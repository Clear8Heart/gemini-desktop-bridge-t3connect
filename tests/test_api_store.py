from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import typing
import unittest

from api_store import HOLD_OCCUPANCY_STATUSES, INITIAL_STATUS, TERMINAL_STATUSES, Store


class ApiStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "private_dir" / "nested" / "turns.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_python39_type_hints_and_constants(self) -> None:
        for fn in (Store.__init__, Store.create, Store.get, Store.update, Store.events, Store.open_turns):
            hints = typing.get_type_hints(fn)
            self.assertIsInstance(hints, dict)
        self.assertEqual(INITIAL_STATUS, "queued")
        self.assertEqual(TERMINAL_STATUSES, frozenset({"completed", "failed", "cancelled"}))
        self.assertEqual(HOLD_OCCUPANCY_STATUSES, frozenset({"verifying_delivery", "needs_input"}))

    def test_private_permissions_symlink_defense_and_short_transactions(self) -> None:
        old_umask = os.umask(0)
        try:
            store = Store(self.db_path)
            turn, created = store.create("c1", "k1", "fp1", "s1", "gemini-neon", "lamac")
            self.assertTrue(created)
            store.update("c1", turn["turn_id"], {"queued"}, "running", owner="lamac")
        finally:
            os.umask(old_umask)

        self.assertEqual(self.db_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "private_dir").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self.db_path}{suffix}")
            if sidecar.exists():
                self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)

        # Tighten pre-existing loose DB file permissions on reopen
        os.chmod(self.db_path, 0o644)
        Store(self.db_path)
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)

        # Verify short transactions: external connection can acquire IMMEDIATE write lock right away
        ext = sqlite3.connect(str(self.db_path), timeout=0.2, isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            ext.execute("ROLLBACK")
        finally:
            ext.close()

        # Reject :memory:, symlinks, and directory paths
        with self.assertRaises(ValueError):
            Store(Path(":memory:"))
        with self.assertRaises(ValueError):
            Store(self.root)

        sym_db = self.root / "sym.sqlite3"
        sym_db.symlink_to(self.db_path)
        with self.assertRaises(ValueError):
            Store(sym_db)

        sym_dir = self.root / "sym_dir"
        sym_dir.symlink_to(self.db_path.parent)
        with self.assertRaises(ValueError):
            Store(sym_dir / "other.sqlite3")

    def test_parameterized_sql_injection_safety(self) -> None:
        store = Store(self.db_path)
        evil = "'; DROP TABLE turns; DROP TABLE turn_events; --"
        turn, created = store.create(evil, evil, evil, evil, evil, evil)
        self.assertTrue(created)
        self.assertEqual(turn["client"], evil)
        self.assertEqual(turn["session_id"], evil)
        self.assertEqual(turn["model"], evil)
        self.assertEqual(turn["node"], evil)

        updated = store.update(evil, turn["turn_id"], {"queued"}, "running", detail=evil, note="测'试\"\\")
        self.assertEqual(updated["detail"], evil)
        self.assertEqual(store.get(evil, turn["turn_id"])["note"], "测'试\"\\")
        evs = store.events(evil, turn["turn_id"])
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[1]["detail"], evil)

    def test_create_idempotency_and_client_isolation(self) -> None:
        store = Store(self.db_path)
        t1, c1 = store.create("alice", "idem-1", "fp-a", "sess-1", "gemini-neon", "lamac")
        self.assertTrue(c1)
        self.assertEqual(
            set(t1.keys()),
            {"turn_id", "client", "session_id", "model", "node", "status", "continue_from_task_id"},
        )
        self.assertEqual(t1["status"], "queued")
        self.assertEqual(t1["client"], "alice")
        self.assertEqual(t1["session_id"], "sess-1")
        self.assertEqual(t1["model"], "gemini-neon")
        self.assertEqual(t1["node"], "lamac")
        self.assertIsNone(t1["continue_from_task_id"])

        # Same key + same fingerprint returns original turn without new events
        t1_dup, c1_dup = store.create("alice", "idem-1", "fp-a", "sess-1", "gemini-neon", "lamac")
        self.assertFalse(c1_dup)
        self.assertEqual(t1_dup, t1)
        self.assertEqual(len(store.events("alice", t1["turn_id"])), 1)

        # Progress turn (including dynamic model/node update), retry still returns latest persisted turn
        store.update("alice", t1["turn_id"], {"queued"}, "running", reply="partial")
        t1_retry, c1_retry = store.create("alice", "idem-1", "fp-a", "sess-1", "gemini-neon", "lamac")
        self.assertFalse(c1_retry)
        self.assertEqual(t1_retry["turn_id"], t1["turn_id"])
        self.assertEqual(t1_retry["status"], "running")
        self.assertEqual(t1_retry["reply"], "partial")

        # Same key with different fingerprint raises ValueError; same fingerprint returns stored original
        with self.assertRaises(ValueError):
            store.create("alice", "idem-1", "fp-DIFFERENT", "sess-1", "gemini-neon", "lamac")
        t1_orig, c1_orig = store.create("alice", "idem-1", "fp-a", None, "gemini-carbon", "win-mac")
        self.assertFalse(c1_orig)
        self.assertEqual(t1_orig["turn_id"], t1["turn_id"])
        self.assertEqual(t1_orig["session_id"], "sess-1")
        self.assertEqual(t1_orig["model"], "gemini-neon")
        self.assertEqual(t1_orig["node"], "lamac")

        # Another client using the same idempotency key and session_id is completely isolated
        t_bob, c_bob = store.create("bob", "idem-1", "fp-b", "sess-1", "gemini-helium", None)
        self.assertTrue(c_bob)
        self.assertNotEqual(t_bob["turn_id"], t1["turn_id"])
        self.assertIsNone(t_bob["continue_from_task_id"])

        # Cross-client access denied with KeyError across get, events, and update
        with self.assertRaises(KeyError):
            store.get("bob", t1["turn_id"])
        with self.assertRaises(KeyError):
            store.get("alice", "turn_nonexistent")
        with self.assertRaises(KeyError):
            store.events("bob", t1["turn_id"])
        with self.assertRaises(KeyError):
            store.events("alice", "turn_nonexistent")
        with self.assertRaises(KeyError):
            store.update("bob", t1["turn_id"], {"running"}, "cancelled")
        with self.assertRaises(KeyError):
            store.update("alice", "turn_nonexistent", {"queued"}, "cancelled")

    def test_session_occupancy_hold_states_and_continuation_chain(self) -> None:
        store = Store(self.db_path)

        # Standalone turns (key=None, session_id=None) can run concurrently for the same client
        s_a, created_a = store.create("alice", None, "fp-1", None, "gemini-auto", None)
        s_b, created_b = store.create("alice", None, "fp-1", None, "gemini-auto", None)
        self.assertTrue(created_a and created_b)
        self.assertNotEqual(s_a["turn_id"], s_b["turn_id"])
        self.assertIsNone(s_a["continue_from_task_id"])
        self.assertIsNone(s_b["continue_from_task_id"])

        # Bound session: queued, running, verifying_delivery, needs_input, recovering all block 2nd turn
        t1, _ = store.create("alice", "k-t1", "fp-t1", "s-main", "gemini-auto", None)
        for active_status in ("queued", "running", "verifying_delivery", "needs_input", "recovering"):
            if t1["status"] != active_status:
                t1 = store.update("alice", t1["turn_id"], {t1["status"]}, active_status)
            with self.assertRaises(ValueError, msg=f"Status {active_status} must hold session occupancy"):
                store.create("alice", f"k-blocked-{active_status}", "fp-2", "s-main", "gemini-neon", None)
            self.assertIn(t1["turn_id"], {t["turn_id"] for t in store.open_turns()})

        # Different session for the same client is unaffected
        t_other_sess, created_other = store.create("alice", None, "fp-other", "s-second", "gemini-neon", None)
        self.assertTrue(created_other)
        self.assertIsNone(t_other_sess["continue_from_task_id"])

        # If first turn in s-second fails or cancels, next turn has continue_from_task_id=None
        store.update("alice", t_other_sess["turn_id"], {"queued"}, "failed", code="err")
        t_other_2, _ = store.create("alice", None, "fp-other-2", "s-second", "gemini-neon", None)
        self.assertIsNone(t_other_2["continue_from_task_id"])
        store.update("alice", t_other_2["turn_id"], {"queued"}, "cancelled")
        t_other_3, _ = store.create("alice", None, "fp-other-3", "s-second", "gemini-neon", None)
        self.assertIsNone(t_other_3["continue_from_task_id"])

        # Complete t1 in s-main -> next turn gets t1 as continue_from_task_id
        store.update("alice", t1["turn_id"], {"recovering"}, "completed", text="answer 1")
        t2, _ = store.create("alice", "k-t2", "fp-t2", "s-main", "gemini-neon", "lamac")
        self.assertEqual(t2["continue_from_task_id"], t1["turn_id"])

        # Fail t2 -> t3 must still continue from t1 (the last *successful* turn), not failed t2
        store.update("alice", t2["turn_id"], {"queued"}, "failed", code="node_lost")
        t3, _ = store.create("alice", "k-t3", "fp-t3", "s-main", "gemini-neon", "lamac")
        self.assertEqual(t3["continue_from_task_id"], t1["turn_id"])

        # Cancel t3 -> t4 still continues from t1
        store.update("alice", t3["turn_id"], {"queued"}, "cancelled")
        t4, _ = store.create("alice", "k-t4", "fp-t4", "s-main", "gemini-neon", "lamac")
        self.assertEqual(t4["continue_from_task_id"], t1["turn_id"])

        # Complete t4 -> t5 continues from t4
        store.update("alice", t4["turn_id"], {"queued"}, "completed", text="answer 4")
        t5, _ = store.create("alice", "k-t5", "fp-t5", "s-main", "gemini-neon", "lamac")
        self.assertEqual(t5["continue_from_task_id"], t4["turn_id"])

    def test_conditional_update_events_cursor_and_ownership_version(self) -> None:
        store = Store(self.db_path)
        t, _ = store.create("c1", "k1", "fp1", "s1", None, None)
        tid = t["turn_id"]

        # Reject bare string expected (prevents substring match bugs)
        with self.assertRaises(ValueError):
            store.update("c1", tid, "queued", "running")  # type: ignore[arg-type]

        # Reject immutable fields and invalid values
        for dup_arg in ("turn_id", "client", "status"):
            with self.assertRaises(TypeError):
                store.update("c1", tid, {"queued"}, "running", **{dup_arg: "override"})
        for bad_field in ("session_id", "continue_from_task_id", "key", "idempotency_key", "fingerprint", "seq"):
            with self.assertRaises(ValueError):
                store.update("c1", tid, {"queued"}, "running", **{bad_field: "override"})
        with self.assertRaises(ValueError):
            store.update("c1", tid, {"queued"}, "running", bad_obj=object())
        with self.assertRaises(ValueError):
            store.update("c1", tid, {"queued"}, "running", bad_nan=float("nan"))

        # Mismatched expected raises ValueError and writes zero events
        with self.assertRaises(ValueError):
            store.update("c1", tid, {"running", "needs_input"}, "completed")
        self.assertEqual(store.get("c1", tid)["status"], "queued")
        self.assertEqual(len(store.events("c1", tid)), 1)

        # Valid transitions across list/tuple/frozenset expected + ADR 0013 ownership_version
        u1 = store.update(
            "c1", tid, ["queued"], "running",
            model="gemini-neon", node="lamac", owner="lamac", ownership_version=1, lease_until=100.0,
        )
        self.assertEqual(u1["model"], "gemini-neon")
        self.assertEqual(u1["node"], "lamac")
        self.assertEqual(u1["owner"], "lamac")
        self.assertEqual(u1["ownership_version"], 1)

        # Same ownership_version allowed for lease renewal; lower ownership_version rejected
        store.update("c1", tid, ("running",), "verifying_delivery", ownership_version=1, lease_until=130.0)
        store.update("c1", tid, {"verifying_delivery"}, "needs_input", ownership_version=2, question_id="q-1")
        with self.assertRaises(ValueError):
            store.update("c1", tid, {"needs_input"}, "running", ownership_version=1)

        u_done = store.update(
            "c1", tid, frozenset({"needs_input", "running"}), "completed",
            ownership_version=2, text="final reply",
        )
        self.assertEqual(u_done["status"], "completed")
        self.assertEqual(u_done["text"], "final reply")
        self.assertEqual(u_done["question_id"], "q-1")
        self.assertEqual(store.open_turns(), [])

        # Terminal turn cannot be reopened or modified even if current status is in expected
        for target in ("queued", "running", "failed", "cancelled", "completed"):
            with self.assertRaises(ValueError):
                store.update("c1", tid, {"completed"}, target)

        # Event sequence & cursor replay
        all_events = store.events("c1", tid)
        self.assertEqual([e["seq"] for e in all_events], [1, 2, 3, 4, 5])
        self.assertEqual(
            [e["status"] for e in all_events],
            ["queued", "running", "verifying_delivery", "needs_input", "completed"],
        )
        for ev in all_events:
            self.assertEqual(ev["turn_id"], tid)
        self.assertEqual(all_events[1]["node"], "lamac")
        self.assertEqual(all_events[3]["question_id"], "q-1")
        self.assertEqual(all_events[4]["text"], "final reply")

        self.assertEqual(store.events("c1", tid, after=3), all_events[3:])
        self.assertEqual(store.events("c1", tid, after=5), [])
        for bad_after in (-1, True, "0"):
            with self.assertRaises(ValueError):
                store.events("c1", tid, after=bad_after)  # type: ignore[arg-type]

    def test_restart_persistence_and_no_auto_resend(self) -> None:
        store1 = Store(self.db_path)
        t_verify, _ = store1.create("c1", "k-v", "fp-v", "s-v", "gemini-neon", "lamac")
        store1.update("c1", t_verify["turn_id"], {"queued"}, "verifying_delivery", may_have_submitted=True)

        t_input, _ = store1.create("c1", "k-i", "fp-i", "s-i", "gemini-neon", "win-mac")
        store1.update("c1", t_input["turn_id"], {"queued"}, "needs_input", question_id="q-42")

        t_done, _ = store1.create("c1", "k-d", "fp-d", "s-done", "gemini-neon", "lamac")
        store1.update("c1", t_done["turn_id"], {"queued"}, "completed", text="done")
        del store1

        # Re-open in a separate subprocess with isolated temporary HOME (/usr/bin/python3 -B)
        bridge_dir = str(Path(__file__).resolve().parents[1] / "bridge")
        probe_code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from api_store import Store\n"
            "s = Store(Path(sys.argv[1]))\n"
            "opens = [(t['turn_id'], t['status']) for t in s.open_turns()]\n"
            "dup, created = s.create('c1', 'k-v', 'fp-v', 's-v', 'gemini-neon', 'lamac')\n"
            "blocked = False\n"
            "try:\n"
            "    s.create('c1', 'k-v2', 'fp-v2', 's-v', 'gemini-neon', 'lamac')\n"
            "except ValueError:\n"
            "    blocked = True\n"
            "cont_turn, cont_created = s.create('c1', 'k-d2', 'fp-d2', 's-done', 'gemini-neon', 'lamac')\n"
            "s.update('c1', sys.argv[2], {'verifying_delivery'}, 'completed', text='reconciled')\n"
            "evs = s.events('c1', sys.argv[2])\n"
            "print(json.dumps({\n"
            "    'opens': opens,\n"
            "    'dup_created': created,\n"
            "    'dup_status': dup['status'],\n"
            "    'blocked_verify_session': blocked,\n"
            "    'cont_created': cont_created,\n"
            "    'cont_from': cont_turn['continue_from_task_id'],\n"
            "    'seqs': [e['seq'] for e in evs],\n"
            "    'statuses': [e['status'] for e in evs],\n"
            "}))\n"
        )
        home_dir = self.root / "isolated_home"
        home_dir.mkdir(mode=0o700)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home_dir),
            "TMPDIR": str(self.root),
            "PYTHONPATH": bridge_dir,
        }
        proc = subprocess.run(
            ["/usr/bin/python3", "-B", "-c", probe_code, str(self.db_path), t_verify["turn_id"]],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        # Must NOT auto-requeue verifying_delivery or needs_input on restart
        self.assertEqual(
            out["opens"],
            [[t_verify["turn_id"], "verifying_delivery"], [t_input["turn_id"], "needs_input"]],
        )
        self.assertFalse(out["dup_created"])
        self.assertEqual(out["dup_status"], "verifying_delivery")
        self.assertTrue(out["blocked_verify_session"])
        self.assertTrue(out["cont_created"])
        self.assertEqual(out["cont_from"], t_done["turn_id"])
        self.assertEqual(out["seqs"], [1, 2, 3])
        self.assertEqual(out["statuses"], ["queued", "verifying_delivery", "completed"])

    def test_concurrent_threads_and_subprocesses_retries_and_updates(self) -> None:
        # 1. Multi-thread, multi-Store-instance race on same idempotency key
        Store(self.db_path)
        barrier = threading.Barrier(16)

        def idem_worker(idx: int) -> typing.Tuple[str, bool]:
            local_store = Store(self.db_path) if idx % 2 == 0 else shared_store
            barrier.wait()
            turn, created = local_store.create("c-race", "shared-key", "fp-same", "sess-race", "gemini-neon", "lamac")
            return turn["turn_id"], created

        shared_store = Store(self.db_path)
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(idem_worker, range(16)))

        turn_ids = {tid for tid, _ in results}
        created_count = sum(1 for _, c in results if c)
        self.assertEqual(len(turn_ids), 1)
        self.assertEqual(created_count, 1)
        winner_tid = next(iter(turn_ids))
        self.assertEqual(len(shared_store.events("c-race", winner_tid)), 1)

        # 2. Multi-thread race to claim queued -> running on the same turn
        upd_barrier = threading.Barrier(12)

        def claim_worker(idx: int) -> typing.Optional[str]:
            local_store = Store(self.db_path)
            upd_barrier.wait()
            try:
                res = local_store.update("c-race", winner_tid, {"queued"}, "running", owner=f"w-{idx}")
                return res["owner"]
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            owners = [o for o in pool.map(claim_worker, range(12)) if o is not None]
        self.assertEqual(len(owners), 1)
        self.assertEqual(shared_store.get("c-race", winner_tid)["owner"], owners[0])
        self.assertEqual([e["seq"] for e in shared_store.events("c-race", winner_tid)], [1, 2])

        # 3. Multi-thread race to create unkeyed second turn in a fresh session
        sess_barrier = threading.Barrier(12)

        def sess_worker(_idx: int) -> typing.Optional[str]:
            local_store = Store(self.db_path)
            sess_barrier.wait()
            try:
                t, c = local_store.create("c-race", None, "fp-unkeyed", "sess-unkeyed", "gemini-neon", None)
                return t["turn_id"] if c else None
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            sess_winners = [w for w in pool.map(sess_worker, range(12)) if w is not None]
        self.assertEqual(len(sess_winners), 1)

        # 4. Multi-process race with /usr/bin/python3 -B and temporary HOME
        mp_db = self.root / "mp" / "turns.sqlite3"
        bridge_dir = str(Path(__file__).resolve().parents[1] / "bridge")
        worker_script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from api_store import Store\n"
            "s = Store(Path(sys.argv[1]))\n"
            "t, created = s.create('mp-client', 'mp-key', 'mp-fp', 'mp-sess', 'gemini-neon', 'lamac')\n"
            "won_update = False\n"
            "try:\n"
            "    s.update('mp-client', t['turn_id'], {'queued'}, 'running', worker=sys.argv[2])\n"
            "    won_update = True\n"
            "except ValueError:\n"
            "    pass\n"
            "print(json.dumps({'turn_id': t['turn_id'], 'created': created, 'won_update': won_update}))\n"
        )
        home_dir = self.root / "mp_home"
        home_dir.mkdir(mode=0o700)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home_dir),
            "TMPDIR": str(self.root),
            "PYTHONPATH": bridge_dir,
        }
        procs = [
            subprocess.Popen(
                ["/usr/bin/python3", "-B", "-c", worker_script, str(mp_db), f"p-{i}"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(8)
        ]
        mp_results = []
        for p in procs:
            out, err = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, err)
            mp_results.append(json.loads(out.strip()))

        self.assertEqual(len({r["turn_id"] for r in mp_results}), 1)
        self.assertEqual(sum(1 for r in mp_results if r["created"]), 1)
        self.assertEqual(sum(1 for r in mp_results if r["won_update"]), 1)
        mp_store = Store(mp_db)
        mp_tid = mp_results[0]["turn_id"]
        self.assertEqual([e["seq"] for e in mp_store.events("mp-client", mp_tid)], [1, 2])


if __name__ == "__main__":
    unittest.main()
