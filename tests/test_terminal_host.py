"""Isolated unit and runtime tests for the dedicated Swift 5.8 Terminal Host."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import terminal_host as th  # noqa: E402


STUB_NODE_SCRIPT = """#!/usr/bin/python3 -B
import json
import os
from pathlib import Path
import signal
import sys
import time

mode = os.environ.get("STUB_MODE", "dump")
out_file = os.environ.get("STUB_OUT")
ready_file = os.environ.get("STUB_READY")


def emit(payload):
    raw = json.dumps(payload, sort_keys=True)
    if out_file:
        Path(out_file).write_text(raw, encoding="utf-8")
    else:
        sys.stdout.write(raw + "\\n")
        sys.stdout.flush()


if mode == "dump":
    emit({
        "argv": sys.argv,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "entry_content": Path(sys.argv[1]).read_text(encoding="utf-8").strip(),
        "env": {
            key: val
            for key, val in os.environ.items()
            if key.startswith(("GTB_", "STUB_", "CUSTOM_")) or key == "PATH"
        },
    })
    sys.exit(int(os.environ.get("STUB_EXIT_CODE", "0")))

if mode == "trap_signal":
    events = []

    def handle_sig(signum, _frame):
        events.append(signum)
        emit({"signals": list(events), "pid": os.getpid()})
        if signum != signal.SIGHUP or os.environ.get("STUB_EXIT_ON_HUP") == "1":
            sys.exit(int(os.environ.get("STUB_SIGNAL_EXIT", "0")))

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, handle_sig)
    if ready_file:
        Path(ready_file).write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(0.03)

if mode == "default_signal":
    if ready_file:
        Path(ready_file).write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(0.05)

if mode == "ignore_sigterm":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if ready_file:
        Path(ready_file).write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(0.05)

