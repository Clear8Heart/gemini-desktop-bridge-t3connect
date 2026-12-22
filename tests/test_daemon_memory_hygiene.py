import pathlib
import re
import unittest


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "bridge"
SWIFT_SOURCES = REPO_ROOT / "scripts" / "swift_sources.txt"


class DaemonMemoryHygieneTests(unittest.TestCase):
    def test_daemon_runtime_registered_in_swift_sources(self):
        lines = [
            line.strip()
            for line in SWIFT_SOURCES.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn("bridge/DaemonRuntime.swift", lines)

    def test_no_raw_detach_new_thread_outside_daemon_runtime(self):
        offenders = []
        for path in sorted(BRIDGE_DIR.glob("*.swift")):
            if path.name == "DaemonRuntime.swift":
                continue
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), 1):
                if "Thread.detachNewThread" in line:
                    offenders.append(f"{path.name}:{idx}: {line.strip()}")
        self.assertEqual(
            offenders,
            [],
            "Use DaemonRuntime.spawnThread(name:) instead of raw Thread.detachNewThread:\n"
            + "\n".join(offenders),
        )

    def test_long_lived_daemon_loops_use_pooled_runtime(self):
        expectations = [
            ("BridgeDaemon.swift", "func axObserverLoop()"),
            ("BridgeDaemon.swift", "func acceptLoop()"),
            ("BridgeDaemon.swift", "func handleClient(_ fd: Int32)"),
            ("BridgeDaemon.swift", "func schedulerWorkerLoop()"),
            ("BridgeDaemon.swift", "func confirmationWorkerLoop(priorityLock: Int32)"),
            ("DiagnosticObserver.swift", "func diagnosticLogLoop()"),
            ("AutomaticConfirmation.swift", "func run() throws"),
        ]
        for filename, signature in expectations:
            text = (BRIDGE_DIR / filename).read_text(encoding="utf-8")
            pos = text.find(signature)
            self.assertNotEqual(pos, -1, f"Missing {signature} in {filename}")
            window = text[pos : pos + 2500]
            self.assertIn(
                "DaemonRuntime.runLoop",
                window,
                f"{filename} ({signature}) must use DaemonRuntime.runLoop to drain autoreleasepool per iteration.",
            )
            self.assertIsNone(
                re.search(r"^\s*while\s+true\s*\{", window, re.MULTILINE),
                f"{filename} ({signature}) still has a raw `while true` loop instead of DaemonRuntime.runLoop.",
            )


if __name__ == "__main__":
    unittest.main()
