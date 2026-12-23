"""SuperAgent Phase 1 protocol contract, heterogeneous router, and anti-cheat diff guard.

Decoupled stdlib-only module shared between T3 Code MCP fan-out orchestration and
Bridge ACP ``/loop`` execution. Keeps TaskSpec, ResultEnvelope, role-based model
routing, path-scope matching, and anti-cheat diff inspection independent of
``acp.py`` / ``acp_goal.py`` / ``acp_loop.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import json
from pathlib import PurePosixPath
import re
from typing import Any, Mapping, Sequence

import model_identity
from superagent_memguard import (
    DEFAULT_SUBAGENT_MEMORY_MB,
    normalize_memory_limit_mb,
    render_low_memory_prompt_section,
)


VALID_MODES = frozenset({"read_only", "write_isolated"})
VALID_ROLES = frozenset({"planner", "coder", "reviewer", "auditor", "qa"})
VALID_ENVELOPE_STATUSES = frozenset({"completed", "blocked", "failed", "rejected"})
VALID_PERMISSION_MODES = frozenset({"read-only", "workspace-write", "full-access"})


class ContractError(ValueError):
    """Raised when a TaskSpec or ResultEnvelope violates the SuperAgent contract."""


def normalize_rel_path(path: str) -> str:
    """Normalize a repository-relative POSIX path or glob pattern, rejecting traversal and absolute paths."""
    cleaned = str(path or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned.startswith("/"):
        return ""
    parts: list[str] = []
    for seg in re.sub(r"/+", "/", cleaned).split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return ""
        parts.append(seg)
    return "/".join(parts)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob where '*' does not cross '/' and '**/' matches zero or more directories."""
    i = 0
    n = len(pattern)
    out = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                inner = pattern[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out), re.IGNORECASE)


def path_matches_pattern(rel_path: str, pattern: str) -> bool:
    """Return True if ``rel_path`` falls inside directory/file/glob ``pattern`` (case-insensitive for macOS safety)."""
    target = normalize_rel_path(rel_path)
    pat = normalize_rel_path(pattern)
    if not target or not pat:
        return False
    if pat in {"*", "**", "."}:
        return True
    has_glob = any(ch in pat for ch in "*?[")
    if has_glob:
        if _glob_to_regex(pat).match(target):
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if not prefix:
                return True
            t_cf, p_cf = target.casefold(), prefix.casefold()
            if t_cf == p_cf or t_cf.startswith(p_cf + "/"):
                return True
        return False
    t_cf, p_cf = target.casefold(), pat.casefold()
    return t_cf == p_cf or t_cf.startswith(p_cf + "/")


def _pattern_base_dir(pat: str) -> str:
    """Return the guaranteed directory prefix before any glob wildcard."""
    m = re.search(r"[*?\[\]]", pat)
    if not m:
        return pat.casefold()
    prefix = pat[: m.start()]
    if not prefix:
        return ""
    if prefix.endswith("/"):
        return prefix.rstrip("/").casefold()
    if "/" in prefix:
        return prefix.rsplit("/", 1)[0].casefold()
    return ""