sys.stderr.write(f"Unknown STUB_MODE={mode}\\n")
sys.exit(99)
"""


def _write_synthetic_macho(path: Path, arch: str = "arm64") -> Path:
    cpu = 0x0100000C if arch == "arm64" else 0x01000007
    header = struct.pack("<IIIIIIII", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0)
    path.write_bytes(header)
    path.chmod(0o755)
    return path


def _write_synthetic_fat_macho(path: Path) -> Path:
    fat_header = struct.pack(">II", 0xCAFEBABE, 2)
    slice_arm = struct.pack(">IIIII", 0x0100000C, 0, 64, 32, 14)
    slice_x86 = struct.pack(">IIIII", 0x01000007, 3, 128, 32, 12)
    path.write_bytes(fat_header + slice_arm + slice_x86 + b"\x00" * 128)
    path.chmod(0o755)
    return path


def _wait_for_file(path: Path, timeout_s: float = 5.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return content
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for file {path}")


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class TerminalHostPackageUnitTests(unittest.TestCase):
    def test_macho_and_shared_node_validation(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            fake_home = tmp / "fake-home"
            (fake_home / ".local/bin").mkdir(parents=True)
            (fake_home / ".nvm/versions/node/v22.0.0/bin").mkdir(parents=True)

            shared_local = _write_synthetic_macho(fake_home / ".local/bin/node", "arm64")
            shared_nvm = _write_synthetic_macho(
                fake_home / ".nvm/versions/node/v22.0.0/bin/node", "arm64"
            )

            for shared in (shared_local, shared_nvm, Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
                with self.subTest(shared=str(shared)):
                    self.assertTrue(th.is_shared_node_path(shared, home=fake_home))
                    with self.assertRaises(th.TerminalHostBuildError):
                        th.validate_node_runtime_source(shared, expected_arch="arm64", home=fake_home)

            staged_dir = tmp / "staged-runtime"
            staged_dir.mkdir()
            symlink_to_shared = staged_dir / "node-link"
            symlink_to_shared.symlink_to(shared_local)
            with self.assertRaises(th.TerminalHostBuildError):
                th.validate_node_runtime_source(symlink_to_shared, expected_arch="arm64", home=fake_home)

            arm_bin = _write_synthetic_macho(staged_dir / "node-arm64", "arm64")
            x86_bin = _write_synthetic_macho(staged_dir / "node-x86_64", "x86_64")
            fat_bin = _write_synthetic_fat_macho(staged_dir / "node-universal")

            info_arm = th.validate_node_runtime_source(arm_bin, expected_arch="arm64", home=fake_home)
            self.assertEqual(info_arm["archs"], ("arm64",))
            with self.assertRaises(th.TerminalHostBuildError):
                th.validate_node_runtime_source(x86_bin, expected_arch="arm64", home=fake_home)

            for arch in ("arm64", "x86_64"):
                info_fat = th.validate_node_runtime_source(fat_bin, expected_arch=arch, home=fake_home)
                self.assertEqual(info_fat["archs"], ("arm64", "x86_64"))

            script_stub = staged_dir / "node-stub"
            script_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script_stub.chmod(0o755)
            with self.assertRaises(th.TerminalHostBuildError):
                th.validate_node_runtime_source(script_stub, expected_arch="arm64", home=fake_home)
            stub_ok = th.validate_node_runtime_source(
                script_stub, expected_arch="arm64", allow_script_stub=True, home=fake_home
            )
            self.assertEqual(stub_ok["kind"], "script")

    def test_info_plist_enforces_distinct_headless_identity(self):
        for forbidden in th.FORBIDDEN_BUNDLE_IDS:
            with self.subTest(forbidden=forbidden), self.assertRaises(th.TerminalHostBuildError):
                th.build_info_plist(bundle_id=forbidden)

        plist_data = th.build_info_plist(version="0.3.0", build_version="301", icon_file="GeminiBridge")
        self.assertEqual(plist_data["CFBundleIdentifier"], "io.desktopacp.terminal-host")
        self.assertEqual(plist_data["CFBundleExecutable"], "GeminiTerminalHost")
        self.assertIs(plist_data["LSUIElement"], True)
        self.assertNotIn("NSMainNibFile", plist_data)
        self.assertNotIn("NSMainStoryboardFile", plist_data)
        self.assertNotIn("NSAppleEventsUsageDescription", plist_data)
        self.assertEqual(plist_data["CFBundleIconFile"], "GeminiBridge")

    def test_signing_sequence_orders_nested_code_before_bundle_without_real_codesign(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            app = tmp / th.APP_NAME
            (app / "Contents/MacOS").mkdir(parents=True)
            (app / "Contents/Helpers").mkdir(parents=True)
            (app / "Contents/Resources/terminal/native").mkdir(parents=True)

            _write_synthetic_macho(app / th.EXECUTABLE_RELPATH, "arm64")
            bundled_node = _write_synthetic_macho(app / th.BUNDLED_NODE_RELPATH, "arm64")
            addon = _write_synthetic_macho(app / "Contents/Resources/terminal/native/pty.node", "arm64")

            recorded = []
            fake_identity = "0000000000000000000000000000000000000000"

            def fake_runner(cmd, **_kwargs):
                seq = [str(x) for x in cmd]
                recorded.append(seq)
                if seq[:3] == ["codesign", "-d", "-r-"]:
                    dr = (
                        f'designated => identifier "{th.BUNDLE_ID}" '
                        f'and certificate leaf = H"{fake_identity}"\n'
                    )
                    return subprocess.CompletedProcess(seq, 0, stdout=dr, stderr="")
                return subprocess.CompletedProcess(seq, 0, stdout="", stderr="")

            signer = ["codesign", "--force", "--sign", fake_identity]
            designated = th.sign_terminal_host_bundle(
                app,
                signer=signer,
                expected_identity=fake_identity,
                runner=fake_runner,
            )
            self.assertIn(f'identifier "{th.BUNDLE_ID}"', designated)
            self.assertEqual(
                recorded,
                [
                    [*signer, str(addon)],
                    [*signer, str(bundled_node)],
                    [*signer, str(app)],
                    ["codesign", "--verify", "--strict", "--deep", str(app)],
                    ["codesign", "-d", "-r-", str(app)],
                ],
            )

            def mismatched_runner(cmd, **_kwargs):
                seq = [str(x) for x in cmd]
                if seq[:3] == ["codesign", "-d", "-r-"]:
                    return subprocess.CompletedProcess(
                        seq,
                        0,
                        stdout='designated => identifier "local.gemini.desktop.bridge"\n',
                        stderr="",
                    )
                return subprocess.CompletedProcess(seq, 0, stdout="", stderr="")

            with self.assertRaises(th.TerminalHostBuildError):
                th.sign_terminal_host_bundle(app, signer=signer, runner=mismatched_runner)

    def test_launch_agent_and_archive_packaging_helpers(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            term_src = tmp / "terminal-src"
            (term_src / "src").mkdir(parents=True)
            for rel in th.TERMINAL_MJS_MODULES:
                (term_src / rel).write_text(f"// {rel}\n", encoding="utf-8")
            for meta in th.TERMINAL_PACKAGE_FILES:
                (term_src / meta).write_text(f"{meta}\n", encoding="utf-8")
            (term_src / "node_modules/pkg").mkdir(parents=True)
            (term_src / "node_modules/pkg/index.js").write_text("export default 1;\n", encoding="utf-8")
            (term_src / "node_modules/.cache").mkdir(parents=True)
            (term_src / "node_modules/.cache/junk").write_text("skip\n", encoding="utf-8")

            archive_path = tmp / "out/terminal.tgz"
            digest = th.package_terminal_archive(terminal_src_dir=term_src, archive_path=archive_path)
            self.assertEqual(len(digest), 64)
            with tarfile.open(archive_path, "r:gz") as tar:
                names = set(tar.getnames())
            self.assertIn("src/host.mjs", names)
            self.assertIn("node_modules/pkg/index.js", names)
            self.assertFalse(any(".cache" in name for name in names))

            nested_app = Path("/Applications/Gemini Bridge.app") / th.NESTED_APP_RELPATH
            extracted_root = Path("/tmp/isolated-support/terminal/abcd1234")
            plist_cfg = th.build_launch_agent_plist(
                nested_app,
                terminal_root=extracted_root,
                log_path=Path("/tmp/GeminiTerminalBridge.log"),
                environment={"GTB_PORT": "3334"},
            )
            self.assertEqual(plist_cfg["Label"], th.LAUNCHD_LABEL)
            self.assertEqual(plist_cfg["AssociatedBundleIdentifiers"], [th.BUNDLE_ID])
            self.assertEqual(
                plist_cfg["ProgramArguments"],
                [
                    str(nested_app / th.EXECUTABLE_RELPATH),
                    "--terminal-root",
                    str(extracted_root),
                ],
            )
            self.assertIn("Gemini Bridge.app/Contents/Helpers/", plist_cfg["ProgramArguments"][0])


class TerminalHostSwiftRuntimeTests(unittest.TestCase):
    workspace: tempfile.TemporaryDirectory
    workspace_path: Path
    artifact: th.TerminalHostArtifact

    @classmethod
    def setUpClass(cls):
        cls.workspace = tempfile.TemporaryDirectory()
        cls.workspace_path = Path(cls.workspace.name)

        stub_node = cls.workspace_path / "staged-stub/node"
        stub_node.parent.mkdir(parents=True)
        stub_node.write_text(STUB_NODE_SCRIPT, encoding="utf-8")
        stub_node.chmod(0o755)

        term_src = cls.workspace_path / "terminal-src"
        (term_src / "src").mkdir(parents=True)
        (term_src / "src/host.mjs").write_text("// bundled-host-entry-v0.3\n", encoding="utf-8")

        cls.artifact = th.build_terminal_host_bundle(
            output_dir=cls.workspace_path / "dist",
            node_binary=stub_node,
            terminal_src_dir=term_src,
            embed_terminal_tree=True,
            required_terminal_files_only=True,
            allow_script_stub=True,
            probe_built_binary=True,
            signer=None,
        )

    @classmethod
    def tearDownClass(cls):
        cls.workspace.cleanup()

    def test_compiled_bundle_metadata_and_manifest_receipt(self):
        self.assertTrue(self.artifact.app_path.is_dir())
        self.assertTrue(self.artifact.executable_path.is_file())
        self.assertFalse(self.artifact.bundled_node_path.is_symlink())
        self.assertTrue(os.access(self.artifact.bundled_node_path, os.X_OK))

        exec_info = th.inspect_executable_binary(self.artifact.executable_path)
        self.assertEqual(exec_info["kind"], "macho")
        self.assertIn(platform.machine(), exec_info["archs"])

        otool = subprocess.run(
            ["/usr/bin/otool", "-L", str(self.artifact.executable_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        for forbidden_framework in ("AppKit.framework", "SwiftUI.framework", "ApplicationServices.framework"):
            self.assertNotIn(forbidden_framework, otool.stdout)

        plist_obj = plistlib.loads(self.artifact.info_plist_path.read_bytes())
        self.assertEqual(plist_obj["CFBundleIdentifier"], "io.desktopacp.terminal-host")
        self.assertIs(plist_obj["LSUIElement"], True)

        manifest = self.artifact.to_manifest_dict()
        self.assertEqual(manifest["bundleId"], "io.desktopacp.terminal-host")
        self.assertEqual(manifest["nestedPath"], "Contents/Helpers/Gemini Terminal Host.app")
        self.assertIn("src/host.mjs", manifest["embeddedTerminalFiles"])
        self.assertIn("terminal-host/main.swift", self.artifact.sources)
        self.assertIn("scripts/terminal_host.py", self.artifact.sources)

    def test_cross_compile_x86_64_for_win_mac_target(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            out_bin = Path(raw_tmp) / "GeminiTerminalHost-x86_64"
            th.compile_terminal_host(output_binary=out_bin, arch="x86_64", minimum_macos="13.0")
            info = th.inspect_executable_binary(out_bin)
            self.assertEqual(info["kind"], "macho")
            self.assertEqual(info["archs"], ("x86_64",))

    def test_describe_and_verify_layout_cli(self):
        data = th.probe_bundle_identity(self.artifact.app_path, verify_layout=True)
        self.assertEqual(data["bundleIdentifier"], "io.desktopacp.terminal-host")
        self.assertIs(data["bundledNodeValid"], True)
        self.assertIs(data["entryScriptExists"], True)
        self.assertIs(data["headlessUIElement"], True)
        self.assertTrue(data["entryScript"].endswith("/Contents/Resources/terminal/src/host.mjs"))

    def test_executes_bundled_node_preserves_env_and_cleans_pid_file(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            pid_file = tmp / "run/terminal-host.pid"
            custom_path = "/custom/project/bin:/usr/bin:/bin"
            env = dict(
                os.environ,
                STUB_MODE="dump",
                STUB_EXIT_CODE="0",
                GTB_PORT="4334",
                GTB_ENDPOINT_DIR=str(tmp / "endpoint"),
                CUSTOM_PROJECT_FLAG="preserved-value-123",
                PATH=custom_path,
            )
            proc = subprocess.run(
                [
                    str(self.artifact.executable_path),
                    "-psn_0_424242",
                    "--pid-file",
                    str(pid_file),
                    "--",
                    "--port",
                    "4334",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            self.assertFalse(pid_file.exists())
            payload = json.loads(proc.stdout.strip())
            resolved_app = self.artifact.app_path.resolve()
            expected_entry = resolved_app / "Contents/Resources/terminal/src/host.mjs"
            expected_workdir = resolved_app / "Contents/Resources/terminal"

            self.assertEqual(Path(payload["argv"][0]).resolve(), self.artifact.bundled_node_path.resolve())
            self.assertEqual(Path(payload["argv"][1]).resolve(), expected_entry)
            self.assertEqual(payload["argv"][2:], ["--port", "4334"])
            self.assertEqual(Path(payload["cwd"]).resolve(), expected_workdir)
            self.assertEqual(payload["entry_content"], "// bundled-host-entry-v0.3")

            child_env = payload["env"]
            self.assertEqual(child_env["GTB_PORT"], "4334")
            self.assertEqual(child_env["GTB_ENDPOINT_DIR"], str(tmp / "endpoint"))
            self.assertEqual(child_env["CUSTOM_PROJECT_FLAG"], "preserved-value-123")
            self.assertEqual(child_env["PATH"], custom_path)
            self.assertEqual(child_env["GTB_TERMINAL_HOST_BUNDLE_ID"], "io.desktopacp.terminal-host")
            self.assertEqual(
                Path(child_env["GTB_TERMINAL_HOST_EXECUTABLE"]).resolve(),
                self.artifact.executable_path.resolve(),
            )
            self.assertEqual(
                Path(child_env["GTB_TERMINAL_HOST_BUNDLED_NODE"]).resolve(),
                self.artifact.bundled_node_path.resolve(),
            )
            self.assertEqual(int(child_env["GTB_TERMINAL_HOST_PID"]), payload["ppid"])

    def test_terminal_root_override_and_exit_code_propagation(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            ext_root = tmp / "extracted-terminal"
            (ext_root / "src").mkdir(parents=True)
            (ext_root / "src/host.mjs").write_text("// extracted-archive-entry\n", encoding="utf-8")

            env = dict(os.environ, STUB_MODE="dump", STUB_EXIT_CODE="23")
            proc = subprocess.run(
                [str(self.artifact.executable_path), "--terminal-root", str(ext_root)],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 23)
            payload = json.loads(proc.stdout.strip())
            self.assertEqual(payload["entry_content"], "// extracted-archive-entry")
            self.assertEqual(Path(payload["cwd"]).resolve(), ext_root.resolve())
            self.assertEqual(Path(payload["argv"][0]).resolve(), self.artifact.bundled_node_path.resolve())

    def test_signal_forwarding_sighup_reload_and_sigterm_exit(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            ready_file = tmp / "ready.pid"
            out_file = tmp / "signals.json"
            pid_file = tmp / "host.pid"
            env = dict(
                os.environ,
                STUB_MODE="trap_signal",
                STUB_READY=str(ready_file),
                STUB_OUT=str(out_file),
                STUB_SIGNAL_EXIT="0",
            )
            proc = subprocess.Popen(
                [str(self.artifact.executable_path), "--pid-file", str(pid_file)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                child_pid = int(_wait_for_file(ready_file))
                self.assertEqual(int(_wait_for_file(pid_file)), proc.pid)

                # SIGHUP should forward to child without killing a child that handles SIGHUP as reload.
                proc.send_signal(signal.SIGHUP)
                _wait_for_file(out_file)
                first_state = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(first_state["signals"], [int(signal.SIGHUP)])
                self.assertIsNone(proc.poll())

                # SIGTERM should forward to child and exit cleanly when child exits 0.
                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=5)
                self.assertEqual(exit_code, 0)
                final_state = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(final_state["signals"], [int(signal.SIGHUP), int(signal.SIGTERM)])
                self.assertFalse(pid_file.exists())
                self.assertFalse(_pid_exists(child_pid))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # SIGINT should also forward cleanly and return child's exit code.
            ready_int = tmp / "ready-int.pid"
            out_int = tmp / "signals-int.json"
            env_int = dict(
                os.environ,
                STUB_MODE="trap_signal",
                STUB_READY=str(ready_int),
                STUB_OUT=str(out_int),
                STUB_SIGNAL_EXIT="7",
            )
            proc_int = subprocess.Popen(
                [str(self.artifact.executable_path)],
                env=env_int,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                _wait_for_file(ready_int)
                proc_int.send_signal(signal.SIGINT)
                self.assertEqual(proc_int.wait(timeout=5), 7)
                int_state = json.loads(out_int.read_text(encoding="utf-8"))
                self.assertEqual(int_state["signals"], [int(signal.SIGINT)])
            finally:
                if proc_int.poll() is None:
                    proc_int.kill()
                    proc_int.wait(timeout=3)

    def test_child_inherits_default_signal_disposition_not_sig_ign(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            ready_file = tmp / "ready.pid"
            env = dict(os.environ, STUB_MODE="default_signal", STUB_READY=str(ready_file))
            proc = subprocess.Popen(
                [str(self.artifact.executable_path), "--shutdown-grace-ms", "4000"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                child_pid = int(_wait_for_file(ready_file))
                started = time.monotonic()
                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=2.5)
                elapsed = time.monotonic() - started
                self.assertEqual(exit_code, 128 + int(signal.SIGTERM))
                self.assertLess(elapsed, 1.5)
                self.assertFalse(_pid_exists(child_pid))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)

    def test_unresponsive_child_escalates_to_sigkill_after_grace_period(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            ready_file = tmp / "ready.pid"
            env = dict(os.environ, STUB_MODE="ignore_sigterm", STUB_READY=str(ready_file))
            proc = subprocess.Popen(
                [str(self.artifact.executable_path), "--shutdown-grace-ms", "200"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                child_pid = int(_wait_for_file(ready_file))
                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=4)
                self.assertEqual(exit_code, 128 + int(signal.SIGKILL))
                deadline = time.monotonic() + 1.0
                while _pid_exists(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(_pid_exists(child_pid))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)

    def test_runtime_rejects_external_node_flag_symlinked_node_and_tampered_identity(self):
        # 1. Passing --node on CLI is strictly forbidden.
        forbidden_cli = subprocess.run(
            [str(self.artifact.executable_path), "--node", "/usr/local/bin/node"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(forbidden_cli.returncode, 78)
        self.assertIn("prohibited", forbidden_cli.stderr)

        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)

            # 2. Replacing Contents/Helpers/node with a symlink is rejected at runtime.
            symlink_app = tmp / "SymlinkNode.app"
            shutil.copytree(self.artifact.app_path, symlink_app)
            external_stub = tmp / "external-node"
            shutil.copyfile(self.artifact.bundled_node_path, external_stub)
            external_stub.chmod(0o755)
            bundled_slot = symlink_app / th.BUNDLED_NODE_RELPATH
            bundled_slot.unlink()
            bundled_slot.symlink_to(external_stub)

            symlink_run = subprocess.run(
                [str(symlink_app / th.EXECUTABLE_RELPATH)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(symlink_run.returncode, 78)
            self.assertIn("symbolic link", symlink_run.stderr)

            # 3. Tampering with Info.plist CFBundleIdentifier is rejected at runtime.
            tampered_app = tmp / "TamperedID.app"
            shutil.copytree(self.artifact.app_path, tampered_app)
            plist_path = tampered_app / th.INFO_PLIST_RELPATH
            plist_obj = plistlib.loads(plist_path.read_bytes())
            plist_obj["CFBundleIdentifier"] = "local.gemini.desktop.bridge"
            plist_path.write_bytes(plistlib.dumps(plist_obj))

            tampered_run = subprocess.run(
                [str(tampered_app / th.EXECUTABLE_RELPATH)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(tampered_run.returncode, 78)
            self.assertIn("CFBundleIdentifier", tampered_run.stderr)

            # 4. Missing src/host.mjs fails fast with exit code 78.
            empty_root = tmp / "empty-terminal"
            empty_root.mkdir()
            missing_entry = subprocess.run(
                [str(self.artifact.executable_path), "--terminal-root", str(empty_root)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(missing_entry.returncode, 78)
            self.assertIn("Entry script", missing_entry.stderr)


if __name__ == "__main__":
    unittest.main()
