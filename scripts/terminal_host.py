#!/usr/bin/env python3
"""Standalone build and packaging helpers for the dedicated Swift 5.8 Terminal Host.

Designed for Gemini Bridge 0.3.0 (ADR 0007, ADR 0014) to be wired into
scripts/build_unified.py and scripts/install_unified.py without sharing Node
permissions, touching TCC databases, or mutating host installations at build time.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR_RELPATH = Path("terminal-host")
INFO_PLIST_TEMPLATE_RELPATH = SOURCE_DIR_RELPATH / "Info.plist"

BUNDLE_ID = "io.desktopacp.terminal-host"
BUNDLE_NAME = "Gemini Terminal Host"
APP_NAME = "Gemini Terminal Host.app"
EXECUTABLE_NAME = "GeminiTerminalHost"

EXECUTABLE_RELPATH = Path("Contents/MacOS") / EXECUTABLE_NAME
BUNDLED_NODE_RELPATH = Path("Contents/Helpers/node")
BUNDLED_TERMINAL_RELPATH = Path("Contents/Resources/terminal")
INFO_PLIST_RELPATH = Path("Contents/Info.plist")
NESTED_APP_RELPATH = Path("Contents/Helpers") / APP_NAME

LAUNCHD_LABEL = "local.gemini-terminal-bridge.host"
DEFAULT_VERSION = "0.3.0"
DEFAULT_BUILD_VERSION = "300"
DEFAULT_MIN_MACOS = "13.0"

FORBIDDEN_BUNDLE_IDS = frozenset({
    "io.desktopacp.bridge-console",
    "local.gemini.desktop.bridge",
    "com.google.gemini",
    "local.gemini.native",
})

TERMINAL_MJS_MODULES = (
    "src/bridge.mjs",
    "src/host.mjs",
    "src/peer_net.mjs",
    "src/ego_mcp_bridge.mjs",
    "src/t3_mcp_bridge.mjs",
    "src/task_guard.mjs",
)
TERMINAL_PACKAGE_FILES = (
    "package.json",
    "package-lock.json",
    "LICENSE",
)

SHARED_SYSTEM_NODE_PREFIXES = (
    "/usr/bin/",
    "/usr/local/",
    "/opt/homebrew/",
    "/opt/local/",
    "/nix/",
    "/Library/Frameworks/Node",
)
SHARED_USER_NODE_SUBPATHS = (
    ".local/bin/",
    ".nvm/",
    ".volta/",
    ".fnm/",
    ".asdf/",
    ".nodenv/",
    "Library/pnpm/",
)

_MH_MAGIC_64_LE = 0xFEEDFACF
_MH_MAGIC_64_BE = 0xCFFAEDFE
_FAT_MAGIC_BE = 0xCAFEBABE
_FAT_MAGIC_64_BE = 0xCAFEBABF
_CPU_TYPES = {
    0x0100000C: "arm64",
    0x01000007: "x86_64",
}

CommandRunner = Callable[..., subprocess.CompletedProcess]


class TerminalHostBuildError(RuntimeError):
    """Raised when Terminal Host validation, compilation, or packaging fails."""


@dataclass(frozen=True)
class TerminalHostArtifact:
    """Immutable build receipt for integrating Terminal Host into manifest.json."""

    app_path: Path
    executable_path: Path
    bundled_node_path: Path
    info_plist_path: Path
    bundle_id: str
    bundle_name: str
    version: str
    build_version: str
    arch: str
    minimum_macos: str
    executable_sha256: str
    bundled_node_sha256: str
    info_plist_sha256: str
    sources: Dict[str, str]
    embedded_terminal_files: Dict[str, str] = field(default_factory=dict)
    terminal_archive_path: Optional[Path] = None
    terminal_archive_sha256: Optional[str] = None
    designated_requirement: Optional[str] = None

    def to_manifest_dict(self) -> Dict[str, object]:
        payload: Dict[str, object] = {
            "bundleId": self.bundle_id,
            "bundleName": self.bundle_name,
            "nestedPath": str(NESTED_APP_RELPATH),
            "version": self.version,
            "buildVersion": self.build_version,
            "arch": self.arch,
            "minimum": self.minimum_macos,
            "executableSha256": self.executable_sha256,
            "bundledNodeSha256": self.bundled_node_sha256,
            "infoPlistSha256": self.info_plist_sha256,
        }
        if self.embedded_terminal_files:
            payload["embeddedTerminalFiles"] = dict(self.embedded_terminal_files)
        if self.terminal_archive_sha256:
            payload["terminalArchiveSha256"] = self.terminal_archive_sha256
        if self.designated_requirement:
            payload["designatedRequirement"] = self.designated_requirement
        return payload


def default_runner(
    cmd: Sequence[object],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(part) for part in cmd],
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def terminal_host_sources(root: Path = ROOT) -> List[Path]:
    src_dir = root / SOURCE_DIR_RELPATH
    if not src_dir.is_dir():
        raise TerminalHostBuildError(f"Missing Terminal Host source directory: {src_dir}")
    swift_files = sorted(p for p in src_dir.glob("*.swift") if p.is_file())
    if not swift_files:
        raise TerminalHostBuildError(f"No Swift sources found in {src_dir}")
    if not any(p.name == "main.swift" for p in swift_files):
        raise TerminalHostBuildError(f"Expected main.swift entry point in {src_dir}")
    return swift_files


def source_hashes(root: Path = ROOT) -> Dict[str, str]:
    swift_files = terminal_host_sources(root)
    tracked: List[Path] = list(swift_files)
    plist_template = root / INFO_PLIST_TEMPLATE_RELPATH
    if plist_template.is_file():
        tracked.append(plist_template)
    helper_script = root / "scripts/terminal_host.py"
    if helper_script.is_file():
        tracked.append(helper_script)
    return {p.relative_to(root).as_posix(): sha256_file(p) for p in sorted(tracked)}


def is_shared_node_path(path: Path, *, home: Optional[Path] = None) -> bool:
    candidate_paths: List[str] = []
    raw_norm = str(path)
    if not raw_norm.startswith("/"):
        raw_norm = str(path.expanduser().absolute())
    candidate_paths.append(raw_norm)
    try:
        resolved_norm = str(path.expanduser().resolve())
        if resolved_norm not in candidate_paths:
            candidate_paths.append(resolved_norm)
    except OSError:
        pass

    for candidate in candidate_paths:
        for prefix in SHARED_SYSTEM_NODE_PREFIXES:
            if candidate.startswith(prefix) or candidate.startswith("/private" + prefix):
                return True

    home_obj = (home or Path.home()).expanduser()
    home_bases: List[str] = []
    raw_home = str(home_obj).rstrip("/")
    if raw_home:
        home_bases.append(raw_home)
    try:
        resolved_home = str(home_obj.resolve()).rstrip("/")
        if resolved_home and resolved_home not in home_bases:
            home_bases.append(resolved_home)
    except OSError:
        pass

    for candidate in candidate_paths:
        for home_dir in home_bases:
            for rel in SHARED_USER_NODE_SUBPATHS:
                if candidate.startswith(f"{home_dir}/{rel}"):
                    return True
    return False


def inspect_executable_binary(path: Path) -> Dict[str, object]:
    try:
        with path.open("rb") as handle:
            header = handle.read(512)
    except OSError as exc:
        raise TerminalHostBuildError(f"Cannot read binary {path}: {exc}") from exc

    if len(header) < 4:
        return {"kind": "empty", "archs": ()}
    if header.startswith(b"#!"):
        return {"kind": "script", "archs": ()}

    le_magic = struct.unpack("<I", header[:4])[0]
    be_magic = struct.unpack(">I", header[:4])[0]

    if le_magic == _MH_MAGIC_64_LE and len(header) >= 8:
        cputype = struct.unpack("<I", header[4:8])[0]
        arch = _CPU_TYPES.get(cputype, f"unknown-0x{cputype:x}")
        return {"kind": "macho", "archs": (arch,)}

    if be_magic == _MH_MAGIC_64_BE and len(header) >= 8:
        cputype = struct.unpack(">I", header[4:8])[0]
        arch = _CPU_TYPES.get(cputype, f"unknown-0x{cputype:x}")
        return {"kind": "macho", "archs": (arch,)}

    if be_magic in (_FAT_MAGIC_BE, _FAT_MAGIC_64_BE) and len(header) >= 8:
        nfat = struct.unpack(">I", header[4:8])[0]
        if 0 < nfat <= 16:
            stride = 20 if be_magic == _FAT_MAGIC_BE else 32
            archs: List[str] = []
            for idx in range(nfat):
                offset = 8 + idx * stride
                if offset + 4 > len(header):
                    break
                cputype = struct.unpack(">I", header[offset : offset + 4])[0]
                arch = _CPU_TYPES.get(cputype, f"unknown-0x{cputype:x}")
                if arch not in archs:
                    archs.append(arch)
            return {"kind": "macho", "archs": tuple(archs)}

    return {"kind": "unknown", "archs": ()}


def validate_node_runtime_source(
    node_binary: Path,
    *,
    expected_arch: Optional[str] = None,
    allow_script_stub: bool = False,
    allow_shared_source_copy: bool = False,
    home: Optional[Path] = None,
) -> Dict[str, object]:
    if not isinstance(node_binary, Path):
        node_binary = Path(node_binary)

    expanded = node_binary.expanduser()
    if not allow_shared_source_copy:
        if is_shared_node_path(expanded, home=home):
            raise TerminalHostBuildError(
                f"Refusing shared Node runtime path {expanded}; stage a dedicated standalone Node binary."
            )

    if not expanded.exists():
        raise TerminalHostBuildError(f"Bundled Node source does not exist: {expanded}")

    resolved = expanded.resolve()
    if not resolved.is_file():
        raise TerminalHostBuildError(f"Bundled Node source is not a regular file: {expanded}")

    if not allow_shared_source_copy and is_shared_node_path(resolved, home=home):
        raise TerminalHostBuildError(
            f"Refusing Node source resolving to shared runtime path {resolved}; stage a dedicated standalone Node binary."
        )

    info = inspect_executable_binary(resolved)
    kind = info["kind"]
    archs: Tuple[str, ...] = tuple(info["archs"])  # type: ignore[arg-type]

    if kind == "script":
        if not allow_script_stub:
            raise TerminalHostBuildError(
                f"Refusing script wrapper {resolved} for bundled Node (set allow_script_stub=True only in isolated stub tests)."
            )
        return {"path": resolved, "kind": kind, "archs": archs}

    if kind != "macho":
        raise TerminalHostBuildError(
            f"Bundled Node source {resolved} is not a valid 64-bit Mach-O executable (detected kind={kind})."
        )

    if expected_arch and expected_arch not in archs:
        raise TerminalHostBuildError(
            f"Bundled Node architecture mismatch for {resolved}: expected {expected_arch}, found {archs}."
        )

    return {"path": resolved, "kind": kind, "archs": archs}


def build_info_plist(
    *,
    root: Path = ROOT,
    version: str = DEFAULT_VERSION,
    build_version: str = DEFAULT_BUILD_VERSION,
    minimum_macos: str = DEFAULT_MIN_MACOS,
    bundle_id: str = BUNDLE_ID,
    bundle_name: str = BUNDLE_NAME,
    executable_name: str = EXECUTABLE_NAME,
    icon_file: Optional[str] = None,
) -> Dict[str, object]:
    clean_id = bundle_id.strip()
    if not clean_id or clean_id in FORBIDDEN_BUNDLE_IDS:
        raise TerminalHostBuildError(
            f"Invalid Terminal Host CFBundleIdentifier '{bundle_id}'; must remain distinct from {sorted(FORBIDDEN_BUNDLE_IDS)}."
        )

    template_path = root / INFO_PLIST_TEMPLATE_RELPATH
    if template_path.is_file():
        loaded = plistlib.loads(template_path.read_bytes())
        if not isinstance(loaded, dict):
            raise TerminalHostBuildError(f"Info.plist template at {template_path} is not a plist dictionary.")
        plist_dict: Dict[str, object] = dict(loaded)
    else:
        plist_dict = {}

    for ui_nib_key in ("NSMainNibFile", "NSMainStoryboardFile", "NSPrincipalClass"):
        plist_dict.pop(ui_nib_key, None)

    plist_dict.update({
        "CFBundleIdentifier": clean_id,
        "CFBundleName": bundle_name,
        "CFBundleDisplayName": bundle_name,
        "CFBundleExecutable": executable_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": build_version,
        "LSMinimumSystemVersion": minimum_macos,
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    })
    if icon_file:
        plist_dict["CFBundleIconFile"] = icon_file
    return plist_dict


def compile_terminal_host(
    *,
    output_binary: Path,
    root: Path = ROOT,
    arch: Optional[str] = None,
    minimum_macos: str = DEFAULT_MIN_MACOS,
    swiftc: str = "/usr/bin/swiftc",
    optimize: bool = True,
    verify_minos: bool = True,
    runner: Optional[CommandRunner] = None,
) -> Path:
    run_cmd = runner or default_runner
    target_arch = arch or platform.machine()
    if target_arch not in ("arm64", "x86_64"):
        raise TerminalHostBuildError(f"Unsupported macOS target architecture: {target_arch}")

    swift_files = terminal_host_sources(root)
    output_binary.parent.mkdir(parents=True, exist_ok=True)

    cmd: List[str] = [
        swiftc,
        "-swift-version",
        "5",
        "-target",
        f"{target_arch}-apple-macosx{minimum_macos}",
    ]
    if optimize:
        cmd.append("-O")
    cmd.extend(str(src) for src in swift_files)
    cmd.extend(["-o", str(output_binary)])

    try:
        run_cmd(cmd, timeout=180)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise TerminalHostBuildError(f"swiftc failed compiling Terminal Host: {detail}") from exc

    if not output_binary.is_file():
        raise TerminalHostBuildError(f"swiftc did not produce output binary at {output_binary}")
    output_binary.chmod(0o755)

    if verify_minos:
        try:
            vtool = run_cmd(["xcrun", "vtool", "-show-build", str(output_binary)], timeout=30)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise TerminalHostBuildError(f"vtool build check failed for {output_binary}: {detail}") from exc
        pattern = rf"\bminos\s+{re.escape(minimum_macos)}\b"
        if not re.search(pattern, vtool.stdout or ""):
            raise TerminalHostBuildError(
                f"Compiled binary {output_binary} missing expected minos {minimum_macos}:\n{vtool.stdout}"
            )

    return output_binary


def stage_terminal_runtime(
    *,
    terminal_src_dir: Path,
    destination_dir: Path,
    include_node_modules: bool = False,
    required_only: bool = False,
) -> Dict[str, str]:
    if not terminal_src_dir.is_dir():
        raise TerminalHostBuildError(f"Terminal source directory not found: {terminal_src_dir}")

    entry = terminal_src_dir / "src/host.mjs"
    if not entry.is_file():
        raise TerminalHostBuildError(f"Missing required entry script: {entry}")

    destination_dir.mkdir(parents=True, exist_ok=True)
    staged_hashes: Dict[str, str] = {}

    candidates = list(TERMINAL_MJS_MODULES) + list(TERMINAL_PACKAGE_FILES)
    for rel in candidates:
        src_file = terminal_src_dir / rel
        if not src_file.is_file():
            if rel == "src/host.mjs" or not required_only:
                raise TerminalHostBuildError(f"Missing expected terminal file: {src_file}")
            continue
        dst_file = destination_dir / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_file, dst_file)
        dst_file.chmod(0o644)
        staged_hashes[rel] = sha256_file(dst_file)

    if include_node_modules:
        nm_src = terminal_src_dir / "node_modules"
        if not nm_src.is_dir():
            raise TerminalHostBuildError(f"Requested include_node_modules=True, missing {nm_src}")
        nm_dst = destination_dir / "node_modules"
        if nm_dst.exists():
            shutil.rmtree(nm_dst)
        shutil.copytree(
            nm_src,
            nm_dst,
            symlinks=False,
            ignore=shutil.ignore_patterns(".DS_Store", ".cache"),
        )

    return staged_hashes


def package_terminal_archive(
    *,
    terminal_src_dir: Path,
    archive_path: Path,
    include_node_modules: bool = True,
    required_only: bool = False,
    runner: Optional[CommandRunner] = None,
) -> str:
    run_cmd = runner or default_runner
    if not terminal_src_dir.is_dir():
        raise TerminalHostBuildError(f"Terminal source directory not found: {terminal_src_dir}")
    if not (terminal_src_dir / "src/host.mjs").is_file():
        raise TerminalHostBuildError(f"Missing required entry script: {terminal_src_dir / 'src/host.mjs'}")

    items: List[str] = []
    for rel in list(TERMINAL_MJS_MODULES) + list(TERMINAL_PACKAGE_FILES):
        candidate = terminal_src_dir / rel
        if candidate.is_file():
            items.append(rel)
        elif rel == "src/host.mjs" or not required_only:
            raise TerminalHostBuildError(f"Missing expected terminal archive input: {candidate}")

    if include_node_modules:
        if not (terminal_src_dir / "node_modules").is_dir():
            raise TerminalHostBuildError(f"Missing node_modules directory in {terminal_src_dir}")
        items.append("node_modules")

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "/usr/bin/tar",
        "-czf",
        str(archive_path),
        "--exclude=.DS_Store",
        "--exclude=node_modules/.cache",
        *items,
    ]
    env = dict(os.environ, COPYFILE_DISABLE="1")
    try:
        run_cmd(cmd, cwd=terminal_src_dir, env=env, timeout=150)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise TerminalHostBuildError(f"Failed creating terminal archive {archive_path}: {detail}") from exc

    return sha256_file(archive_path)


def _nested_macho_code_targets(app_bundle: Path) -> List[Path]:
    main_exec = (app_bundle / EXECUTABLE_RELPATH).resolve()
    targets: List[Path] = []
    for candidate in sorted(app_bundle.rglob("*")):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if candidate.resolve() == main_exec:
            continue
        if "_CodeSignature" in candidate.parts:
            continue
        if inspect_executable_binary(candidate)["kind"] == "macho":
            targets.append(candidate)
    targets.sort(key=lambda p: (-len(p.parts), p.as_posix()))
    return targets


def sign_terminal_host_bundle(
    app_bundle: Path,
    *,
    signer: Sequence[str],
    expected_bundle_id: str = BUNDLE_ID,
    expected_identity: Optional[str] = None,
    verify: bool = True,
    runner: Optional[CommandRunner] = None,
) -> str:
    """Sign nested Mach-O binaries then the outer Terminal Host bundle.

    NOTE: Never called automatically unless an explicit `signer` command sequence
    is supplied by the main-repository release builder.
    """
    if not signer:
        raise TerminalHostBuildError("signer command sequence cannot be empty.")
    run_cmd = runner or default_runner

    for inner_code in _nested_macho_code_targets(app_bundle):
        run_cmd([*signer, str(inner_code)], timeout=60)

    run_cmd([*signer, str(app_bundle)], timeout=60)

    if not verify:
        return ""

    run_cmd(["codesign", "--verify", "--strict", "--deep", str(app_bundle)], timeout=60)
    req_proc = run_cmd(["codesign", "-d", "-r-", str(app_bundle)], timeout=30)
    combined = "\n".join(part for part in (req_proc.stdout, req_proc.stderr) if part)
    designated = next(
        (line.strip() for line in combined.splitlines() if "designated =>" in line),
        "",
    )
    if f'identifier "{expected_bundle_id}"' not in designated:
        raise TerminalHostBuildError(
            f"Designated requirement for {app_bundle} missing identifier '{expected_bundle_id}': {designated!r}"
        )
    if expected_identity and expected_identity.lower() not in designated.lower():
        raise TerminalHostBuildError(
            f"Designated requirement for {app_bundle} missing expected signing identity '{expected_identity}': {designated!r}"
        )
    return designated


def probe_bundle_identity(
    app_bundle: Path,
    *,
    terminal_root: Optional[Path] = None,
    verify_layout: bool = False,
    runner: Optional[CommandRunner] = None,
) -> Dict[str, object]:
    run_cmd = runner or default_runner
    executable = app_bundle / EXECUTABLE_RELPATH
    cmd: List[str] = [
        str(executable),
        "--verify-layout" if verify_layout else "--describe",
    ]
    if terminal_root is not None:
        cmd.extend(["--terminal-root", str(terminal_root)])
    try:
        proc = run_cmd(cmd, timeout=15)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise TerminalHostBuildError(f"Terminal Host layout probe failed: {detail}") from exc

    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise TerminalHostBuildError(f"Invalid JSON from Terminal Host --describe: {proc.stdout!r}") from exc
    if not isinstance(data, dict):
        raise TerminalHostBuildError("Expected JSON object from Terminal Host --describe.")
    return data


def build_terminal_host_bundle(
    *,
    output_dir: Path,
    node_binary: Path,
    root: Path = ROOT,
    arch: Optional[str] = None,
    version: str = DEFAULT_VERSION,
    build_version: str = DEFAULT_BUILD_VERSION,
    minimum_macos: str = DEFAULT_MIN_MACOS,
    bundle_id: str = BUNDLE_ID,
    bundle_name: str = BUNDLE_NAME,
    app_name: str = APP_NAME,
    terminal_src_dir: Optional[Path] = None,
    embed_terminal_tree: bool = False,
    include_node_modules: bool = False,
    required_terminal_files_only: bool = False,
    archive_output_path: Optional[Path] = None,
    icon_path: Optional[Path] = None,
    signer: Optional[Sequence[str]] = None,
    expected_identity: Optional[str] = None,
    allow_script_stub: bool = False,
    allow_shared_source_copy: bool = False,
    verify_minos: bool = True,
    probe_built_binary: bool = False,
    overwrite: bool = False,
    home: Optional[Path] = None,
    runner: Optional[CommandRunner] = None,
) -> TerminalHostArtifact:
    target_arch = arch or platform.machine()
    validated_node = validate_node_runtime_source(
        node_binary,
        expected_arch=target_arch,
        allow_script_stub=allow_script_stub,
        allow_shared_source_copy=allow_shared_source_copy,
        home=home,
    )
    resolved_node_src: Path = validated_node["path"]  # type: ignore[assignment]

    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    final_app = output_dir / app_name
    if final_app.exists() and not overwrite:
        raise TerminalHostBuildError(f"Destination bundle already exists: {final_app}")

    icon_stem: Optional[str] = None
    if icon_path is not None:
        if not icon_path.is_file():
            raise TerminalHostBuildError(f"Icon file does not exist: {icon_path}")
        icon_stem = icon_path.stem if icon_path.suffix == ".icns" else icon_path.name

    plist_payload = build_info_plist(
        root=root,
        version=version,
        build_version=build_version,
        minimum_macos=minimum_macos,
        bundle_id=bundle_id,
        bundle_name=bundle_name,
        executable_name=EXECUTABLE_NAME,
        icon_file=icon_stem,
    )

    with tempfile.TemporaryDirectory(dir=output_dir) as stage_raw:
        stage_dir = Path(stage_raw)
        staged_app = stage_dir / app_name
        macos_dir = staged_app / "Contents/MacOS"
        helpers_dir = staged_app / "Contents/Helpers"
        resources_dir = staged_app / "Contents/Resources"
        for folder in (macos_dir, helpers_dir, resources_dir):
            folder.mkdir(parents=True, exist_ok=True)

        staged_exec = staged_app / EXECUTABLE_RELPATH
        compile_terminal_host(
            output_binary=staged_exec,
            root=root,
            arch=target_arch,
            minimum_macos=minimum_macos,
            verify_minos=verify_minos,
            runner=runner,
        )

        staged_node = staged_app / BUNDLED_NODE_RELPATH
        shutil.copyfile(resolved_node_src, staged_node)
        staged_node.chmod(0o755)
        if staged_node.is_symlink() or not staged_node.is_file():
            raise TerminalHostBuildError("Bundled Node inside app bundle must be a standalone regular file.")

        if icon_path is not None:
            shutil.copyfile(icon_path, resources_dir / icon_path.name)

        embedded_files: Dict[str, str] = {}
        if embed_terminal_tree:
            if terminal_src_dir is None:
                raise TerminalHostBuildError("embed_terminal_tree=True requires terminal_src_dir.")
            embedded_files = stage_terminal_runtime(
                terminal_src_dir=terminal_src_dir,
                destination_dir=staged_app / BUNDLED_TERMINAL_RELPATH,
                include_node_modules=include_node_modules,
                required_only=required_terminal_files_only,
            )

        staged_plist = staged_app / INFO_PLIST_RELPATH
        staged_plist.write_bytes(plistlib.dumps(plist_payload, sort_keys=True))

        designated_req: Optional[str] = None
        if signer is not None:
            designated_req = sign_terminal_host_bundle(
                staged_app,
                signer=signer,
                expected_bundle_id=bundle_id,
                expected_identity=expected_identity,
                verify=True,
                runner=runner,
            )

        if probe_built_binary and platform.machine() == target_arch:
            probe_data = probe_bundle_identity(
                staged_app,
                terminal_root=(staged_app / BUNDLED_TERMINAL_RELPATH) if embed_terminal_tree else terminal_src_dir,
                verify_layout=bool(embed_terminal_tree or terminal_src_dir is not None),
                runner=runner,
            )
            if probe_data.get("bundleIdentifier") != bundle_id or not probe_data.get("bundledNodeValid"):
                raise TerminalHostBuildError(f"Built Terminal Host failed self-probe: {probe_data}")

        archive_sha: Optional[str] = None
        if archive_output_path is not None:
            if terminal_src_dir is None:
                raise TerminalHostBuildError("archive_output_path requires terminal_src_dir.")
            archive_sha = package_terminal_archive(
                terminal_src_dir=terminal_src_dir,
                archive_path=archive_output_path,
                include_node_modules=include_node_modules,
                required_only=required_terminal_files_only,
                runner=runner,
            )

        exec_sha = sha256_file(staged_exec)
        node_sha = sha256_file(staged_node)
        plist_sha = sha256_file(staged_plist)
        tracked_sources = source_hashes(root)

        if final_app.exists():
            shutil.rmtree(final_app)
        staged_app.rename(final_app)

    return TerminalHostArtifact(
        app_path=final_app,
        executable_path=final_app / EXECUTABLE_RELPATH,
        bundled_node_path=final_app / BUNDLED_NODE_RELPATH,
        info_plist_path=final_app / INFO_PLIST_RELPATH,
        bundle_id=bundle_id,
        bundle_name=bundle_name,
        version=version,
        build_version=build_version,
        arch=target_arch,
        minimum_macos=minimum_macos,
        executable_sha256=exec_sha,
        bundled_node_sha256=node_sha,
        info_plist_sha256=plist_sha,
        sources=tracked_sources,
        embedded_terminal_files=embedded_files,
        terminal_archive_path=archive_output_path,
        terminal_archive_sha256=archive_sha,
        designated_requirement=designated_req,
    )


def launch_agent_program_arguments(
    app_bundle: Path,
    *,
    terminal_root: Optional[Path] = None,
    entry_relpath: Optional[str] = None,
    workdir: Optional[Path] = None,
    passthrough_args: Sequence[str] = (),
) -> List[str]:
    executable = app_bundle / EXECUTABLE_RELPATH
    args: List[str] = [str(executable)]
    if terminal_root is not None:
        args.extend(["--terminal-root", str(terminal_root)])
    if entry_relpath is not None:
        args.extend(["--entry", entry_relpath])
    if workdir is not None:
        args.extend(["--workdir", str(workdir)])
    if passthrough_args:
        args.append("--")
        args.extend(str(item) for item in passthrough_args)
    return args


def build_launch_agent_plist(
    app_bundle: Path,
    *,
    terminal_root: Optional[Path] = None,
    log_path: Optional[Path] = None,
    environment: Optional[Mapping[str, str]] = None,
    label: str = LAUNCHD_LABEL,
    bundle_id: str = BUNDLE_ID,
    keep_alive: bool = True,
    run_at_load: bool = True,
) -> Dict[str, object]:
    effective_workdir = terminal_root or (app_bundle / BUNDLED_TERMINAL_RELPATH)
    plist_data: Dict[str, object] = {
        "Label": label,
        "AssociatedBundleIdentifiers": [bundle_id],
        "ProgramArguments": launch_agent_program_arguments(
            app_bundle,
            terminal_root=terminal_root,
        ),
        "WorkingDirectory": str(effective_workdir),
        "KeepAlive": keep_alive,
        "RunAtLoad": run_at_load,
        "ProcessType": "Background",
    }
    if log_path is not None:
        plist_data["StandardOutPath"] = str(log_path)
        plist_data["StandardErrorPath"] = str(log_path)
    if environment:
        plist_data["EnvironmentVariables"] = {str(k): str(v) for k, v in environment.items()}
    return plist_data
