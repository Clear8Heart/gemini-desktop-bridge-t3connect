import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DeploymentTest(unittest.TestCase):
    def test_clean_install_and_update_launch_acp_by_command_path(self):
        with tempfile.TemporaryDirectory() as home:
            support = Path(home) / "Library/Application Support/Gemini Desktop Bridge"
            env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1", T3CODE_THREAD_ID="install-test")
            for update in (False, True):
                with self.subTest(update=update):
                    if update:
                        (support / "acp.py").chmod(0o600)
                    result = subprocess.run(
                        ["/bin/bash", "scripts/deploy.sh", "--local", "--skip-tests"],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.check_entrypoints(support, env)

    def check_entrypoints(self, support, env):
        self.assertEqual((support / "api_server.py").read_bytes(), (ROOT / "bridge/api_server.py").read_bytes())
        self.assertTrue(os.access(support / "api_server.py", os.X_OK))
        self.assertFalse((support / "api-key.json").exists())
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
            {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(support)}},
        ]
        self.assertTrue(os.access(support / "acp.py", os.X_OK))
        response = subprocess.run(
            [str(support / "acp.py")], cwd=support.parent, env=env,
            input="".join(json.dumps(request) + "\n" for request in requests),
            capture_output=True, text=True, check=True, timeout=15,
        )
        frames = [json.loads(line) for line in response.stdout.splitlines() if line.strip()]
        by_id = {frame["id"]: frame for frame in frames if "id" in frame}
        init, session = by_id[1], by_id[2]
        self.assertEqual(init["result"]["agentInfo"]["name"], "gemini-desktop-bridge")
        self.assertTrue(session["result"]["sessionId"].startswith("gemini-acp-session-"))
        subprocess.run([str(support / "remote_acp.py"), "--help"], cwd=support.parent, env=env,
                       capture_output=True, timeout=15, check=True)

    def test_remote_deployment_with_native_symlinks(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            target = root / "src/gemini-desktop-bridge-native/bridge"
            target.mkdir(parents=True)
            support = root / "Library/Application Support/Gemini Desktop Bridge"
            support.mkdir(parents=True)
            legacy = root / "web-api.py"
            legacy.write_text("legacy")
            (support / "api_server.py").symlink_to(legacy)
            stub = root / "ssh"
            stub.write_text('#!/bin/bash\nexec /bin/bash -c "${!#}"\n')
            stub.chmod(0o700)
            env = dict(os.environ, HOME=home, PATH=home + ":" + os.environ["PATH"], T3CODE_THREAD_ID="install-test")
            result = subprocess.run(
                ["/bin/bash", "scripts/deploy.sh", "--host", "win-mac", "--skip-tests"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((support / "acp.py").resolve(), (target / "acp.py").resolve())
            self.assertEqual((support / "api_server.py").resolve(), (target / "api_server.py").resolve())
            self.assertEqual(legacy.read_text(), "legacy")
            backup = next((support / "backups").glob("*/support-api_server.py.link"))
            self.assertEqual(backup.read_text().strip(), str(legacy))
            self.check_entrypoints(support, env)