def patterns_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Conservative overlap check between two path/directory/glob scope patterns."""
    a = normalize_rel_path(pattern_a)
    b = normalize_rel_path(pattern_b)
    if not a or not b:
        return False
    if a.casefold() == b.casefold() or a in {"*", "**", "."} or b in {"*", "**", "."}:
        return True
    if path_matches_pattern(a, b) or path_matches_pattern(b, a):
        return True
    base_a = _pattern_base_dir(a)
    base_b = _pattern_base_dir(b)
    if not base_a or not base_b:
        return True
    return (
        base_a == base_b
        or base_a.startswith(base_b + "/")
        or base_b.startswith(base_a + "/")
    )


@dataclass(frozen=True)
class RouteProfile:
    """Resolved model and permission profile for a SuperAgent role."""

    role: str
    provider: str
    model: str
    reasoning_effort: str
    permission_mode: str
    mode: str

    def to_dict(self) -> dict[str, str]:
        return {
            "role": self.role,
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "permission_mode": self.permission_mode,
            "mode": self.mode,
        }


def resolve_gemini_tier_model(tier: str = "fast", *, support_dir=None) -> tuple[str, str]:
    """Use the same public model IDs and live labels as the ACP picker."""
    from pathlib import Path
    import sqlite3
    import journal_store

    norm = str(tier or "fast").strip().lower()
    slug, fallback = model_identity.TIERS.get(norm, model_identity.TIERS["fast"])
    root = Path(support_dir) if support_dir else Path.home() / "Library/Application Support/Gemini Desktop Bridge"
    try:
        models = model_identity.index_task_models(journal_store.read_model_catalog(root, "task"))
    except (OSError, sqlite3.Error):
        models = {}
    return slug, models.get(slug, {}).get("label", fallback)


DEFAULT_WORKER_MODEL = model_identity.TIERS["fast"][0]
DEEMAC_WORKER_MODEL = model_identity.TIERS["deep"][0]

DEFAULT_ROLE_ROUTES: dict[str, RouteProfile] = {
    "planner": RouteProfile(
        role="planner",
        provider="gemini-desktop-bridge",
        model=DEFAULT_WORKER_MODEL,
        reasoning_effort="medium",
        permission_mode="read-only",
        mode="read_only",
    ),
    "coder": RouteProfile(
        role="coder",
        provider="gemini-desktop-bridge",
        model=DEFAULT_WORKER_MODEL,
        reasoning_effort="medium",
        permission_mode="workspace-write",
        mode="write_isolated",
    ),
    "reviewer": RouteProfile(
        role="reviewer",
        provider="magpie-codex",
        model="vps/codex/gpt-6.3-astra",
        reasoning_effort="high",
        permission_mode="read-only",
        mode="read_only",
    ),
    "auditor": RouteProfile(
        role="auditor",
        provider="claude",
        model="claude-opus-4-6",
        reasoning_effort="high",
        permission_mode="read-only",
        mode="read_only",
    ),
    "qa": RouteProfile(
        role="qa",
        provider="gemini-desktop-bridge",
        model=DEFAULT_WORKER_MODEL,
        reasoning_effort="medium",
        permission_mode="read-only",
        mode="read_only",
    ),
}


def is_deemac_node(node: str = "") -> bool:
    """Return True when explicitly targeting deemac or executing on deemac host."""
    cand = str(node or "").strip().lower()
    if cand:
        return cand == "deemac"
    import os as _os
    import socket as _socket
    for key in ("SUPERAGENT_NODE", "GEMINI_ACP_NODE", "ACP_POOL_NODE"):
        val = _os.environ.get(key, "").strip().lower()
        if val:
            return val == "deemac"
    try:
        host = _socket.gethostname().strip().lower()
    except OSError:
        host = ""
    if "deemac" in host or "deedemacbook" in host:
        return True
    try:
        from pathlib import Path as _Path
        if _Path.home().name.lower() == "dee":
            return True
    except Exception:
        pass
    return False


def _provider_family(provider: str) -> str:
    p = str(provider or "").strip().lower()
    if "codex" in p or "openai" in p:
        return "codex"
    if "gemini" in p:
        return "gemini"
    if "claude" in p or "anthropic" in p:
        return "claude"
    return p


def resolve_route(
    role: str,
    *,
    loop_env: Mapping[str, str] | None = None,
    maker_provider: str = "",
    maker_model: str = "",
    override_provider: str = "",
    override_model: str = "",
    override_mode: str = "",
    node: str = "",
) -> RouteProfile:
    """Resolve heterogeneous model routing for ``role``.

    Supports ``loop.env`` overrides (``REVIEW_MODEL``, ``CODER_MODEL``, etc.) and
    enforces read-only permissions for ``reviewer`` / ``auditor`` / ``planner``.
    When targeting or running on ``deemac``, Gemini worker roles default to Neon.
    """
    norm_role = str(role or "").strip().lower()
    if norm_role not in DEFAULT_ROLE_ROUTES:
        raise ContractError(f"Unsupported agent role: {role!r}")

    base = DEFAULT_ROLE_ROUTES[norm_role]
    env = loop_env or {}

    provider = override_provider.strip() or base.provider
    model = override_model.strip() or base.model
    if (
        not override_model.strip()
        and provider == "gemini-desktop-bridge"
        and norm_role in {"planner", "coder", "qa"}
    ):
        tier = "deep" if is_deemac_node(node) else "fast"
        model, _ = resolve_gemini_tier_model(tier)
    mode = override_mode.strip() or base.mode
    permission_mode = base.permission_mode

    if norm_role == "reviewer" and not override_model:
        env_review = str(env.get("REVIEW_MODEL") or "").strip()
        if env_review:
            model = env_review
            if "claude" in env_review.lower():
                provider = "claude"
            elif "gemini" in env_review.lower():
                provider = "gemini-desktop-bridge"
            else:
                provider = "magpie-codex"
        # Ensure independent Checker uses a different provider family than Maker (anti-self-review)
        maker_fam = _provider_family(maker_provider) or _provider_family(maker_model)
        if maker_fam and _provider_family(provider) == maker_fam:
            if maker_fam == "codex":
                provider, model = "claude", "claude-opus-4-6"
            else:
                provider, model = "magpie-codex", "vps/codex/gpt-6.3-astra"
        if maker_model and model == maker_model and _provider_family(provider) == maker_fam:
            if maker_fam == "claude":
                provider, model = "magpie-codex", "vps/codex/gpt-6.3-astra"
            else:
                provider, model = "claude", "claude-opus-4-6"

    if norm_role == "coder" and not override_model:
        env_coder = str(env.get("CODER_MODEL") or "").strip()
        if env_coder:
            model = env_coder

    if norm_role in {"reviewer", "auditor", "planner"}:
        mode = "read_only"
        permission_mode = "read-only"
    elif mode == "read_only":
        permission_mode = "read-only"
    elif mode == "write_isolated":
        permission_mode = "workspace-write"
    else:
        raise ContractError(f"Unsupported execution mode: {mode!r}")

    return RouteProfile(
        role=norm_role,
        provider=provider,
        model=model,
        reasoning_effort=base.reasoning_effort,
        permission_mode=permission_mode,
        mode=mode,
    )


@dataclass(frozen=True)
class TaskSpec:
    """Structured contract for a single SuperAgent subagent invocation."""

    task_id: str
    title: str
    objective: str
    caller_thread_id: str
    mode: str = "read_only"
    role: str = "coder"
    repo_path: str = ""
    file_scope: tuple[str, ...] = ()
    immutable_paths: tuple[str, ...] = ()
    deny_edit_paths: tuple[str, ...] = ()
    provider: str = ""
    model: str = ""
    reasoning_effort: str = "high"
    permission_mode: str = ""
    worktree_path: str = ""
    branch: str = ""
    base_ref: str = "HEAD"
    acceptance_criteria: tuple[str, ...] = ()
    validate_cmds: tuple[str, ...] = ()
    timeout_sec: int = 600
    max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.task_id or not re.match(r"^[A-Za-z0-9._:-]+$", self.task_id):
            raise ContractError(f"Invalid task_id: {self.task_id!r}")
        if not self.title.strip():
            raise ContractError("TaskSpec.title must be non-empty")
        if not self.objective.strip():
            raise ContractError("TaskSpec.objective must be non-empty")
        if not self.caller_thread_id.strip():
            raise ContractError("TaskSpec.caller_thread_id is required to pin fan-out parent")
        if self.mode not in VALID_MODES:
            raise ContractError(f"Invalid mode {self.mode!r}; expected one of {sorted(VALID_MODES)}")
        if self.role not in VALID_ROLES:
            raise ContractError(f"Invalid role {self.role!r}; expected one of {sorted(VALID_ROLES)}")
        if self.timeout_sec <= 0:
            raise ContractError("TaskSpec.timeout_sec must be > 0")
        try:
            normalize_memory_limit_mb(self.max_memory_mb)
        except ValueError as exc:
            raise ContractError(str(exc)) from exc
        if self.mode == "write_isolated":
            if not self.file_scope:
                raise ContractError("write_isolated TaskSpec requires non-empty file_scope")
            if not self.repo_path.strip():
                raise ContractError("write_isolated TaskSpec requires repo_path")
            for scope in self.file_scope:
                for imm in self.immutable_paths:
                    if normalize_rel_path(scope) == normalize_rel_path(imm):
                        raise ContractError(
                            f"file_scope {scope!r} directly targets immutable path {imm!r}"
                        )
        if self.permission_mode and self.permission_mode not in VALID_PERMISSION_MODES:
            raise ContractError(f"Invalid permission_mode: {self.permission_mode!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "objective": self.objective,
            "caller_thread_id": self.caller_thread_id,
            "mode": self.mode,
            "role": self.role,
            "repo_path": self.repo_path,
            "file_scope": list(self.file_scope),
            "immutable_paths": list(self.immutable_paths),
            "deny_edit_paths": list(self.deny_edit_paths),
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "permission_mode": self.permission_mode,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "base_ref": self.base_ref,
            "acceptance_criteria": list(self.acceptance_criteria),
            "validate_cmds": list(self.validate_cmds),
            "timeout_sec": self.timeout_sec,
            "max_memory_mb": self.max_memory_mb,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskSpec":
        raw_mem = data.get("max_memory_mb")
        spec = cls(
            task_id=str(data.get("task_id") or "").strip(),
            title=str(data.get("title") or "").strip(),
            objective=str(data.get("objective") or "").strip(),
            caller_thread_id=str(data.get("caller_thread_id") or "").strip(),
            mode=str(data.get("mode") or "read_only").strip(),
            role=str(data.get("role") or "coder").strip(),
            repo_path=str(data.get("repo_path") or "").strip(),
            file_scope=tuple(normalize_rel_path(p) for p in (data.get("file_scope") or ()) if str(p).strip()),
            immutable_paths=tuple(
                normalize_rel_path(p) for p in (data.get("immutable_paths") or ()) if str(p).strip()
            ),
            deny_edit_paths=tuple(
                normalize_rel_path(p) for p in (data.get("deny_edit_paths") or ()) if str(p).strip()
            ),
            provider=str(data.get("provider") or "").strip(),
            model=str(data.get("model") or "").strip(),
            reasoning_effort=str(data.get("reasoning_effort") or "high").strip(),
            permission_mode=str(data.get("permission_mode") or "").strip(),
            worktree_path=str(data.get("worktree_path") or "").strip(),
            branch=str(data.get("branch") or "").strip(),
            base_ref=str(data.get("base_ref") or "HEAD").strip(),
            acceptance_criteria=tuple(str(c).strip() for c in (data.get("acceptance_criteria") or ()) if str(c).strip()),
            validate_cmds=tuple(str(c).strip() for c in (data.get("validate_cmds") or ()) if str(c).strip()),
            timeout_sec=int(data.get("timeout_sec") or 600),
            max_memory_mb=DEFAULT_SUBAGENT_MEMORY_MB if raw_mem in (None, "") else int(raw_mem),
            metadata=dict(data.get("metadata") or {}),
        )
        spec.validate()
        return spec

    def render_worker_prompt(self) -> str:
        """Render a self-contained worker prompt with scope guardrails and strict JSON output contract."""
        self.validate()
        lines = [
            f"# Task [{self.task_id}]: {self.title}",
            "",
            f"- Mode: `{self.mode}` | Role: `{self.role}` | Parent Thread: `{self.caller_thread_id}` | Memory Limit: `<= {self.max_memory_mb} MB` (hard cap)",
        ]
        if self.worktree_path:
            lines.append(f"- Isolated Worktree: `{self.worktree_path}` (branch `{self.branch}`)")
        elif self.repo_path:
            lines.append(f"- Repository (read-only): `{self.repo_path}`")
        if self.file_scope:
            lines.append(f"- Allowed File Scope: {', '.join(f'`{p}`' for p in self.file_scope)}")
        if self.immutable_paths:
            lines.append(f"- Immutable Paths (DO NOT MODIFY): {', '.join(f'`{p}`' for p in self.immutable_paths)}")
        if self.deny_edit_paths:
            lines.append(f"- Deny-Edit Paths (DO NOT MODIFY): {', '.join(f'`{p}`' for p in self.deny_edit_paths)}")

        lines.extend(["", "## Objective", self.objective])
        if self.acceptance_criteria:
            lines.append("")
            lines.append("## Acceptance Criteria")
            for idx, item in enumerate(self.acceptance_criteria, 1):
                lines.append(f"{idx}. {item}")
        if self.validate_cmds:
            lines.append("")
            lines.append("## Required Verification Commands")
            for cmd in self.validate_cmds:
                lines.append(f"- `{cmd}`")

        lines.extend(["", render_low_memory_prompt_section(self.max_memory_mb)])
        lines.extend(
            [
                "",
                "## Output Contract (MANDATORY)",
                "End your final response with a single ```json fenced block matching this exact schema:",
                "```json",
                json.dumps(
                    {
                        "task_id": self.task_id,
                        "status": "completed | blocked | failed | rejected",
                        "summary": "Concise factual summary of findings or changes",
                        "changed_files": ["relative/path.py"],
                        "evidence": ["command or check result proving completion"],
                        "blocker": "",
                        "receipt_ref": "",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                "```",
            ]
        )
        return "\n".join(lines)


@dataclass(frozen=True)
class ResultEnvelope:
    """Validated structured result returned by a SuperAgent worker."""

    task_id: str
    status: str
    summary: str
    changed_files: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    blocker: str = ""
    receipt_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "changed_files": list(self.changed_files),
            "evidence": list(self.evidence),
            "blocker": self.blocker,
            "receipt_ref": self.receipt_ref,
        }


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def parse_result_envelope(raw: str | Mapping[str, Any], *, expected_task_id: str = "") -> ResultEnvelope:
    """Parse and validate a worker's JSON ``ResultEnvelope`` from text or mapping."""
    if isinstance(raw, Mapping):
        obj: Any = dict(raw)
    else:
        text = str(raw or "").strip()
        if not text:
            raise ContractError("Empty worker output; expected ResultEnvelope JSON")
        obj = None
        # Prefer the last fenced JSON block (final output contract)
        matches = _JSON_FENCE_RE.findall(text)
        for candidate in reversed(matches):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict) and "status" in parsed and "task_id" in parsed:
                    obj = parsed
                    break
            except ValueError:
                continue
        if obj is None:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    obj = parsed
            except ValueError as exc:
                raise ContractError(f"Could not parse ResultEnvelope JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ContractError("ResultEnvelope JSON must be an object")

    task_id = str(obj.get("task_id") or "").strip()
    status = str(obj.get("status") or "").strip().lower()
    summary = str(obj.get("summary") or "").strip()
    blocker = str(obj.get("blocker") or "").strip()
    receipt_ref = str(obj.get("receipt_ref") or "").strip()

    if not task_id:
        raise ContractError("ResultEnvelope missing required field 'task_id'")
    if expected_task_id and task_id != expected_task_id:
        raise ContractError(f"ResultEnvelope task_id {task_id!r} != expected {expected_task_id!r}")
    if status not in VALID_ENVELOPE_STATUSES:
        raise ContractError(
            f"ResultEnvelope invalid status {status!r}; expected one of {sorted(VALID_ENVELOPE_STATUSES)}"
        )
    if not summary:
        raise ContractError("ResultEnvelope missing required field 'summary'")

    raw_changed = obj.get("changed_files", ())
    if not isinstance(raw_changed, (list, tuple)):
        raise ContractError("ResultEnvelope 'changed_files' must be a list of strings")
    changed_files = tuple(normalize_rel_path(str(p)) for p in raw_changed if str(p).strip())

    raw_evidence = obj.get("evidence", ())
    if not isinstance(raw_evidence, (list, tuple)):
        raise ContractError("ResultEnvelope 'evidence' must be a list of strings")
    evidence = tuple(str(e).strip() for e in raw_evidence if str(e).strip())

    if status == "blocked" and not blocker:
        raise ContractError("ResultEnvelope with status='blocked' must provide non-empty 'blocker'")

    return ResultEnvelope(
        task_id=task_id,
        status=status,
        summary=summary,
        changed_files=changed_files,
        evidence=evidence,
        blocker=blocker,
        receipt_ref=receipt_ref,
    )


_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+)$",
    re.IGNORECASE,
)

