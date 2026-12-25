#!/usr/bin/env python3
"""Phase 3 chaos, delivery, pool modularization, and 347-skill discovery tests."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

BRIDGE_DIR = Path.home() / "Library/Application Support/Gemini Desktop Bridge"
sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_pool  # noqa: E402
import acp_skills  # noqa: E402
import acp_sync  # noqa: E402
import pool_state  # noqa: E402
import pool_transport  # noqa: E402
import server  # noqa: E402


class Phase3Tests(unittest.TestCase):
    def test_blu50_broken_pipe_rollback_and_recovery_delivery(self):
        with tempfile.TemporaryDirectory(prefix="bridge-p3-") as td:
            old_support = server.SUPPORT
            server.SUPPORT = Path(td)
            try:
                item = {
                    "task_id": "acp-chaos-broken-pipe",
                    "status": "completed",
                    "mode": "task",
                    "reply": "Important final answer from Gemini.",
                    "reply_markdown": "Important final answer from Gemini.",
                    "created_at": time.time(),
                    "updated_at": time.time(),
                }
                with server.journal(wait_seconds=2) as db:
                    server.save(db, item)

                def failing_emit(_text):
                    raise BrokenPipeError("SSH pipe closed mid-delivery")

                with server.journal(wait_seconds=2) as db:
                    cur = server.read_task(db, "acp-chaos-broken-pipe")
                    with self.assertRaises(BrokenPipeError):
                        acp_sync.SyncMixin.deliver_reply(db, cur, server.expose(cur), failing_emit)

                # Must NOT be marked delivered; must be marked detached & claim cleared
                with server.read_journal() as db:
                    after_fail = server.read_task(db, "acp-chaos-broken-pipe")
                self.assertFalse(after_fail.get("acp_delivered"))
                self.assertTrue(after_fail.get("acp_track_detached"))
                self.assertIsNone(after_fail.get("delivery_claimed_at"))

                # Subsequent /sync recovery must deliver cleanly and mark delivered=True
                received: list[str] = []
                with server.journal(wait_seconds=2) as db:
                    cur = server.read_task(db, "acp-chaos-broken-pipe")
                    acp_sync.SyncMixin.deliver_reply(db, cur, server.expose(cur), received.append)

                self.assertEqual(len(received), 1)
                self.assertIn("Important final answer", received[0])
                with server.read_journal() as db:
                    after_ok = server.read_task(db, "acp-chaos-broken-pipe")
                self.assertTrue(after_ok.get("acp_delivered"))
                self.assertFalse(after_ok.get("acp_track_detached"))

                # Third attempt must refuse duplicate delivery
                with server.journal(wait_seconds=2) as db:
                    cur = server.read_task(db, "acp-chaos-broken-pipe")
                    msg = acp_sync.SyncMixin.deliver_reply(db, cur, server.expose(cur), received.append)
                self.assertEqual(len(received), 1)
                self.assertIn("已经投递过", msg)
            finally:
                server.SUPPORT = old_support

    def test_blu50_takeover_blocks_old_process_and_claim_blocks_race(self):
        with tempfile.TemporaryDirectory(prefix="bridge-p3-takeover-") as td:
            old_support = server.SUPPORT
            server.SUPPORT = Path(td)
            try:
                other_alive_pid = os.getppid()
                self.assertNotEqual(other_alive_pid, os.getpid())
                item = {
                    "task_id": "acp-chaos-takeover",
                    "status": "completed",
                    "mode": "task",
                    "reply": "Should not be emitted by stale owner",
                    "acp_takeover_by": other_alive_pid,
                    "created_at": time.time(),
                    "updated_at": time.time(),
                }
                with server.journal(wait_seconds=2) as db:
                    server.save(db, item)

                emitted: list[str] = []
                with server.journal(wait_seconds=2) as db:
                    cur = server.read_task(db, "acp-chaos-takeover")
                    acp_sync.SyncMixin.deliver_reply(db, cur, server.expose(cur), emitted.append)
                self.assertEqual(emitted, [])
                with server.read_journal() as db:
                    saved = server.read_task(db, "acp-chaos-takeover")
                self.assertFalse(saved.get("acp_delivered"))

                # In-flight claim blocks concurrent duplicate delivery
                item2 = {
                    "task_id": "acp-chaos-claim",
                    "status": "completed",
                    "mode": "task",
                    "reply": "In flight",
                    "delivery_claimed_at": time.time(),
                    "created_at": time.time(),
                    "updated_at": time.time(),
                }
                with server.journal(wait_seconds=2) as db:
                    server.save(db, item2)
                with server.journal(wait_seconds=2) as db:
                    cur2 = server.read_task(db, "acp-chaos-claim")
                    msg = acp_sync.SyncMixin.deliver_reply(db, cur2, server.expose(cur2), emitted.append)
                self.assertEqual(emitted, [])
                self.assertIn("正在投递中", msg)
            finally:
                server.SUPPORT = old_support

    def test_pool_state_and_transport_modular_api(self):
        # Re-export compatibility on acp_pool
        self.assertIs(acp_pool.PoolStateStore, pool_state.PoolStateStore)
        self.assertIs(acp_pool.PoolWorker, pool_transport.PoolWorker)
        self.assertIs(acp_pool.select_idle_node, pool_transport.select_idle_node)

        # Silent failover safety boundaries
        self.assertTrue(pool_state.is_silent_failover_error("Gemini node 'win-mac' disconnected."))
        self.assertTrue(pool_state.is_silent_failover_error("screen_locked on target"))
        self.assertFalse(pool_state.is_silent_failover_error("Gemini may have received the message"))
        self.assertFalse(pool_state.is_silent_failover_error("submission_unconfirmed"))

        with tempfile.TemporaryDirectory(prefix="bridge-p3-pool-") as td:
            store = pool_state.PoolStateStore(Path(td) / "pool.sqlite3")
            store.record_sticky(["sess:s1", "bind:b1"], "win-mac", binding_id="b1", title="Demo")
            hit = store.lookup_sticky(["sess:s1"])
            self.assertIsNotNone(hit)
            self.assertEqual(hit["node_id"], "win-mac")
            store.set_setting("default_node", "deemac")
            self.assertEqual(store.get_setting("default_node"), "deemac")

            # select_idle_node skips offline/busy nodes and picks best idle node
            n_win = pool_state.NodeConfig(id="win-mac", label="win-mac", is_local=False, hosts=["win-mac"])
            n_dee = pool_state.NodeConfig(id="deemac", label="deemac", is_local=True, hosts=[])
            probes = {
                "win-mac": {"node_id": "win-mac", "node": n_win, "ready": False, "error": "ssh timeout"},
                "deemac": {
                    "node_id": "deemac",
                    "node": n_dee,
                    "ready": True,
                    "idle": True,
                    "is_local": True,
                    "latency_ms": 15.0,
                    "active_tasks": 0,
                    "load_score": 0,
                    "runtime_kind": "native",
                },
            }
            chosen = pool_transport.select_idle_node(probes, store)
            self.assertEqual(chosen["node_id"], "deemac")

    def test_acp_skills_discovers_cloud_skills_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary_dir = Path(tmp) / "gemini-skills"
            cloud_dir = Path(tmp) / "cloud-skills-repo"
            # Seed isolated skill dirs (precedence + frontmatter + reserved-name filtering)
            for root, name, desc in [
                (primary_dir, "systematic-debugging", "Primary override debugging skill"),
                (cloud_dir, "systematic-debugging", "Cloud fallback debugging skill"),
                (cloud_dir, "code-review", "Structured code review workflow"),
                (cloud_dir, "sync", "Reserved builtin name should be ignored"),
            ]:
                d = root / name
                d.mkdir(parents=True, exist_ok=True)
                (d / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n",
                    encoding="utf-8",
                )
            # Invalid entry without frontmatter must be skipped
            bad_dir = cloud_dir / "broken-skill"
            bad_dir.mkdir(parents=True, exist_ok=True)
            (bad_dir / "SKILL.md").write_text("# missing frontmatter\n", encoding="utf-8")

            skill_dirs = (primary_dir, cloud_dir)
            cmds, skill_map = acp_skills.discover_skill_commands(skill_dirs=skill_dirs)
            self.assertEqual(set(skill_map.keys()), {"systematic-debugging", "code-review"})
            self.assertEqual(skill_map["systematic-debugging"], (primary_dir / "systematic-debugging" / "SKILL.md").resolve())
            self.assertTrue(any(c["name"] == "sync" for c in cmds))
            self.assertTrue(any(c["name"] == "systematic-debugging" and c["description"] == "Primary override debugging skill" for c in cmds))

            expanded = acp_skills.expand_skill_slash_command(
                "/systematic-debugging inspect crash",
                discover_fn=lambda: acp_skills.discover_skill_commands(skill_dirs=skill_dirs),
            )
            self.assertIn("[ACP Skill: /systematic-debugging]", expanded)
            self.assertIn("SKILL.md", expanded)
            self.assertIn("inspect crash", expanded)


if __name__ == "__main__":
    unittest.main(verbosity=2)
