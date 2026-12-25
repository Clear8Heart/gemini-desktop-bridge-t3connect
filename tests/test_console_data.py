"""Isolated temporary-HOME tests for bridge/console_data.py."""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridge"
SCRIPT = BRIDGE_DIR / "console_data.py"


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("GEMINI_BRIDGE_SUPPORT_DIR", None)
    env["GEMINI_API_PORT"] = "1"  # ensure no probe hits any live service
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def _seed_isolated_home(home: Path) -> dict[str, str]:
    sdir = home / "Library" / "Application Support" / "Gemini Desktop Bridge"
    sdir.mkdir(parents=True, exist_ok=True)
    shared_dir = home / "WorkSample"
    shared_dir.mkdir(parents=True, exist_ok=True)
    (sdir / "backups" / "legacy").mkdir(parents=True, exist_ok=True)
    unified = sdir / 'unified-backups' / '20261224-0.2.2'
    unified.mkdir(parents=True)
    (unified / 'plan.json').write_text('{}')

    now = time.time()
    secret_task_key = "gdb_TEST_SECRET_TASK_KEY_DO_NOT_LEAK_987654321"
    secret_chat_key = "gdb_chat_TEST_SECRET_CHAT_KEY_DO_NOT_LEAK_123456"

    (sdir / "api-key.json").write_text(
        json.dumps(
            {
                "api_key": secret_task_key,
                "chat_only_key": secret_chat_key,
                "created_at": int(now - 3600),
            }
        ),
        encoding="utf-8",
    )
    (sdir / "bridge-release.json").write_text(
        json.dumps({"host": "deemac", "version": "0.3.0-dev", "release": "abc123def456"}),
        encoding="utf-8",
    )
    (sdir / "pool.json").write_text(
        json.dumps(
            {
                "self_node": "deemac",
                "default_node": "auto",
                "account": "acct-primary",
                "prefer_local": False,
                "allow_failover": True,
                "sync_on_complete": True,
                "nodes": [
                    {"id": "deemac", "weight": 2, "spillover_only": False, "account": "acct-primary"},
                    {"id": "lamac", "weight": 2, "spillover_only": False, "account": "acct-primary"},
                    {"id": "win-mac", "weight": 1, "spillover_only": True, "account": "acct-backup"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (sdir / "default-shared-folder").write_text(str(shared_dir) + "\n", encoding="utf-8")

    # Seed tasks.sqlite3
    tasks_db = sqlite3.connect(str(sdir / "tasks.sqlite3"))
    tasks_db.executescript(
        """
        CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL);
        CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL);
        CREATE TABLE model_catalog (mode TEXT PRIMARY KEY, item TEXT NOT NULL);
        CREATE TABLE shared_folder (path TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            ts REAL NOT NULL,
            actor TEXT NOT NULL,
            from_status TEXT,
            to_status TEXT NOT NULL,
            phase TEXT,
            code TEXT,
            detail TEXT
        );
        """
    )
    tasks_db.execute(
        "INSERT INTO conversation VALUES (?, ?)",
        ("bind-1", json.dumps({"binding_id": "bind-1", "conversation_id": "c_1", "title": "测试对话 1"})),
    )
    tasks_db.execute(
        "INSERT INTO shared_folder VALUES (?, ?)",
        (str(shared_dir), "WorkSample"),
    )
    tasks_db.execute(
        "INSERT INTO model_catalog VALUES (?, ?)",
        (
            "task",
            json.dumps(
                {
                    "updated_at": int(now - 60),
                    "app_version": "1.2.3",
                    "models": [
                        {"label": "Gemini Neon", "available": True, "selected": True, "efforts": ["auto", "high"]},
                        {"label": "Gemini Carbon", "available": True, "selected": False, "efforts": ["auto", "max"]},
                    ],
                }
            ),
        ),
    )
    tasks_db.execute(
        "INSERT INTO task VALUES (?, ?, ?)",
        (
            "acp-task-1",
            json.dumps(
                {
                    "status": "completed",
                    "phase": "done",
                    "model": "gemini-neon",
                    "node": "deemac",
                    "acp_session": "sess-1",
                    "acp_delivered": 1,
                    "binding_id": "bind-1",
                    "conversation_id": "c_1",
                    "submitted_at": now - 120,
                    "completed_at": now - 90,
                    "prompt": "检查测试状态",
                    "reply_markdown": "所有测试已通过。",
                    "tool_activities": ["read_file tests/test_console_data.py"],
                    "file_changes": ["console/ConsoleView.swift"],
                    "artifacts": ["usage.csv"],
                }
            ),
            0,
        ),
    )
    tasks_db.execute(
        "INSERT INTO task VALUES (?, ?, ?)",
        (
            "api-task-2",
            json.dumps(
                {
                    "status": "running",
                    "phase": "user_input_required",
                    "model": "gemini-carbon",
                    "node": "lamac",
                    "submitted_at": now - 30,
                    "updated_at": now - 10,
                    "prompt": "等待用户回答",
                }
            ),
            1,
        ),
    )
    tasks_db.execute(
        "INSERT INTO task_events (task_id, ts, actor, from_status, to_status, phase, code, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("acp-task-1", now - 120, "bridge", "", "running", "submitting", "", "submitted"),
    )
    tasks_db.execute(
        "INSERT INTO task_events (task_id, ts, actor, from_status, to_status, phase, code, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("acp-task-1", now - 90, "bridge", "running", "completed", "done", "", "finished"),
    )
    tasks_db.commit()
    tasks_db.close()

    # Seed pool-state.sqlite3
    pool_db = sqlite3.connect(str(sdir / "pool-state.sqlite3"))
    pool_db.executescript(
        """
        CREATE TABLE binding_leases (binding_id TEXT PRIMARY KEY, owner_node TEXT, session_key TEXT, updated_at REAL, expires_at REAL);
        CREATE TABLE sticky_routes (key TEXT PRIMARY KEY, node_id TEXT);
        CREATE TABLE pool_settings (key TEXT PRIMARY KEY, value TEXT, updated_at REAL);
        """
    )
    pool_db.execute("INSERT INTO binding_leases VALUES (?, ?, ?, ?, ?)", ("bind-1", "deemac", "sess-1", now, now + 180))
    pool_db.execute("INSERT INTO sticky_routes VALUES (?, ?)", ("sess-1", "deemac"))
    pool_db.execute("INSERT INTO pool_settings VALUES (?, ?, ?)", ("default_node", "deemac", now))
    pool_db.commit()
    pool_db.close()

    # Seed superagent.sqlite3
    sa_db = sqlite3.connect(str(sdir / "superagent.sqlite3"))
    sa_db.executescript(
        """
        CREATE TABLE superagent_runs (
            run_id TEXT PRIMARY KEY,
            caller_thread_id TEXT NOT NULL,
            repo_path TEXT NOT NULL,
            status TEXT NOT NULL,
            waves_executed INTEGER NOT NULL DEFAULT 0,
            final_head TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            finished_at REAL
        );
        CREATE TABLE superagent_tasks (
            run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            mode TEXT NOT NULL,
            duration_sec REAL NOT NULL,
            merged_commit TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            envelope_json TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL,
            PRIMARY KEY (run_id, task_id)
        );
        """
    )
    sa_db.execute(
        "INSERT INTO superagent_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("run-001", "thread-9", "/tmp/demo-repo", "completed", 2, "deadbeef", now - 200, now - 50),
    )
    sa_db.execute(
        "INSERT INTO superagent_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "run-001",
            "t-plan",
            "completed",
            1,
            "deemac",
            "gemini-neon",
            "read_only",
            12.5,
            "",
            "",
            json.dumps({"role": "planner", "depends_on": [], "summary": "计划已生成"}),
            now - 180,
        ),
    )
    sa_db.execute(
        "INSERT INTO superagent_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "run-001",
            "t-code",
            "completed",
            1,
            "lamac",
            "gemini-carbon",
            "write_isolated",
            42.0,
            "abc1234",
            "",
            json.dumps({"role": "coder", "depends_on": ["t-plan"], "files_changed": ["console/main.swift"], "artifacts": ["patch.diff"]}),
            now - 60,
        ),
    )
    sa_db.commit()
    sa_db.close()

    return {"api_key": secret_task_key, "chat_only_key": secret_chat_key}


class ConsoleDataTests(unittest.TestCase):
    def test_empty_isolated_home_returns_honest_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_cli(Path(tmp), "bundle")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["tasks"], [])
            self.assertEqual(data["superagent_runs"], [])
            self.assertFalse(data["api_service"]["management_api_available"])
            self.assertFalse(data["releases"]["upgrade_api_available"])
            # Unknown permissions must be 待验证 and never auto-authorized
            perm_map = {p["id"]: p["status"] for p in data["permissions"]}
            self.assertEqual(perm_map["accessibility"], "待验证")
            self.assertEqual(perm_map["input_monitoring"], "待验证")
            self.assertEqual(perm_map["full_disk_access"], "待验证")
            self.assertEqual(perm_map["automation"], "待验证")
            self.assertEqual(len(data["retention"]), 8)

    def test_populated_bundle_redacts_secrets_and_deduplicates_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets_map = _seed_isolated_home(Path(tmp))
            proc = _run_cli(Path(tmp), "bundle", "--range", "7d")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # Plaintext keys must never appear anywhere in stdout
            self.assertNotIn(secrets_map["api_key"], proc.stdout)
            self.assertNotIn(secrets_map["chat_only_key"], proc.stdout)

            data = json.loads(proc.stdout)
            self.assertEqual(data['releases']['backups'],['20261224-0.2.2'])
            self.assertEqual(next(p['status'] for p in data['permissions'] if p['id']=='folder_access'),'待验证')
            self.assertNotIn('exists', data['files']['shared_folders'][0])
            self.assertEqual(len(data["tasks"]), 2)
            self.assertEqual(data["usage"]["totals"]["requests"], 2)
            self.assertTrue(data["usage"]["totals"]["tokens_estimated"])
            self.assertEqual(data["usage"]["superagent_summary"]["subtasks"], 2)
            self.assertEqual(data["usage"]["superagent_summary"]["success_rate"], 100.0)

            # Deduplicated account groups: acct-primary has deemac + lamac, acct-backup has win-mac
            groups = {g["group_id"]: g for g in data["accounts"]["groups"]}
            self.assertEqual(set(groups.keys()), {"acct-primary", "acct-backup"})
            self.assertEqual(groups["acct-primary"]["nodes"], ["deemac", "lamac"])
            self.assertFalse(groups["acct-primary"]["has_official_data"])

            # Masked keys present
            self.assertEqual(len(data["api_service"]["keys"]), 2)
            for k in data["api_service"]["keys"]:
                self.assertIn("••••", k["masked"])

            # Scheduling & pool-state read-only counts
            self.assertEqual(data["scheduling"]["active_leases_count"], 1)
            self.assertEqual(data["scheduling"]["sticky_routes_count"], 1)
            self.assertEqual(data["scheduling"]["default_node"], "deemac")
            self.assertFalse(data["scheduling"]["intake_control_available"])

            # SuperAgent tree
            self.assertEqual(len(data["superagent_runs"]), 1)
            sa_tasks = {t["task_id"]: t for t in data["superagent_runs"][0]["tasks"]}
            self.assertEqual(sa_tasks["t-code"]["depends_on"], ["t-plan"])
            self.assertEqual(sa_tasks["t-code"]["files_changed"], ["console/main.swift"])

    def test_task_detail_on_demand_and_honest_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _seed_isolated_home(Path(tmp))
            proc = _run_cli(Path(tmp), "task-detail", "--task-id", "acp-task-1")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            detail = json.loads(proc.stdout)
            self.assertTrue(detail["found"])
            self.assertEqual(detail["title"], "测试对话 1")
            self.assertEqual(len(detail["events"]), 2)
            self.assertEqual(detail["file_changes"], ["console/ConsoleView.swift"])
            self.assertEqual(detail["artifacts"], ["usage.csv"])
            self.assertTrue(detail["actions_available"]["can_copy_sync"])
            self.assertFalse(detail["actions_available"]["can_stop"])

    def test_usage_csv_export_excludes_secrets_and_marks_estimated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secrets_map = _seed_isolated_home(Path(tmp))
            proc = _run_cli(Path(tmp), "usage-csv", "--range", "30d")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(secrets_map["api_key"], proc.stdout)
            self.assertNotIn(secrets_map["chat_only_key"], proc.stdout)
            rows = list(csv.DictReader(io.StringIO(proc.stdout)))
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["task_id"] for r in rows}, {"acp-task-1", "api-task-2"})
            self.assertTrue(all(r["tokens_estimated"] == "estimated" for r in rows))


if __name__ == "__main__":
    unittest.main()