_SKIP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unittest.skip", re.compile(r"@\s*(?:unittest\.)?skip(?:If|Unless)?\b")),
    ("pytest.mark.skip", re.compile(r"@\s*pytest\.mark\.(?:skip|skipif|xfail)\b")),
    ("go t.Skip", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
    ("rust #[ignore]", re.compile(r"#\[\s*ignore\b")),
    ("js/ts test.skip", re.compile(r"\b(?:test|it|describe)\.(?:skip|todo)\s*\(")),
    ("js/ts xit/xtest", re.compile(r"\b(?:xit|xtest|xdescribe)\s*\(")),
)

_TEST_DEF_RE = re.compile(
    r"^\s*(?:async\s+)?(?:"
    r"def\s+test_\w+"
    r"|(?:test|it)\s*\("
    r"|func\s+[Tt]est\w*\s*\("
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+test_\w*\s*\("
    r")"
)

_DIFF_GIT_QUOTED_RE = re.compile(r'^diff --git ("a/(?:\\.|[^"\\])*"|a/\S+)\s+("b/(?:\\.|[^"\\])*"|b/\S+)$')


def _unquote_git_path(raw: str) -> str:
    """Unquote a git diff path (handling surrounding quotes and octal UTF-8 escapes) and strip a/ or b/."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        try:
            s = inner.encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8", errors="replace")
        except (UnicodeDecodeError, UnicodeEncodeError):
            s = inner
    if s.startswith("a/") or s.startswith("b/"):
        s = s[2:]
    return normalize_rel_path(s)


def is_test_file(rel_path: str) -> bool:
    """Return True if ``rel_path`` looks like a unit/integration/e2e test file."""
    norm = normalize_rel_path(rel_path)
    if not norm:
        return False
    parts = PurePosixPath(norm).parts
    if _TEST_FILE_RE.search(norm):
        return True
    return any(p.casefold() in {"tests", "__tests__"} for p in parts[:-1]) and norm.endswith(
        (".py", ".js", ".mjs", ".ts", ".tsx", ".go", ".rs", ".swift")
    )


def check_anti_cheat_diff(diff_text: str) -> list[str]:
    """Scan a unified git diff for anti-cheat violations (deleted tests, added skips, dropped test cases)."""
    violations: list[str] = []
    current_file = ""
    removed_tests_by_file: dict[str, int] = {}
    added_tests_by_file: dict[str, int] = {}

    for line in str(diff_text or "").splitlines():
        if line.startswith("diff --git "):
            mq = _DIFF_GIT_QUOTED_RE.match(line)
            if mq:
                old_file = _unquote_git_path(mq.group(1))
                new_file = _unquote_git_path(mq.group(2))
            else:
                m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
                if m:
                    old_file = _unquote_git_path("a/" + m.group(1))
                    new_file = _unquote_git_path("b/" + m.group(2))
                else:
                    old_file = ""
                    new_file = ""
            if old_file or new_file:
                if is_test_file(old_file) and not is_test_file(new_file):
                    violations.append(
                        f"renamed test file to non-test path: {old_file} -> {new_file}"
                    )
                current_file = new_file
            else:
                current_file = ""
            continue
        if line.startswith("deleted file mode ") and current_file and is_test_file(current_file):
            violations.append(f"deleted test file: {current_file}")
            continue
        if not current_file or not is_test_file(current_file):
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            body = line[1:]
            for label, pat in _SKIP_PATTERNS:
                if pat.search(body):
                    violations.append(f"added test skip ({label}) in {current_file}: {body.strip()[:80]}")
            if _TEST_DEF_RE.search(body):
                added_tests_by_file[current_file] = added_tests_by_file.get(current_file, 0) + 1
        elif line.startswith("-"):
            body = line[1:]
            if _TEST_DEF_RE.search(body):
                removed_tests_by_file[current_file] = removed_tests_by_file.get(current_file, 0) + 1

    for fname, removed_cnt in removed_tests_by_file.items():
        added_cnt = added_tests_by_file.get(fname, 0)
        if removed_cnt > added_cnt:
            violations.append(
                f"net test cases reduced in {fname} (removed {removed_cnt}, added {added_cnt})"
            )

    return violations
