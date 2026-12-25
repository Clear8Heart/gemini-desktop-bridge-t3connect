import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import acp
import remote_acp


class RemoteACPTest(unittest.TestCase):
    def test_reply_with_media_appends_t3_previewable_file_links(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            report = root / "ui-polish-9-standards-showcase.html"
            report.write_text("<!doctype html><html><body>preview</body></html>", encoding="utf-8")
            image = root / "screen.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            result = {
                "reply": "已生成文件。",
                "media": [
                    {"path": str(image), "name": image.name, "mime_type": "image/png"},
                    {"path": str(report), "name": report.name, "mime_type": "text/html"},
                ],
            }
            text = acp.reply_with_media(result)

        self.assertIn("已生成文件。", text)
        self.assertIn(f"![Gemini 生成的图片 1](<{image}>)", text)
        self.assertIn(f"[{report.name}](<{report}>)", text)

    def test_rewrites_local_links_and_t3_attachment_markers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            attachments = root / "userdata" / "attachments"
            attachments.mkdir(parents=True)
            text_file = attachments / "notes.md"
            text_file.write_text("hello from lamac", encoding="utf-8")
            binary_file = attachments / "archive.zip"
            binary_file.write_bytes(b"PK\x03\x04\x00\xff")
            parts = [
                {"type": "resource_link", "uri": text_file.as_uri(), "name": "notes.md"},
                {"type": "resource_link", "uri": binary_file.as_uri(), "name": "archive.zip"},
                {
                    "type": "text",
                    "text": (
                        f'Read the files.\n\n[Attached file "notes.md" is saved at: {text_file}]\n'
                        f'[Attached file "archive.zip" is saved at: {binary_file}]'
                    ),
                },
                {"type": "resource_link", "uri": "https://example.test/reference"},
            ]
            with mock.patch.dict(os.environ, {"T3CODE_HOME": folder}, clear=False):
                rewritten = remote_acp.rewrite_prompt_parts(parts, "gemini-acp-session-test")

        self.assertTrue(any(part.get("type") == "resource_link" for part in rewritten))
        self.assertEqual(rewritten[2]["text"], 'Read the files.\n\n\nZIP attachment "archive.zip" is attached.')
        resources = [part["resource"] for part in rewritten if part.get("type") == "resource"]
        self.assertEqual([resource["name"] for resource in resources], ["notes.md", "archive.zip"])
        self.assertEqual(resources[0]["text"], "hello from lamac")
        self.assertEqual(resources[1]["blob"], "UEsDBAD/")

    def test_rewrites_t3_attachment_marker_outside_default_userdata(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shared = root / "shared.zip"
            shared.write_bytes(b"PK\x03\x04\x00\xff")
            parts = [{
                "type": "text",
                "text": f'[Attached file "shared.zip" is saved at: {shared}]',
            }]
            with mock.patch.dict(os.environ, {"T3CODE_HOME": str(root)}, clear=False):
                rewritten = remote_acp.rewrite_prompt_parts(parts, "gemini-acp-session-test")

        self.assertEqual(
            rewritten[0]["text"],
            'ZIP attachment "shared.zip" is attached.',
        )
        resources = [part["resource"] for part in rewritten if part.get("type") == "resource"]
        self.assertEqual(resources[0]["name"], "shared.zip")

    def test_enriches_handoff_with_lamac_file_diff(self):
        thread = acp.THREAD_PREFIX + "gemini-" + "1" * 24
        handoff = (
            "Context handoff (delta_since_target_last_seen):\n"
            f"Provider context handoff. Thread: {thread}. Covered app runs: 1-2.\n\n"
            f"[Historical assistant; file_change; thread={thread}; run=run-1; item=change-1; "
            "provider-thread=provider-source; status=completed]\n"
            "Updated notes.md\n\n"
            "User message:\nContinue the review."
        )
        diff = "diff --git a/notes.md b/notes.md\n@@ -1 +1 @@\n-old\n+new"
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(
            os.environ,
            {
                "T3CODE_HOME": folder,
                "T3CODE_THREAD_ID": thread,
            },
            clear=False,
        ):
            database = Path(folder) / "userdata" / "statev2.sqlite"
            database.parent.mkdir()
            import sqlite3

            with sqlite3.connect(database) as db:
                db.execute(
                    "CREATE TABLE orchestration_v2_projection_turn_items "
                    "(turn_item_id TEXT, thread_id TEXT, type TEXT, payload_json TEXT)"
                )
                db.execute(
                    "INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)",
                    ("change-1", thread, "file_change", json.dumps({"diffStr": diff})),
                )
            enriched = remote_acp.enrich_handoff_text(handoff, "gemini-acp-session-test")

        self.assertIn(diff, enriched)
        self.assertEqual(enriched.count(diff), 1)
        self.assertTrue(enriched.endswith("User message:\nContinue the review."))

    def test_model_switch_handoff_survives_remote_rewrite(self):
        thread = acp.THREAD_PREFIX + "gemini-" + "4" * 24
        handoff = (
            "Context handoff (delta_since_target_last_seen):\n"
            f"Provider context handoff. Thread: {thread}. Covered app runs: 4-5.\n\n"
            "[Historical user; user_message; thread=source; run=run-1; item=user-1; "
            "provider-thread=provider-other; status=completed]\n"
            "The previous provider chose the safer parser.\n\n"
            "User message:\nUse Gemini Bridge to continue."
        )
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}, clear=False):
            rewritten = remote_acp.rewrite_prompt_parts(
                [{"type": "text", "text": handoff}],
                "gemini-t3-target",
            )

        self.assertEqual(rewritten[0]["text"], handoff)

    def test_remote_thread_reference_is_resolved_inside_the_current_prompt(self):
        thread = "t3-current"
        handoff = (
            f"Context handoff (delta_since_target_last_seen):\nProvider context handoff. Thread: {thread}.\n\n"
            "[Historical user; reference]\nPrevious content.\n\nUser message:\n"
        )
        text = (
            "<t3_code_instructions>\nClient instructions\n</t3_code_instructions>\n\n"
            f"<user_request>\n{handoff}Use the referenced thread.\n</user_request>"
        )
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}), \
             mock.patch.object(acp, "expand_t3_thread_references",
                               return_value="Use the referenced thread.\n\n> Recent user message") as expand:
            rewritten = remote_acp.rewrite_prompt_parts([{"type": "text", "text": text}], "session")

        expand.assert_called_once_with("Use the referenced thread.", local_terminal=False)
        self.assertEqual(rewritten[0]["text"], text.replace("\n</user_request>", "\n\n> Recent user message\n</user_request>"))

    def test_pool_launches_never_write_bytecode_into_signed_runtime(self):
        import pool_state
        import pool_transport
        local = pool_state.NodeConfig(id='local', hosts=['local'], is_local=True)
        peer = pool_state.NodeConfig(id='peer', hosts=['peer'], is_local=False)
        for node in (local, peer):
            for command in (pool_transport._acp_worker_command(node),
                            pool_transport._acp_cli_command(node, ['--node-status'])):
                if node.is_local:
                    self.assertEqual(command[1:3], ['-B', node.local_acp_path()])
                else:
                    self.assertIn(' -B ' + remote_acp.shell_path(node.remote_acp), command[-1])

    def test_remote_command_carries_thread_and_clears_local_t3_home(self):
        thread = acp.THREAD_PREFIX + "gemini-" + "2" * 24
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}, clear=False):
            options = remote_acp.parser().parse_args(["--host", "deemac"])
            command = remote_acp.remote_command(options)

        self.assertIn("-u T3CODE_HOME", command)
        self.assertIn("-u T3CODE_THREAD_ID", command)
        self.assertIn("GEMINI_BRIDGE_REMOTE=1", command)
        self.assertIn("T3CODE_THREAD_ID=" + thread, command)
        self.assertIn('"$HOME/Library/Application Support/Gemini Desktop Bridge/acp.py"', command)

    def test_remote_command_escapes_shell_metacharacters_in_home_paths(self):
        options = remote_acp.parser().parse_args([
            "--remote-acp", r'~/bridge/$(touch /tmp/pwn)`echo`"q\path.py',
        ])
        command = remote_acp.remote_command(options)

        self.assertIn(r"\$(touch /tmp/pwn)", command)
        self.assertIn(r"\`echo\`", command)
        self.assertIn(r"\"q\\path.py", command)

    def test_tailscale_host_uses_the_open_ssh_transport(self):
        options = remote_acp.parser().parse_args([
            "--host", "dee@deemac.example.ts.net",
            "--port", "22",
        ])
        arguments = remote_acp.ssh_arguments(options)

        self.assertEqual(arguments[0], remote_acp.DEFAULT_SSH)
        self.assertIn("dee@deemac.example.ts.net", arguments)
        self.assertEqual(arguments[arguments.index("-p") + 1], "22")
        self.assertIn("ControlMaster=no", arguments)
        self.assertIn("ControlPath=none", arguments)
        self.assertIn("ServerAliveInterval=15", arguments)
        self.assertIn("ServerAliveCountMax=3", arguments)

    def test_remote_mode_does_not_query_t3_cli(self):
        binding = "gemini-" + "3" * 24
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_REMOTE": "1"}, clear=False), \
             mock.patch.object(acp.subprocess, "run") as run:
            self.assertEqual(
                acp.t3_status(binding),
                {"binding_id": binding, "t3_status": "remote", "running": False, "auto_sync": False},
            )
            with self.assertRaisesRegex(ValueError, "remote mode requires GEMINI_BRIDGE_REMOTE_URL"):
                acp.watch("--watch", binding)
            run.assert_not_called()

    def test_stdio_relay_keeps_ssh_stderr_out_of_acp_stdout(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fake_ssh = root / "fake-ssh.py"
            fake_ssh.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "print('ssh-stderr-marker ' + sys.argv[-1], file=sys.stderr, flush=True)\n"
                "for line in sys.stdin:\n"
                "    sys.stdout.write(line)\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
            attachment = root / "prompt.txt"
            attachment.write_text("remote attachment", encoding="utf-8")
            prompt = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": "gemini-acp-session-test",
                    "prompt": [{"type": "resource_link", "uri": attachment.as_uri()}],
                },
            }
            env = {**os.environ, "T3CODE_THREAD_ID": "remote-thread"}
            process = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "bridge" / "remote_acp.py"),
                    "--ssh",
                    str(fake_ssh),
                    "--host",
                    "deemac",
                ],
                input=json.dumps(prompt) + "\n",
                text=True,
                capture_output=True,
                env=env,
                timeout=10,
            )

        self.assertEqual(process.returncode, 0, process.stderr)
        stdout = json.loads(process.stdout)
        self.assertEqual(stdout["params"]["prompt"][0]["resource"]["text"], "remote attachment")
        self.assertIn("ssh-stderr-marker", process.stderr)
        self.assertNotIn("ssh-stderr-marker", process.stdout)
        self.assertIn("T3CODE_THREAD_ID=remote-thread", process.stderr)
        self.assertIn("GEMINI_BRIDGE_REMOTE=1", process.stderr)

    def test_invalid_prompt_session_id_returns_json_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fake_ssh = root / "fake-ssh.py"
            fake_ssh.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "for line in sys.stdin:\n"
                "    sys.stdout.write(line)\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
            prompt = {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/prompt",
                "params": {
                    "sessionId": 7,
                    "prompt": [{"type": "text", "text": "Continue"}],
                },
            }
            process = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "bridge" / "remote_acp.py"),
                    "--ssh",
                    str(fake_ssh),
                    "--host",
                    "deemac",
                ],
                input=json.dumps(prompt) + "\n",
                text=True,
                capture_output=True,
                timeout=10,
            )

        self.assertEqual(process.returncode, 0, process.stderr)
        error = json.loads(process.stdout)
        self.assertEqual(error["id"], 7)
        self.assertEqual(error["error"]["code"], -32000)
        self.assertIn("sessionId", error["error"]["message"])

    def _startup_exchange(self, outcomes, *, eof=False, extra=(), sequential=False):
        # Keep client stdin open like T3. The fake SSH process records only synthetic frames.
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / 'frames'
            launched = []
            def spawn(*args, **kwargs):
                outcome = outcomes[len(launched)]
                launched.append(outcome)
                return subprocess.Popen([sys.executable, '-B', '-u', '-c', '''
import json, sys
path, attempt, outcome = sys.argv[1:]
for line in sys.stdin:
    request = json.loads(line)
    with open(path, 'a') as f:
        print(json.dumps([attempt, request]), file=f)
    method = request['method']
    if outcome == 'drop-' + method:
        sys.exit(255)
    if outcome == 'clean-' + method:
        sys.exit(0)
    if outcome == 'bad-command':
        sys.exit(2)
    reply = {'jsonrpc': '2.0', 'id': request['id']}
    if outcome == 'reject-' + method:
        reply['error'] = {'code': -32602, 'message': 'rejected'}
    elif method == 'initialize':
        reply['result'] = {'protocolVersion': 1}
    else:
        reply['result'] = {'sessionId': 'gemini-' + 'a'*24}
    print(json.dumps(reply))
    if outcome == 'after-initialize':
        sys.exit(255)
''', str(log), str(len(launched)), outcome], **kwargs)

            initialized = threading.Event()
            done = threading.Event()
            class Output(io.BytesIO):
                def write(self, data):
                    size = super().write(data)
                    response_id = json.loads(data).get('id')
                    if response_id == 0:
                        initialized.set()
                    if response_id == 'new':
                        done.set()
                    return size

            def client():
                yield b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1}}\n'
                if sequential:
                    initialized.wait(3)
                for request in extra:
                    yield (json.dumps(request) + '\n').encode()
                yield b'{"jsonrpc":"2.0","id":"new","method":"session/new","params":{"cwd":"/tmp","mcpServers":[]}}\n'
                if not eof:
                    done.wait(4)

            output = Output()
            tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]), popen=spawn)
            with mock.patch.object(sys, 'stdin', client()), mock.patch.object(sys, 'stdout', output), \
                 mock.patch.object(remote_acp, 'expose_t3_mcp', side_effect=lambda req: req), \
                 mock.patch.object(remote_acp, 'RECONNECT_BACKOFF_SECONDS', (0.01, 0.02, 0.04)):
                tunnel.run()
            frames = [json.loads(line) for line in log.read_text().splitlines()]
            replies = [json.loads(line) for line in output.getvalue().splitlines()]
            return launched, frames, replies

    def test_startup_retries_unacknowledged_handshake_then_new(self):
        outcomes = ['drop-initialize', 'drop-session/new', 'clean-session/new', 'ok']
        launched, frames, replies = self._startup_exchange(outcomes)
        self.assertEqual(launched, outcomes)
        self.assertEqual([r['id'] for r in replies], [0, 'new'])
        self.assertEqual(replies[0]['result']['protocolVersion'], 1)
        self.assertTrue(replies[1]['result']['sessionId'])
        self.assertEqual([r['method'] for _, r in frames], ['initialize'] + ['initialize', 'session/new'] * 3)
        for _, req in frames:
            if req['method'] == 'session/new':
                self.assertEqual(req, {'jsonrpc':'2.0', 'id':'new', 'method':'session/new',
                                       'params':{'cwd':'/tmp', 'mcpServers':[]}})

    def test_startup_reconnect_with_sequential_client(self):
        outcomes = ['drop-initialize', 'after-initialize', 'ok']
        launched, frames, replies = self._startup_exchange(outcomes, sequential=True)
        self.assertEqual(launched, outcomes)
        self.assertEqual([r['id'] for r in replies], [0, 'new'])
        self.assertIn('sessionId', replies[-1]['result'])
        self.assertEqual([r['method'] for n, r in frames if n == '3'], ['initialize', 'session/new'])

    def test_startup_bad_remote_command_is_not_retried(self):
        launched, _, replies = self._startup_exchange(['bad-command'])
        self.assertEqual(len(launched), 1)
        self.assertCountEqual([r['id'] for r in replies], [0, 'new'])
        self.assertTrue(all('error' in r for r in replies))

    def test_backoff_is_exponential_with_bounded_jitter(self):
        with mock.patch.object(remote_acp.random, 'uniform', side_effect=[0.8, 1.0, 1.2]) as jitter:
            self.assertEqual([remote_acp._backoff(i) for i in range(3)], [0.8, 2.0, 4.8])
            self.assertEqual(jitter.call_args_list, [mock.call(0.8, 1.2)] * 3)

    def test_startup_retry_budget_survives_repeated_init_success(self):
        launched, _, replies = self._startup_exchange(['drop-session/new'] * 4)
        self.assertEqual(len(launched), 4)
        self.assertEqual([r['id'] for r in replies], [0, 'new'])
        self.assertEqual(replies[1]['error']['code'], -32000)

    def test_startup_rejection_and_client_eof_do_not_retry(self):
        launched, _, replies = self._startup_exchange(['reject-session/new'])
        self.assertEqual(len(launched), 1)
        self.assertEqual(replies[-1]['error']['code'], -32602)
        launched, _, _ = self._startup_exchange(['drop-session/new'], eof=True)
        self.assertEqual(len(launched), 1)

    def test_startup_replay_init_rejection_fails_new_once(self):
        launched, frames, replies = self._startup_exchange(['drop-session/new', 'reject-initialize'])
        self.assertEqual(len(launched), 2)
        self.assertEqual([r['id'] for r in replies], [0, 'new'])
        self.assertIn('error', replies[1])
        self.assertEqual([r['method'] for _, r in frames], ['initialize', 'session/new', 'initialize'])

    def test_startup_does_not_replay_other_pending_requests(self):
        other = {'id': 4, 'method': 'session/list', 'params': {}}
        launched, frames, replies = self._startup_exchange(['drop-session/list', 'ok'], extra=[other])
        self.assertEqual(len(launched), 2)
        self.assertEqual([r['method'] for n, r in frames if n == '2'], ['initialize', 'session/new'])
        self.assertEqual([r['id'] for r in replies], [0, 4, 'new'])
        self.assertIn('error', replies[1])
        self.assertIn('sessionId', replies[2]['result'])

    def test_remote_tunnel_reconnects_and_reattaches_inflight_prompt_via_sync(self):
        import time

        class FakeProc:
            def __init__(self, responses, exit_code):
                self.written = []
                self.stdin = self
                self._responses = list(responses)
                self._exit_code = exit_code
                self.returncode = None
                self._done = False
                self.stdout = self._iter_stdout()
                self.stderr = io.BytesIO(b"")

            def write(self, data):
                self.written.append(data.decode("utf-8") if isinstance(data, bytes) else data)

            def flush(self):
                pass

            def close(self):
                self.returncode = self._exit_code
                self._done = True

            def _iter_stdout(self):
                if self._exit_code == 0:
                    for index in range(2):
                        internal = json.loads(self.written[index])
                        yield (json.dumps({"id": internal["id"], "result": {}}) + "\n").encode()
                for item in self._responses:
                    yield (json.dumps(item) + "\n").encode("utf-8")
                self.returncode = self._exit_code
                self._done = True

            def poll(self):
                return self.returncode if self._done else None

            def wait(self, timeout=None):
                while not self._done:
                    time.sleep(0.01)
                return self.returncode

            def terminate(self):
                self.returncode = self._exit_code
                self._done = True

        session_id = "gemini-" + "a" * 24
        # Child 1 receives initialize, session/load, session/prompt(id=3), then drops with exit code 255
        child1 = FakeProc([
            {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": session_id}},
            {"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": session_id, "update": {"sessionUpdate": "tool_call", "toolCallId": "acp-current"},
            }},
        ], exit_code=255)
        # Child 2 receives replayed initialize, session/load, and /sync reattach with original id=3
        child2 = FakeProc([
            {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}},
        ], exit_code=0)
        children = iter([child1, child2])

        class ControlledStdin:
            def __init__(self, lines):
                self._lines = lines

            def __iter__(self):
                for line in self._lines:
                    yield line
                # Keep stdin open until child2 finishes so tunnel does not see EOF before reconnect
                while not child2._done:
                    time.sleep(0.02)

        in_lines = [
            (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n").encode("utf-8"),
            (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": session_id}}) + "\n").encode("utf-8"),
            (json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Run long task"}]},
            }) + "\n").encode("utf-8"),
        ]
        out_buf = io.BytesIO()
        opts = remote_acp.parser().parse_args(["--host", "win-mac"])
        tunnel = remote_acp.RemoteTunnel(opts, popen=lambda *a, **k: next(children))
        with mock.patch.object(sys, "stdin", ControlledStdin(in_lines)), \
             mock.patch.object(sys, "stdout", out_buf), \
             mock.patch.object(remote_acp, "RECONNECT_BACKOFF_SECONDS", (0.01,)):
            rc = tunnel.run()

        self.assertEqual(rc, 0)
        replayed = [json.loads(line) for line in child2.written]
        methods = [m["method"] for m in replayed]
        self.assertEqual(methods, ["initialize", "session/load", "session/prompt"])
        self.assertEqual(replayed[2]["id"], 3)
        self.assertEqual(replayed[2]["params"]["prompt"], [{"type": "text", "text": "/sync acp-current"}])
        delivered = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(delivered[-1], {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}})

    def test_reconnect_without_task_id_cannot_pick_up_old_history(self):
        tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]))
        session = "gemini-" + "a" * 24
        child = mock.Mock(stdin=io.BytesIO())
        tunnel._prepare_request({"id": 4, "method": "session/prompt", "params": {
            "sessionId": session, "prompt": [{"type": "text", "text": "New question"}]}})
        with mock.patch.object(sys, "stdout", io.BytesIO()) as output:
            tunnel._reattach(child)
            self.assertIn("unknown", json.loads(output.getvalue())["error"]["message"])
        self.assertEqual(child.stdin.getvalue(), b"")
        tunnel._prepare_request({"id": 5, "method": "session/prompt", "params": {
            "sessionId": session, "prompt": [{"type": "text", "text": "/sync acp-specific"}]}})
        tunnel._reattach(child)
        self.assertEqual(json.loads(child.stdin.getvalue())["params"]["prompt"][0]["text"], "/sync acp-specific")

    def test_reconnect_scopes_load_and_sync_to_the_actual_inflight_turn(self):
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "new-thread"}):
            for session in (acp.acp_session_prefix() + "f" * 32, acp.t3_session_id(), "gemini-" + "c" * 24):
                with self.subTest(session=session):
                    tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]))
                    tunnel._prepare_request({"method": "initialize", "id": 1})
                    tunnel._track_response(json.dumps({"id": 1, "result": {}}))
                    tunnel._prepare_request({"method": "session/load", "id": 2,
                                             "params": {"sessionId": "gemini-" + "b" * 24, "cwd": "/other"}})
                    tunnel._track_response(json.dumps({"id": 2, "result": {}}))
                    tunnel._prepare_request({"method": "session/prompt", "id": 3,
                                             "params": {"sessionId": session, "prompt": [{"type": "text", "text": "Original"}]}})
                    tunnel._track_response(json.dumps({"method": "session/update", "params": {
                        "sessionId": session, "update": {"sessionUpdate": "tool_call", "toolCallId": "acp-observed"},
                    }}))
                    child = mock.Mock(stdin=io.BytesIO())
                    tunnel._replay_after_reconnect(child)
                    def requests():
                        return [json.loads(line) for line in child.stdin.getvalue().splitlines()]
                    self.assertEqual([request["method"] for request in requests()], ["initialize"])
                    self.assertFalse(tunnel._track_response(json.dumps({"id": requests()[0]["id"], "result": {}})))
                    load = requests()[1]
                    self.assertEqual(load["params"]["sessionId"], session)
                    self.assertNotIn("cwd", load["params"])
                    self.assertFalse(tunnel._track_response(json.dumps({
                        "method": "session/update", "params": {"sessionId": session, "_meta": {"isReplay": True}},
                    })))
                    self.assertFalse(tunnel._track_response(json.dumps({"id": load["id"], "result": {}})))
                    self.assertEqual(len(requests()), 3)
                    self.assertEqual(requests()[-1]["params"]["prompt"][0]["text"], "/sync acp-observed")
                    self.assertEqual(requests()[-1]["id"], 3)

    def test_cancelled_remote_prompt_is_not_reattached(self):
        tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]))
        session = "gemini-" + "1" * 24
        tunnel._prepare_request({"id": 8, "method": "session/prompt", "params": {"sessionId": session, "prompt": []}})
        tunnel._prepare_request({"method": "session/cancel", "params": {"sessionId": session}})
        child = mock.Mock(stdin=io.BytesIO())
        with mock.patch.object(sys, "stdout", io.BytesIO()) as output:
            tunnel._replay_after_reconnect(child)
            self.assertNotIn(b"session/prompt", child.stdin.getvalue())
            self.assertEqual(json.loads(output.getvalue())["result"]["stopReason"], "cancelled")

    def test_failed_replay_load_fails_original_request_without_sync(self):
        tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]))
        session = "gemini-" + "d" * 24
        tunnel._prepare_request({"id": 30, "method": "session/prompt",
                                 "params": {"sessionId": session, "prompt": []}})
        child = mock.Mock(stdin=io.BytesIO())
        with mock.patch.object(sys, "stdout", io.BytesIO()) as output:
            tunnel._replay_after_reconnect(child)
            load = json.loads(child.stdin.getvalue())
            self.assertFalse(tunnel._track_response(json.dumps({"id": load["id"], "error": {"code": -32000}})))
            self.assertNotIn(b"session/prompt", child.stdin.getvalue())
            reply = json.loads(output.getvalue())
            self.assertEqual(reply["id"], 30)
            self.assertIn("session/load", reply["error"]["message"])
            self.assertIsNone(tunnel.inflight_prompt)

    def test_request_during_reconnect_waits_and_forwards_after_replay(self):
        import threading
        import time

        session = "gemini-" + "e" * 24
        tunnel = remote_acp.RemoteTunnel(remote_acp.parser().parse_args([]))
        tunnel._prepare_request({"method": "initialize", "id": 1})
        tunnel._track_response(json.dumps({"id": 1, "result": {}}))
        tunnel._prepare_request({"method": "session/load", "id": 2, "params": {"sessionId": session}})
        tunnel._track_response(json.dumps({"id": 2, "result": {}}))
        tunnel.disconnected = True

        class CaptureStdin:
            def __init__(self):
                self.lines = []

            def write(self, data):
                self.lines.append(data.decode("utf-8") if isinstance(data, bytes) else data)

            def flush(self):
                pass

            def close(self):
                pass

        new_child = mock.Mock(stdin=CaptureStdin())
        tunnel.child = new_child

        def finish_reconnect():
            time.sleep(0.05)
            tunnel._replay_after_reconnect(new_child)
            sent = [json.loads(line) for line in new_child.stdin.lines]
            tunnel._track_response(json.dumps({"id": sent[0]["id"], "result": {}}))
            sent = [json.loads(line) for line in new_child.stdin.lines]
            tunnel._track_response(json.dumps({"id": sent[1]["id"], "result": {}}))

        prompt_line = (json.dumps({
            "jsonrpc": "2.0", "id": 9, "method": "session/prompt",
            "params": {"sessionId": session, "prompt": [{"type": "text", "text": "After blip"}]},
        }) + "\n").encode("utf-8")

        reconnector = threading.Thread(target=finish_reconnect)
        reconnector.start()
        out_buf = io.BytesIO()
        with mock.patch.object(sys, "stdin", io.BytesIO(prompt_line)), \
             mock.patch.object(sys, "stdout", out_buf):
            tunnel._stdin_loop()
        reconnector.join(timeout=2)

        self.assertEqual(out_buf.getvalue(), b"")
        forwarded = [json.loads(line) for line in new_child.stdin.lines]
        self.assertEqual([m["method"] for m in forwarded], ["initialize", "session/load", "session/prompt"])
        self.assertEqual(forwarded[2]["id"], 9)
        self.assertEqual(forwarded[2]["params"]["prompt"][0]["text"], "After blip")

    def test_reconnect_counter_resets_after_successful_replay_and_survives_clean_drop(self):
        import threading
        import time

        class ScriptedProc:
            def __init__(self, exit_code, auto_reply_replay=True, wait_for_prompt_id=None):
                self.written = []
                self.stdin = self
                self._exit_code = exit_code
                self._auto_reply_replay = auto_reply_replay
                self._wait_for_prompt_id = wait_for_prompt_id
                self._cond = threading.Condition()
                self.returncode = None
                self._done = False
                self.stdout = self._iter_stdout()
                self.stderr = io.BytesIO(b"")

            def write(self, data):
                with self._cond:
                    self.written.append(data.decode("utf-8") if isinstance(data, bytes) else data)
                    self._cond.notify_all()

            def flush(self):
                pass

            def close(self):
                with self._cond:
                    self.returncode = self._exit_code
                    self._done = True
                    self._cond.notify_all()

            def _wait_written(self, count):
                deadline = time.monotonic() + 3.0
                with self._cond:
                    while len(self.written) < count and not self._done and time.monotonic() < deadline:
                        self._cond.wait(timeout=0.05)
                    return self.written[count - 1] if len(self.written) >= count else None

            def _iter_stdout(self):
                if self._auto_reply_replay:
                    for idx in (1, 2):
                        raw = self._wait_written(idx)
                        if not raw:
                            break
                        req = json.loads(raw)
                        yield (json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {}}) + "\n").encode()
                else:
                    raw1 = self._wait_written(1)
                    if raw1:
                        yield (json.dumps({"jsonrpc": "2.0", "id": json.loads(raw1)["id"], "result": {"protocolVersion": 1}}) + "\n").encode()
                    raw2 = self._wait_written(2)
                    if raw2:
                        req2 = json.loads(raw2)
                        yield (json.dumps({"jsonrpc": "2.0", "id": req2["id"], "result": {"sessionId": req2["params"]["sessionId"]}}) + "\n").encode()
                if self._wait_for_prompt_id is not None:
                    raw3 = self._wait_written(3)
                    if raw3:
                        req3 = json.loads(raw3)
                        yield (json.dumps({"jsonrpc": "2.0", "id": req3["id"], "result": {"stopReason": "end_turn"}}) + "\n").encode()
                with self._cond:
                    self.returncode = self._exit_code
                    self._done = True
                    self._cond.notify_all()

            def poll(self):
                return self.returncode if self._done else None

            def wait(self, timeout=None):
                deadline = time.monotonic() + (timeout or 3.0)
                with self._cond:
                    while not self._done and time.monotonic() < deadline:
                        self._cond.wait(timeout=0.02)
                if not self._done:
                    raise subprocess.TimeoutExpired("fake", timeout)
                return self.returncode

            def terminate(self):
                self.close()

        session_id = "gemini-" + "f" * 24
        # 5 spawns (> MAX_RECONNECT_ATTEMPTS=3), including an unexpected rc=0 drop in the middle
        procs = [
            ScriptedProc(exit_code=255, auto_reply_replay=False),
            ScriptedProc(exit_code=0, auto_reply_replay=True),
            ScriptedProc(exit_code=255, auto_reply_replay=True),
            ScriptedProc(exit_code=255, auto_reply_replay=True),
            ScriptedProc(exit_code=0, auto_reply_replay=True, wait_for_prompt_id=99),
        ]
        spawn_count = 0

        def fake_popen(*args, **kwargs):
            nonlocal spawn_count
            proc = procs[spawn_count]
            spawn_count += 1
            return proc

        class StagedStdin:
            def __iter__(self):
                yield (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n").encode()
                yield (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": session_id}}) + "\n").encode()
                # Wait until 5th proc has spawned, then send a prompt and hold open until it finishes
                deadline = time.monotonic() + 5.0
                while spawn_count < len(procs) and time.monotonic() < deadline:
                    time.sleep(0.01)
                yield (json.dumps({
                    "jsonrpc": "2.0", "id": 99, "method": "session/prompt",
                    "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Still alive"}]},
                }) + "\n").encode()
                while not procs[-1]._done and time.monotonic() < deadline:
                    time.sleep(0.01)

        out_buf = io.BytesIO()
        opts = remote_acp.parser().parse_args(["--host", "win-mac"])
        tunnel = remote_acp.RemoteTunnel(opts, popen=fake_popen)
        with mock.patch.object(sys, "stdin", StagedStdin()), \
             mock.patch.object(sys, "stdout", out_buf), \
             mock.patch.object(remote_acp, "RECONNECT_BACKOFF_SECONDS", (0.01,)):
            rc = tunnel.run()

        self.assertEqual(rc, 0)
        self.assertEqual(spawn_count, 5)
        self.assertEqual(tunnel.reconnects, 0)
        delivered = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(delivered[-1], {"jsonrpc": "2.0", "id": 99, "result": {"stopReason": "end_turn"}})

    def test_choose_host_fails_over_and_respects_proxyjump(self):
        options = remote_acp.parser().parse_args(["--host", "hackintosh-ula,hackintosh"])
        resolved = {
            "hackintosh-ula": ("fd7a:115c:a1e0::882c:232f", 22, None),
            "hackintosh": ("100.126.35.46", 22, "dee"),
            "dee": ("100.68.170.121", 22, None),
        }
        probed = []

        def fake_reachable(host, port, timeout=3.0):
            probed.append((host, port))
            return host == "100.68.170.121"

        with mock.patch.object(remote_acp, "resolve_ssh_host", side_effect=lambda _ssh, alias: resolved[alias]), \
             mock.patch.object(remote_acp, "is_host_reachable", side_effect=fake_reachable):
            chosen = remote_acp.choose_host(options)

        self.assertEqual(chosen, "hackintosh")
        self.assertEqual(probed, [("fd7a:115c:a1e0::882c:232f", 22), ("100.68.170.121", 22)])

    def test_choose_host_single_host_skips_probe(self):
        options = remote_acp.parser().parse_args(["--host", "win-mac"])
        with mock.patch.object(remote_acp, "resolve_ssh_host") as resolve_mock:
            self.assertEqual(remote_acp.choose_host(options), "win-mac")
        resolve_mock.assert_not_called()

    def test_remote_command_does_not_force_chat_tool_loop(self):
        options = remote_acp.parser().parse_args(["--host", "hackintosh-ula"])
        command = remote_acp.remote_command(options)
        self.assertNotIn("GEMINI_BRIDGE_CHAT_TOOL_LOOP", command)


if __name__ == "__main__":
    unittest.main()
