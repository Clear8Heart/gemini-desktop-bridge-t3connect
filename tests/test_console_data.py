"""Isolated temporary-HOME tests for bridge/console_data.py."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
import csv
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridge"
SCRIPT = BRIDGE_DIR / "console_data.py"
sys.path.insert(0, str(BRIDGE_DIR))
import console_data
from api_clients import ClientRegistry


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("GEMINI_BRIDGE_SUPPORT_DIR", None)
    env["GEMINI_API_PORT"] = "0"  # rejected before opening a TCP socket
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

    # The production ledger is superagent.db. The collector still accepts the
    # older names for installed consoles created before this path was standard.
    sa_db = sqlite3.connect(str(sdir / "superagent.db"))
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

    def test_legacy_superagent_sqlite_name_remains_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sdir = home / "Library" / "Application Support" / "Gemini Desktop Bridge"
            sdir.mkdir(parents=True)
            db = sqlite3.connect(str(sdir / "superagent.sqlite3"))
            db.executescript("""
                CREATE TABLE superagent_runs (run_id TEXT, caller_thread_id TEXT, repo_path TEXT,
                    status TEXT, waves_executed INTEGER, final_head TEXT, started_at REAL, finished_at REAL);
                CREATE TABLE superagent_tasks (run_id TEXT, task_id TEXT, status TEXT, attempts INTEGER,
                    provider TEXT, model TEXT, mode TEXT, duration_sec REAL, merged_commit TEXT,
                    error TEXT, envelope_json TEXT, updated_at REAL);
            """)
            db.execute("INSERT INTO superagent_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("legacy-run", "thread", "/tmp/repo", "completed", 1, "head", time.time(), time.time()))
            db.commit()
            db.close()
            self.assertEqual(console_data.collect_superagent_runs(sdir)[0]["run_id"], "legacy-run")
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


class ManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")  # short enough for macOS sockaddr_un
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.sdir = self.home / "support"
        self.directory = self.sdir / "api-v3"
        self.directory.mkdir(parents=True)
        self.db = self.directory / "clients.sqlite3"
        env = patch.dict(os.environ, HOME=str(self.home), GEMINI_BRIDGE_SUPPORT_DIR=str(self.sdir),
                         GEMINI_API_HOST="127.0.0.1", GEMINI_API_PORT="8787")
        env.start()
        self.addCleanup(env.stop)
        http = patch.object(console_data.http.client, "HTTPConnection")
        self.connection = http.start()
        self.addCleanup(http.stop)
        self.response = self.connection.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"status":"ok","service":"gemini-bridge","version":"0.3.0"}'
        self.status = {"draining": False, "turns": []}

    def command(self, **request):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(console_data.main(["manage"]), 0)
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_rejects_legacy_unknown_redirect_and_nonlocal_without_opening_control(self):
        legacy = self.sdir / "api-key.json"
        legacy.write_text('{"api_key":"example_legacy_secret"}')
        before = legacy.read_bytes()
        with patch.object(console_data, "_control") as control:
            for body in (b'{"status":"ok","service":"gemini-desktop-api"}', b'{"status":"ok"}',
                         b'{"status":"ok","service":"gemini-bridge","version":"0.2.2"}', b'not-json'):
                self.response.read.return_value = body
                api = self.command(action="status")["api"]
                self.assertFalse(api["listening"] or api["management_api_available"])
                if b"gemini-desktop-api" in body:
                    self.assertIn("M6", api["note"])
                self.assertFalse(self.command(action="create", name="Pi")["ok"])
                self.assertFalse(self.command(action="drain", enabled=True)["ok"])
            self.response.status = 302
            self.assertEqual(console_data._probe_local_api("localhost", 8787), "unknown")
            self.connection.reset_mock()
            self.assertEqual(console_data._probe_local_api("example.invalid", 8787), "offline")
            self.connection.assert_not_called()
            control.assert_not_called()
        self.assertFalse(self.db.exists())
        self.assertEqual(before, legacy.read_bytes())

    def test_health_alone_never_enables_writes_or_stale_actions(self):
        self.assertFalse(self.command(action="create", name="Pi")["ok"])
        self.connection.return_value.request.assert_called_once_with("GET", "/health")
        self.assertFalse(self.db.exists())
        with patch.object(console_data, "_control", return_value=self.status) as control:
            api = self.command(action="status")["api"]
            self.assertTrue(api["management_api_available"])
            self.assertFalse(self.db.exists())
            self.connection.side_effect = ConnectionRefusedError()
            for action in ("create", "rotate", "revoke", "cancel", "input", "steer", "drain"):
                self.assertFalse(self.command(action=action, name="Pi", enabled=True)["ok"])
            control.assert_called_once_with(self.sdir, {"action": "status"})
        self.assertFalse(self.db.exists())

    def test_invalid_control_status_and_failed_response_never_enable_writes(self):
        turn = dict(turn_id="t1", client="c1", status="running")
        for invalid in (None, {}, {"draining": 1, "turns": []},
                        {"draining": False, "turns": [turn, turn]},
                        {"draining": False, "turns": [dict(turn, question={})]}):
            with patch.object(console_data, "_control", return_value=invalid) as control:
                self.assertFalse(self.command(action="create", name="Pi")["ok"])
                control.assert_called_once_with(self.sdir, {"action": "status"})
        self.assertFalse(self.db.exists())
        with patch.object(console_data, "_control", side_effect=[self.status, TimeoutError("private-text")]) as control:
            result = self.command(action="drain", enabled=True)
            self.assertEqual(control.call_count, 2)
            self.assertFalse(result["ok"])
            self.assertNotIn("private-text", json.dumps(result))

    def test_cluster_projects_capacity_without_turns_and_accepts_legacy_peers(self):
        rows = {
            'old': dict(node='old', weight=1, capacity=2, draining=False, quota=None),
            'p-4': dict(node='p-4', weight=4, capacity=5, max_capacity=9, draining=True,
                        quota={'observed_at': 123}, turns=[{'text': 'private-turn'}]),
            'bad': dict(node='not-bad'),
        }
        with patch.object(console_data, '_control', side_effect=[self.status, rows]):
            result = self.command(action='cluster')
        self.assertTrue(result['ok'])
        self.assertEqual([p['node'] for p in result['peers']], ['old', 'p-4'])
        self.assertEqual(result['peers'][0], rows['old'])
        self.assertEqual(result['peers'][1]['max_capacity'], 9)
        self.assertNotIn('private-turn', json.dumps(result))
        with patch.object(console_data, '_control', side_effect=[self.status, {}, rows]) as control:
            request = dict(action='intake', node='p-4', settings={'capacity': 8})
            self.assertTrue(self.command(**request)['ok'])
            self.assertEqual(control.call_args_list[1].args, (self.sdir, request))
        for node in ('auto', '-x', 'name..name'):
            with patch.object(console_data, '_control', return_value=self.status) as control:
                self.assertFalse(self.command(action='quota', node=node)['ok'])
                control.assert_called_once_with(self.sdir, {'action': 'status'})

    def test_cli_receives_commands_on_stdin_and_stays_offline(self):
        proc = subprocess.run([sys.executable, "-E", "-s", "-B", str(SCRIPT), "manage"],
                              input=b'{"action":"create","name":"private-name"}', capture_output=True,
                              env=dict(os.environ, GEMINI_API_PORT="0"), check=True, timeout=10)
        self.assertFalse(json.loads(proc.stdout)["ok"])
        self.assertNotIn(b"private-name", proc.stdout)
        self.assertEqual(proc.stderr, b"")
        self.assertFalse(self.db.exists())

    def test_one_time_keys_and_masked_read_only_snapshots(self):
        with patch.object(console_data, "_control", return_value=self.status):
            for invalid in ("", "  ", "A" * 81, "bad\nname"):
                self.assertFalse(self.command(action="create", name=invalid)["ok"])
            self.assertFalse(self.db.exists())
            first = self.command(action="create", name="本机 Pi")["token"]
            registry = ClientRegistry(self.db)
            client = registry.authenticate(first)
            keys = self.command(action="status")["api"]["keys"]
            self.assertEqual(keys[0]["id"], client)
            self.assertEqual(keys[0]["masked"], "••••" + first[-4:])
            self.assertEqual(keys[0]["label"], "本机 Pi")
            self.assertFalse(keys[0]["revoked"])
            second = self.command(action="rotate", client=client)["token"]
            self.assertIsNone(registry.authenticate(first))
            self.assertEqual(registry.authenticate(second), client)
            self.assertEqual(self.command(action="revoke", client=client), {"ok": True})
            self.assertIsNone(registry.authenticate(second))
            self.assertFalse(self.command(action="rotate", client=client)["ok"])
            snapshot = console_data.collect_bundle()
            self.assertTrue(snapshot["api_service"]["keys"][0]["revoked"])
            for token in (first, second):
                self.assertNotIn(token, json.dumps(snapshot))
                self.assertNotIn(token, json.dumps(self.command(action="status")))
                self.assertNotIn(token.encode(), self.db.read_bytes())

    def test_unix_control_wire_and_stale_question(self):
        question = dict(id="q1", text="选择？", options=["甲", "乙"], multiple=True, custom=True, skip=True)
        target = dict(turn_id="turn_1", client="client_1")
        turn = dict(**target, session_id=None, model="m", node="test", status="needs_input",
                    question=question, text="private-reply", code=None, internal="private-internal")
        self.status.update(draining=True, turns=[turn])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, ThreadPoolExecutor(1) as pool:
            server.bind(str(self.directory / "control.sock"))
            server.listen()
            server.settimeout(3)

            def serve(expected, result):
                with server.accept()[0] as conn:
                    conn.settimeout(3)
                    with conn.makefile("rb") as stream:
                        request = stream.readline()
                    self.assertTrue(request.endswith(b"\n"))
                    self.assertEqual(json.loads(request.decode("utf-8")), expected)
                    conn.sendall(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")

            def run(request, *, write=False, error=None):
                status = pool.submit(serve, {"action": "status"}, {"ok": True, "result": self.status})
                if write:
                    response = {"ok": False, "error": error} if error else {"ok": True, "result": {}}
                    mutation = pool.submit(serve, request, response)
                reply = self.command(**request)
                status.result()
                if write:
                    mutation.result()
                return reply

            api = run(dict(action="status"))["api"]
            self.assertTrue(api["draining"])
            self.assertEqual(api["turns"][0]["question"], question)
            self.assertNotIn("internal", api["turns"][0])
            status = pool.submit(serve, {"action": "status"}, {"ok": True, "result": self.status})
            bundle = console_data.collect_bundle()
            status.result()
            self.assertNotIn("private-reply", json.dumps(bundle))
            self.assertTrue(bundle["scheduling"]["intake_paused"])
            self.assertTrue(run(dict(action="drain", enabled=False), write=True)["ok"])
            self.assertFalse(run(dict(action="cancel", client="wrong", turn_id="turn_1", body={}))["ok"])
            answer = dict(action="input", **target, body=dict(question_id="q1", answers=["甲", "乙"]))
            for values in (["甲", "乙"], ["自定义"], ["__skip__"]):
                answer["body"]["answers"] = values
                self.assertTrue(run(answer, write=True)["ok"])
            question.update(multiple=False, custom=False, skip=False)
            for invalid in ([], ["甲", "乙"], ["__skip__"], ["任意"], [None]):
                answer["body"]["answers"] = invalid
                self.assertFalse(run(answer)["ok"])
            answer["body"]["answers"] = ["甲"]
            question["id"] = "q2"
            self.assertFalse(run(answer)["ok"])
            turn.update(status="running", question=None)
            instruction = dict(action="steer", **target, body=dict(text="继续\n检查"))
            self.assertTrue(run(instruction, write=True)["ok"])
            failure = run(instruction, write=True, error="private-error")
            self.assertFalse(failure["ok"])
            self.assertNotIn("private-error", json.dumps(failure))
            self.assertTrue(run(dict(action="cancel", **target, body={}), write=True)["ok"])
            turn["status"] = "completed"
            self.assertFalse(run(dict(action="cancel", **target, body={}))["ok"])


if __name__ == "__main__":
    unittest.main()
