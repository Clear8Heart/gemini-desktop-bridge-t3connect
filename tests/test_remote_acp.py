import base64
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import acp
import remote_acp


class RemoteACPTest(unittest.TestCase):
    def test_output_resources_exposes_files_mentioned_by_reply(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            report = root / "ui-polish-9-standards-showcase.html"
            report.write_text("<!doctype html><html><body>preview</body></html>", encoding="utf-8")
            image = root / "screen.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            result = {
                "reply": (
                    f"已生成报告：[{report.name}](<{report}>)\n"
                    f"图片：{image}\n"
                    f"备用链接：{image.as_uri()}"
                ),
            }
            resources = acp.output_resources(result)

        self.assertEqual([item["name"] for item in resources], [report.name, image.name])
        self.assertEqual(resources[0]["type"], "resource_link")
        self.assertEqual(resources[0]["uri"], report.resolve().as_uri())
        self.assertEqual(resources[0]["mimeType"], "text/html")
        self.assertEqual(resources[1]["mimeType"], "image/png")
        self.assertEqual(resources[1]["size"], 8)

    def test_output_resources_deduplicates_media_and_markdown_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.pdf"
            path.write_bytes(b"%PDF")
            resources = acp.output_resources({
                "reply": f"[report]({path.as_uri()})\n{path}",
                "media": [{"path": str(path), "name": "report.pdf", "mime_type": "application/pdf"}],
            })
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["mimeType"], "application/pdf")

    def test_output_content_blocks_inline_images_and_link_other_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            image = root / "screen.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            report = root / "report.html"
            report.write_text("<html></html>", encoding="utf-8")
            blocks = acp.output_content_blocks({
                "media": [
                    {"path": str(image), "name": image.name, "mime_type": "image/png"},
                    {"path": str(report), "name": report.name, "mime_type": "text/html"},
                ],
            })
        self.assertEqual([block["type"] for block in blocks], ["image", "resource_link"])
        self.assertEqual(base64.b64decode(blocks[0]["data"]), b"\x89PNG\r\n\x1a\n")
        self.assertEqual(blocks[1]["mimeType"], "text/html")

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

    def test_remote_mode_does_not_query_t3_cli(self):
        binding = "gemini-" + "3" * 24
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_REMOTE": "1"}, clear=False), \
             mock.patch.object(acp.subprocess, "run") as run:
            self.assertEqual(
                acp.t3_status(binding),
                {"binding_id": binding, "t3_status": "remote", "running": False, "auto_sync": False},
            )
            with self.assertRaisesRegex(ValueError, "unavailable in remote mode"):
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


if __name__ == "__main__":
    unittest.main()
