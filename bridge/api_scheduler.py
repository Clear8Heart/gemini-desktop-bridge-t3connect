"""Pure Python 3.9 scheduling decision engine for Gemini Bridge 0.3 API entrypoints.

This module implements stateless/in-memory scheduling decisions per docs/scheduling-0.3.md
and ADR 0011 without network I/O, disk I/O, or distributed consensus:
- Dynamic placement scoped strictly to new API entrypoints (`entry_source == "api"`).
- Account-group quota deduplication and threshold tiers (>=30%, 10-30%, <10%, 0%, unknown).
- Cluster limits derived from per-node profiles, including standby capacity;
  native window operations serialized at 1 per node; SuperAgent subtasks counted in caps.
- Dynamic capacity degradation under memory, CPU, window latency, and error/watchdog pressure.
- Strict explicit pinned-node enforcement (`model@node` or `pinned_node`).
- Cross-account handoff restrictions for bound sessions.
- Priority queue with aging, view/cancel/reorder, max-wait timeout, and HTTP 429 admission.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENTRY_API = "api"
ENTRY_ACP = "acp"

ROLE_PRIMARY = "primary"
ROLE_STANDBY = "standby"

TASK_CONTROL = "control"
TASK_SESSION_FOLLOWUP = "session_followup"
TASK_USER_NEW = "user_new"
TASK_SUPERAGENT_SUBTASK = "superagent_subtask"
TASK_BACKGROUND = "background"

VALID_TASK_KINDS = frozenset({
    TASK_CONTROL,
    TASK_SESSION_FOLLOWUP,
    TASK_USER_NEW,
    TASK_SUPERAGENT_SUBTASK,
    TASK_BACKGROUND,
})

QUOTA_NORMAL = "normal"
QUOTA_DEGRADED = "degraded"
QUOTA_CRITICAL = "critical"
QUOTA_EXHAUSTED = "exhausted"
QUOTA_UNKNOWN = "unknown"

ACTION_DISPATCH = "dispatch"
ACTION_QUEUE = "queue"
ACTION_WAIT = "wait"
ACTION_REJECT = "reject"
ACTION_BYPASS = "bypass"

MODEL_AUTO = "gemini-auto"
MODEL_HELIUM = "gemini-helium"
MODEL_NEON = "gemini-neon"
MODEL_CARBON = "gemini-carbon"

MODEL_ALIASES: Mapping[str, str] = {
    "gemini-helium": MODEL_HELIUM,
    "gemini-helium-task": MODEL_HELIUM,
    "gemini-8b0ee5cabd04d5ba": MODEL_HELIUM,
    "gemini-hydrogen-task": MODEL_HELIUM,
    "helium": MODEL_HELIUM,
    "gemini-neon": MODEL_NEON,
    "gemini-5fd0a487730c84de": MODEL_NEON,
    "gemini-neon-task": MODEL_NEON,
    "gemini-task": MODEL_NEON,
    "neon": MODEL_NEON,
    "gemini-carbon": MODEL_CARBON,
    "gemini-4bb5948c97f86429": MODEL_CARBON,
    "carbon": MODEL_CARBON,
    "gemini-auto": MODEL_AUTO,
    "auto": MODEL_AUTO,
}

DEFAULT_NODE_HARD_CAPS: Mapping[str, int] = {
    "lamac": 3,
    "win-mac": 2,
    "deemac": 3,
}

DEFAULT_PRIMARY_POOL_CAP = 5
DEFAULT_TOTAL_POOL_CAP = 8
DEFAULT_WINDOW_OP_CAP = 1

TASK_PRIORITY_BASE: Mapping[str, float] = {
    TASK_CONTROL: 1000.0,
    TASK_SESSION_FOLLOWUP: 400.0,
    TASK_USER_NEW: 300.0,
    TASK_SUPERAGENT_SUBTASK: 200.0,
    TASK_BACKGROUND: 100.0,
}

_QUOTA_TIER_RANK: Mapping[str, int] = {
    QUOTA_NORMAL: 0,
    QUOTA_UNKNOWN: 1,
    QUOTA_DEGRADED: 2,
    QUOTA_CRITICAL: 3,
    QUOTA_EXHAUSTED: 4,
}

_SIMPLE_HINTS = (
    "translate", "translation", "summarize", "summary", "format", "rephrase",
    "翻译", "总结", "整理", "润色", "简单问答", "摘要",
)
_COMPLEX_HINTS = (
    "refactor", "architecture", "debug", "root cause", "redesign", "migration",
    "重构", "架构", "调试", "复杂设计", "根因", "排查", "设计方案",
)


@dataclass(frozen=True)
class SchedulerPolicy:
    """Configurable thresholds and hard caps for 0.3 API scheduling."""

    node_hard_caps: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_NODE_HARD_CAPS))
    primary_pool_hard_cap: int = DEFAULT_PRIMARY_POOL_CAP
    total_pool_hard_cap: int = DEFAULT_TOTAL_POOL_CAP
    window_op_hard_cap: int = DEFAULT_WINDOW_OP_CAP

    # Quota percentage thresholds (0..100)
    quota_normal_min_pct: float = 30.0
    quota_degraded_min_pct: float = 10.0

    # Resource degradation thresholds
    mem_degrade_free_pct: float = 20.0
    mem_critical_free_pct: float = 10.0
    cpu_degrade_load_per_core: float = 1.5
    cpu_critical_load_per_core: float = 3.0
    window_slow_ms: float = 2000.0
    window_unresponsive_ms: float = 5000.0
    error_rate_degrade: float = 0.25
    error_rate_pause: float = 0.50
    consecutive_failures_pause: int = 3

    # Queue & aging policy
    max_queue_size: int = 32
    default_max_wait_s: float = 600.0
    aging_interval_s: float = 30.0
    aging_step: float = 25.0
    max_aging_bonus: float = 350.0
    queue_full_retry_after_s: int = 15


def policy_for_profiles(profiles):
    """Capacity follows configured members, even when only a subset responds."""
    caps = {name: row['max_capacity'] for name,row in profiles.items()}
    return SchedulerPolicy(node_hard_caps=caps,
                           primary_pool_hard_cap=sum(caps[k] for k,p in profiles.items() if p['role']==ROLE_PRIMARY),
                           total_pool_hard_cap=sum(caps.values()))


@dataclass(frozen=True)
class QuotaReading:
    """Quota snapshot reported by a single node for its account group."""

    node_id: str
    account_group: str
    five_hour_remaining_pct: Optional[float] = None
    weekly_remaining_pct: Optional[float] = None
    five_hour_reset_at: Optional[float] = None
    weekly_reset_at: Optional[float] = None
    observed_at: float = 0.0
    last_valid_at: Optional[float] = None
    model_quotas: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountGroupQuota:
    """Deduplicated quota view for a single account group."""

    account_group: str
    five_hour_remaining_pct: Optional[float]
    weekly_remaining_pct: Optional[float]
    effective_remaining_pct: Optional[float]
    five_hour_reset_at: Optional[float]
    weekly_reset_at: Optional[float]
    last_valid_at: Optional[float]
    tier: str
    model_quotas: Mapping[str, float] = field(default_factory=dict)
    source_nodes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NodeSnapshot:
    """Point-in-time state of an execution node passed into the scheduler."""

    node_id: str
    account_group: str
    role: str = ROLE_PRIMARY
    max_generation_concurrency: int = 3
    max_window_ops_concurrency: int = 1
    active_generations: int = 0
    active_superagent_generations: int = 0
    active_window_ops: int = 0
    window_ready: bool = True
    window_busy: bool = False
    online: bool = True
    healthy: bool = True
    watchdog_paused: bool = False
    permissions_ready: bool = True
    workspaces: Tuple[str, ...] = ()
    available_models: Tuple[str, ...] = (MODEL_HELIUM, MODEL_NEON, MODEL_CARBON)
    weight: float = 1.0
    cpu_load_per_core: float = 0.0
    cpu_pressure_high: bool = False
    mem_free_pct: float = 50.0
    mem_pressure_high: bool = False
    window_response_ms: float = 100.0
    error_rate: float = 0.0
    consecutive_failures: int = 0
    quota_reading: Optional[QuotaReading] = None

    @property
    def total_active_generations(self) -> int:
        return max(0, self.active_generations) + max(0, self.active_superagent_generations)


@dataclass(frozen=True)
class ScheduleRequest:
    """Normalized scheduling request from an entrypoint."""

    request_id: str
    entry_source: str = ENTRY_API
    entry_node: Optional[str] = None
    task_kind: str = TASK_USER_NEW
    model: str = MODEL_AUTO
    pinned_node: Optional[str] = None
    session_id: Optional[str] = None
    bound_account_group: Optional[str] = None
    session_model: Optional[str] = None
    allow_cross_account_handoff: bool = False
    workspace: Optional[str] = None
    requires_window_op: bool = True
    prompt_hint: str = ""
    attachment_count: int = 0
    context_chars: int = 0
    enqueued_at: float = 0.0
    max_wait_s: Optional[float] = None
    manual_boost: float = 0.0


@dataclass(frozen=True)
class EffectiveCapacity:
    """Effective generation and window capacity for a node after degradation."""

    node_id: str
    hard_limit: int
    effective_limit: int
    used_generations: int
    available_generations: int
    window_available: bool
    degradation_reasons: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NodeEvaluation:
    """Per-node eligibility diagnostic produced during scheduling."""

    node_id: str
    eligible: bool
    reasons: Tuple[str, ...]
    capacity: EffectiveCapacity
    quota_tier: str
    resolved_model: Optional[str] = None
    sort_key: Optional[Tuple[object, ...]] = None


@dataclass(frozen=True)
class ScheduleDecision:
    """Pure scheduling outcome for a single request."""

    action: str
    selected_node: Optional[str] = None
    resolved_model: Optional[str] = None
    http_status: int = 200
    reason: str = "ok"
    retry_after_s: Optional[int] = None
    cross_account_handoff: bool = False
    requires_new_native_task: bool = False
    account_group: Optional[str] = None
    quota_summary: Mapping[str, AccountGroupQuota] = field(default_factory=dict)
    evaluations: Tuple[NodeEvaluation, ...] = ()


@dataclass(frozen=True)
class QueueAdmissionResult:
    """Result of attempting to admit a task into the scheduler queue."""

    accepted: bool
    http_status: int
    reason: str
    retry_after_s: Optional[int] = None
    queue_depth: int = 0


DEFAULT_POLICY = SchedulerPolicy()


def normalize_model_name(model: str) -> str:
    """Normalize known 0.3 / legacy model aliases to canonical names."""
    key = (model or "").strip().lower()
    if not key:
        return MODEL_AUTO
    return MODEL_ALIASES.get(key, key)


def parse_model_target(
    model: str,
    pinned_node: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Split `model@node` and validate consistency with explicit `pinned_node`.

    Raises ValueError("pinned_node_conflict") when both specify different nodes.
    """
    raw = (model or MODEL_AUTO).strip()
    inline_node: Optional[str] = None
    if "@" in raw:
        model_part, node_part = raw.rsplit("@", 1)
        model_part = model_part.strip() or MODEL_AUTO
        node_part = node_part.strip()
        if not node_part:
            raise ValueError("empty_pinned_node")
        inline_node = node_part
    else:
        model_part = raw

    explicit_node = pinned_node.strip() if isinstance(pinned_node, str) and pinned_node.strip() else None
    if inline_node and explicit_node and inline_node != explicit_node:
        raise ValueError("pinned_node_conflict")
    return normalize_model_name(model_part), (inline_node or explicit_node)


def classify_quota_tier(
    remaining_pct: Optional[float],
    policy: SchedulerPolicy = DEFAULT_POLICY,
) -> str:
    """Classify remaining quota percentage into scheduling tier."""
    if remaining_pct is None:
        return QUOTA_UNKNOWN
    if remaining_pct <= 0.0:
        return QUOTA_EXHAUSTED
    if remaining_pct < policy.quota_degraded_min_pct:
        return QUOTA_CRITICAL
    if remaining_pct < policy.quota_normal_min_pct:
        return QUOTA_DEGRADED
    return QUOTA_NORMAL


def _pick_dedup_value(
    candidates: Sequence[Tuple[float, float, Optional[float]]],
) -> Tuple[Optional[float], Optional[float]]:
    """Pick freshest valid (observed_at, pct, reset_at); tie-break conservatively by min pct."""
    if not candidates:
        return None, None
    max_obs = max(obs for obs, _, _ in candidates)
    freshest = [(pct, reset) for obs, pct, reset in candidates if obs == max_obs]
    freshest.sort(key=lambda item: (item[0], item[1] if item[1] is not None else float("inf")))
    return freshest[0][0], freshest[0][1]


def aggregate_account_quotas(
    nodes: Sequence[NodeSnapshot],
    policy: SchedulerPolicy = DEFAULT_POLICY,
) -> Dict[str, AccountGroupQuota]:
    """Deduplicate quota readings per account group so shared accounts never double-count."""
    by_group: Dict[str, List[NodeSnapshot]] = {}
    for node in nodes:
        by_group.setdefault(node.account_group, []).append(node)

    summary: Dict[str, AccountGroupQuota] = {}
    for group, group_nodes in sorted(by_group.items()):
        five_h_candidates: List[Tuple[float, float, Optional[float]]] = []
        weekly_candidates: List[Tuple[float, float, Optional[float]]] = []
        model_candidates: Dict[str, List[Tuple[float, float]]] = {}
        valid_timestamps: List[float] = []
        source_nodes: List[str] = []

        for node in group_nodes:
            source_nodes.append(node.node_id)
            reading = node.quota_reading
            if reading is None or reading.account_group != group:
                continue
            if reading.last_valid_at is not None:
                valid_timestamps.append(reading.last_valid_at)
            has_valid = False
            if reading.five_hour_remaining_pct is not None:
                five_h_candidates.append(
                    (reading.observed_at, reading.five_hour_remaining_pct, reading.five_hour_reset_at)
                )
                has_valid = True
            if reading.weekly_remaining_pct is not None:
                weekly_candidates.append(
                    (reading.observed_at, reading.weekly_remaining_pct, reading.weekly_reset_at)
                )
                has_valid = True
            for raw_model, pct in reading.model_quotas.items():
                if pct is not None:
                    norm_model = normalize_model_name(raw_model)
                    model_candidates.setdefault(norm_model, []).append((reading.observed_at, pct))
                    has_valid = True
            if has_valid and reading.observed_at > 0.0:
                valid_timestamps.append(reading.observed_at)

        five_h_pct, five_h_reset = _pick_dedup_value(five_h_candidates)
        weekly_pct, weekly_reset = _pick_dedup_value(weekly_candidates)

        present = [v for v in (five_h_pct, weekly_pct) if v is not None]
        effective_pct = min(present) if present else None

        dedup_models: Dict[str, float] = {}
        for model_name, entries in sorted(model_candidates.items()):
            max_obs = max(obs for obs, _ in entries)
            dedup_models[model_name] = min(pct for obs, pct in entries if obs == max_obs)

        last_valid_at = max(valid_timestamps) if valid_timestamps else None
        summary[group] = AccountGroupQuota(
            account_group=group,
            five_hour_remaining_pct=five_h_pct,
            weekly_remaining_pct=weekly_pct,
            effective_remaining_pct=effective_pct,
            five_hour_reset_at=five_h_reset,
            weekly_reset_at=weekly_reset,
            last_valid_at=last_valid_at,
            tier=classify_quota_tier(effective_pct, policy),
            model_quotas=dedup_models,
            source_nodes=tuple(sorted(source_nodes)),
        )
    return summary


def compute_effective_capacity(
    node: NodeSnapshot,
    policy: SchedulerPolicy = DEFAULT_POLICY,
) -> EffectiveCapacity:
    """Compute node generation & window capacity after hard caps and pressure degradation."""
    configured = max(0, int(node.max_generation_concurrency))
    hard_cap = policy.node_hard_caps.get(node.node_id, configured)
    hard_limit = min(configured, max(0, int(hard_cap)))

    reasons: List[str] = []
    hard_stop = False

    if not node.online:
        hard_stop = True
        reasons.append("offline")
    if not node.healthy:
        hard_stop = True
        reasons.append("unhealthy")
    if node.watchdog_paused:
        hard_stop = True
        reasons.append("watchdog_paused")
    if node.consecutive_failures >= policy.consecutive_failures_pause:
        hard_stop = True
        reasons.append("consecutive_failures")
    if node.error_rate >= policy.error_rate_pause:
        hard_stop = True
        reasons.append("high_error_rate")
    if node.mem_free_pct < policy.mem_critical_free_pct:
        hard_stop = True
        reasons.append("memory_critical")
    if node.cpu_load_per_core >= policy.cpu_critical_load_per_core:
        hard_stop = True
        reasons.append("cpu_critical")
    if node.window_response_ms >= policy.window_unresponsive_ms:
        hard_stop = True
        reasons.append("window_unresponsive")

    if hard_stop or hard_limit == 0:
        effective_limit = 0
    else:
        reduction = 0
        if node.mem_pressure_high or node.mem_free_pct < policy.mem_degrade_free_pct:
            reduction += 1
            reasons.append("memory_pressure")
        if node.cpu_pressure_high or node.cpu_load_per_core >= policy.cpu_degrade_load_per_core:
            reduction += 1
            reasons.append("cpu_pressure")
        if node.window_response_ms >= policy.window_slow_ms:
            reduction += 1
            reasons.append("window_slow")
        if node.error_rate >= policy.error_rate_degrade:
            reduction += 1
            reasons.append("elevated_error_rate")
        effective_limit = max(1, hard_limit - reduction)

    used = node.total_active_generations
    available = max(0, effective_limit - used)

    window_cap = min(max(0, int(node.max_window_ops_concurrency)), policy.window_op_hard_cap)
    window_available = (
        node.online
        and node.healthy
        and not node.watchdog_paused
        and node.window_ready
        and not node.window_busy
        and node.active_window_ops < window_cap
    )

    return EffectiveCapacity(
        node_id=node.node_id,
        hard_limit=hard_limit,
        effective_limit=effective_limit,
        used_generations=used,
        available_generations=available,
        window_available=window_available,
        degradation_reasons=tuple(reasons),
    )


def select_auto_model(
    requested_model: str,
    available_models: Sequence[str],
    *,
    session_model: Optional[str] = None,
    prompt_hint: str = "",
    attachment_count: int = 0,
    context_chars: int = 0,
) -> Tuple[Optional[str], str]:
    """Resolve `gemini-auto` or validate an explicit model without replacing explicit choices."""
    normalized_available = [normalize_model_name(m) for m in available_models]
    avail_set = set(normalized_available)
    canonical = normalize_model_name(requested_model)

    if canonical != MODEL_AUTO:
        if canonical in avail_set:
            return canonical, "explicit_model"
        return None, "model_unavailable"

    if session_model:
        sticky = normalize_model_name(session_model)
        if sticky != MODEL_AUTO and sticky in avail_set:
            return sticky, "session_model_sticky"

    hint_lower = (prompt_hint or "").lower()
    if (
        context_chars >= 40000
        or attachment_count >= 3
        or any(token in hint_lower for token in _COMPLEX_HINTS)
    ):
        order = (MODEL_CARBON, MODEL_NEON, MODEL_HELIUM)
        reason = "auto_complex"
    elif (
        context_chars <= 2000
        and attachment_count == 0
        and any(token in hint_lower for token in _SIMPLE_HINTS)
    ):
        order = (MODEL_HELIUM, MODEL_NEON, MODEL_CARBON)
        reason = "auto_simple"
    else:
        order = (MODEL_NEON, MODEL_CARBON, MODEL_HELIUM)
        reason = "auto_default"

    for candidate in order:
        if candidate in avail_set:
            return candidate, reason
    return None, "no_model_available"


def effective_priority_score(
    request: ScheduleRequest,
    now: float,
    policy: SchedulerPolicy = DEFAULT_POLICY,
) -> float:
    """Compute aged priority score. Control tasks always outrank non-control tasks."""
    base = TASK_PRIORITY_BASE.get(request.task_kind, TASK_PRIORITY_BASE[TASK_BACKGROUND])
    if request.task_kind == TASK_CONTROL:
        return base + max(0.0, request.manual_boost)

    wait_s = max(0.0, now - request.enqueued_at)
    if policy.aging_interval_s > 0.0:
        aging = min(policy.max_aging_bonus, (wait_s / policy.aging_interval_s) * policy.aging_step)
    else:
        aging = 0.0
    ceiling = TASK_PRIORITY_BASE[TASK_CONTROL] - 1.0
    return min(ceiling, base + aging + request.manual_boost)


def _quota_tier_for_node(
    node: NodeSnapshot,
    resolved_model: Optional[str],
    quota_summary: Mapping[str, AccountGroupQuota],
    policy: SchedulerPolicy,
) -> str:
    group_quota = quota_summary.get(node.account_group)
    if group_quota is None:
        return QUOTA_UNKNOWN
    pct = group_quota.effective_remaining_pct
    if resolved_model and resolved_model in group_quota.model_quotas:
        model_pct = group_quota.model_quotas[resolved_model]
        pct = model_pct if pct is None else min(pct, model_pct)
    return classify_quota_tier(pct, policy)


def _evaluate_node(
    request: ScheduleRequest,
    node: NodeSnapshot,
    requested_model: str,
    quota_summary: Mapping[str, AccountGroupQuota],
    *,
    primary_pool_active: int,
    total_pool_active: int,
    policy: SchedulerPolicy,
) -> NodeEvaluation:
    capacity = compute_effective_capacity(node, policy)
    reasons: List[str] = []

    if not node.online:
        reasons.append("node_offline")
    elif not node.healthy:
        reasons.append("node_unhealthy")
    elif node.watchdog_paused:
        reasons.append("watchdog_paused")

    if not node.permissions_ready:
        reasons.append("permissions_not_ready")

    if request.workspace and node.workspaces and request.workspace not in node.workspaces:
        reasons.append("workspace_unavailable")

    is_cross_account = (
        request.bound_account_group is not None
        and node.account_group != request.bound_account_group
    )
    if is_cross_account and not request.allow_cross_account_handoff:
        reasons.append("cross_account_forbidden")

    resolved_model, model_reason = select_auto_model(
        requested_model,
        node.available_models,
        session_model=request.session_model,
        prompt_hint=request.prompt_hint,
        attachment_count=request.attachment_count,
        context_chars=request.context_chars,
    )
    if resolved_model is None:
        reasons.append(model_reason)

    quota_tier = _quota_tier_for_node(node, resolved_model, quota_summary, policy)
    is_existing_task_op = request.task_kind in (TASK_CONTROL, TASK_SESSION_FOLLOWUP)
    if quota_tier == QUOTA_EXHAUSTED and request.task_kind != TASK_CONTROL:
        reasons.append("quota_exhausted")
    elif quota_tier == QUOTA_CRITICAL and not is_existing_task_op:
        reasons.append("quota_critical_new_task_blocked")

    consumes_gen_slot = request.task_kind != TASK_CONTROL
    if consumes_gen_slot:
        if total_pool_active >= policy.total_pool_hard_cap:
            reasons.append("total_pool_cap_reached")
        if node.role == ROLE_PRIMARY and primary_pool_active >= policy.primary_pool_hard_cap:
            reasons.append("primary_pool_cap_reached")
        if capacity.available_generations <= 0:
            reasons.append("node_generation_full")

    if request.requires_window_op and not capacity.window_available:
        reasons.append("window_busy")

    eligible = len(reasons) == 0
    sort_key: Optional[Tuple[object, ...]] = None
    if eligible:
        role_rank = 0 if node.role == ROLE_PRIMARY else 1
        cross_rank = 1 if is_cross_account else 0
        quota_rank = _QUOTA_TIER_RANK.get(quota_tier, 99)
        degraded_rank = len(capacity.degradation_reasons)
        sort_key = (
            role_rank,
            cross_rank,
            quota_rank,
            degraded_rank,
            -float(node.weight),
            -capacity.available_generations,
            node.error_rate,
            node.window_response_ms,
            node.node_id,
        )

    return NodeEvaluation(
        node_id=node.node_id,
        eligible=eligible,
        reasons=tuple(reasons),
        capacity=capacity,
        quota_tier=quota_tier,
        resolved_model=resolved_model,
        sort_key=sort_key,
    )


def _retry_after_from_quotas(
    quota_summary: Mapping[str, AccountGroupQuota],
    groups: Iterable[str],
    now: float,
) -> Optional[int]:
    resets: List[float] = []
    for g in groups:
        q = quota_summary.get(g)
        if q is None:
            continue
        for ts in (q.five_hour_reset_at, q.weekly_reset_at):
            if ts is not None and ts > now:
                resets.append(ts - now)
    if not resets:
        return None
    return max(1, int(min(resets)))


def schedule_request(
    request: ScheduleRequest,
    nodes: Sequence[NodeSnapshot],
    *,
    now: float = 0.0,
    policy: SchedulerPolicy = DEFAULT_POLICY,
    queue_depth: int = 0,
) -> ScheduleDecision:
    """Pure scheduling decision for a single request against current cluster state."""
    quota_summary = aggregate_account_quotas(nodes, policy)

    if request.entry_source != ENTRY_API:
        return ScheduleDecision(
            action=ACTION_BYPASS,
            http_status=200,
            reason="legacy_entrypoint_excluded",
            quota_summary=quota_summary,
        )

    if request.task_kind not in VALID_TASK_KINDS:
        return ScheduleDecision(
            action=ACTION_REJECT,
            http_status=400,
            reason="invalid_task_kind",
            quota_summary=quota_summary,
        )

    try:
        requested_model, effective_pin = parse_model_target(request.model, request.pinned_node)
    except ValueError as exc:
        return ScheduleDecision(
            action=ACTION_REJECT,
            http_status=400,
            reason=str(exc),
            quota_summary=quota_summary,
        )

    primary_pool_active = sum(n.total_active_generations for n in nodes if n.role == ROLE_PRIMARY)
    total_pool_active = sum(n.total_active_generations for n in nodes)

    # Strict explicit pinned-node path (ADR 0011)
    if effective_pin is not None:
        pinned_matches = [n for n in nodes if n.node_id == effective_pin]
        if not pinned_matches:
            return ScheduleDecision(
                action=ACTION_REJECT,
                http_status=400,
                reason="pinned_node_unknown",
                quota_summary=quota_summary,
            )
        target = pinned_matches[0]
        ev = _evaluate_node(
            request,
            target,
            requested_model,
            quota_summary,
            primary_pool_active=primary_pool_active,
            total_pool_active=total_pool_active,
            policy=policy,
        )
        if ev.eligible:
            cross = (
                request.bound_account_group is not None
                and target.account_group != request.bound_account_group
            )
            return ScheduleDecision(
                action=ACTION_DISPATCH,
                selected_node=target.node_id,
                resolved_model=ev.resolved_model,
                http_status=200,
                reason="pinned_node_dispatched",
                cross_account_handoff=cross,
                requires_new_native_task=cross,
                account_group=target.account_group,
                quota_summary=quota_summary,
                evaluations=(ev,),
            )

        if "cross_account_forbidden" in ev.reasons:
            return ScheduleDecision(
                action=ACTION_REJECT,
                http_status=403,
                reason="cross_account_forbidden",
                account_group=target.account_group,
                quota_summary=quota_summary,
                evaluations=(ev,),
            )
        if "model_unavailable" in ev.reasons or "workspace_unavailable" in ev.reasons:
            return ScheduleDecision(
                action=ACTION_REJECT,
                http_status=400,
                reason=ev.reasons[0],
                account_group=target.account_group,
                quota_summary=quota_summary,
                evaluations=(ev,),
            )

        transient_busy = any(
            r in ev.reasons
            for r in ("node_generation_full", "window_busy", "primary_pool_cap_reached", "total_pool_cap_reached")
        )
        hard_down = any(
            r in ev.reasons
            for r in ("node_offline", "node_unhealthy", "watchdog_paused", "permissions_not_ready")
        )
        if transient_busy and not hard_down and "quota_exhausted" not in ev.reasons:
            if request.task_kind != TASK_CONTROL and queue_depth >= policy.max_queue_size:
                return ScheduleDecision(
                    action=ACTION_REJECT,
                    http_status=429,
                    reason="queue_full",
                    retry_after_s=policy.queue_full_retry_after_s,
                    account_group=target.account_group,
                    quota_summary=quota_summary,
                    evaluations=(ev,),
                )
            return ScheduleDecision(
                action=ACTION_QUEUE,
                http_status=202,
                reason="pinned_node_busy",
                account_group=target.account_group,
                quota_summary=quota_summary,
                evaluations=(ev,),
            )

        retry_after = (
            _retry_after_from_quotas(quota_summary, (target.account_group,), now)
            if any(r in ev.reasons for r in ("quota_exhausted", "quota_critical_new_task_blocked"))
            else None
        )
        return ScheduleDecision(
            action=ACTION_WAIT,
            http_status=503,
            reason="pinned_" + ev.reasons[0],
            retry_after_s=retry_after,
            account_group=target.account_group,
            quota_summary=quota_summary,
            evaluations=(ev,),
        )

    # Automatic placement: primary nodes first, standby only when all primary nodes are ineligible
    primary_nodes = [n for n in nodes if n.role == ROLE_PRIMARY]
    standby_nodes = [n for n in nodes if n.role == ROLE_STANDBY]

    primary_evals = [
        _evaluate_node(
            request,
            n,
            requested_model,
            quota_summary,
            primary_pool_active=primary_pool_active,
            total_pool_active=total_pool_active,
            policy=policy,
        )
        for n in primary_nodes
    ]
    eligible_primary = [e for e in primary_evals if e.eligible]
    if eligible_primary:
        eligible_primary.sort(key=lambda e: e.sort_key)  # type: ignore[arg-type]
        winner = eligible_primary[0]
        winner_node = next(n for n in primary_nodes if n.node_id == winner.node_id)
        cross = (
            request.bound_account_group is not None
            and winner_node.account_group != request.bound_account_group
        )
        return ScheduleDecision(
            action=ACTION_DISPATCH,
            selected_node=winner.node_id,
            resolved_model=winner.resolved_model,
            http_status=200,
            reason="primary_dispatched",
            cross_account_handoff=cross,
            requires_new_native_task=cross,
            account_group=winner_node.account_group,
            quota_summary=quota_summary,
            evaluations=tuple(primary_evals),
        )

    standby_evals = [
        _evaluate_node(
            request,
            n,
            requested_model,
            quota_summary,
            primary_pool_active=primary_pool_active,
            total_pool_active=total_pool_active,
            policy=policy,
        )
        for n in standby_nodes
    ]
    all_evals = tuple(primary_evals + standby_evals)
    eligible_standby = [e for e in standby_evals if e.eligible]
    if eligible_standby:
        eligible_standby.sort(key=lambda e: e.sort_key)  # type: ignore[arg-type]
        winner = eligible_standby[0]
        winner_node = next(n for n in standby_nodes if n.node_id == winner.node_id)
        cross = (
            request.bound_account_group is not None
            and winner_node.account_group != request.bound_account_group
        )
        return ScheduleDecision(
            action=ACTION_DISPATCH,
            selected_node=winner.node_id,
            resolved_model=winner.resolved_model,
            http_status=200,
            reason="standby_dispatched",
            cross_account_handoff=cross,
            requires_new_native_task=cross,
            account_group=winner_node.account_group,
            quota_summary=quota_summary,
            evaluations=all_evals,
        )

    # No eligible node: distinguish cross-account-only rejection, 429 queue full, queue, or wait
    if all_evals and all("cross_account_forbidden" in e.reasons for e in all_evals):
        return ScheduleDecision(
            action=ACTION_REJECT,
            http_status=403,
            reason="cross_account_forbidden",
            quota_summary=quota_summary,
            evaluations=all_evals,
        )

    relevant_evals = [e for e in all_evals if "cross_account_forbidden" not in e.reasons]
    any_busy = any(
        any(
            r in e.reasons
            for r in ("node_generation_full", "window_busy", "primary_pool_cap_reached", "total_pool_cap_reached")
        )
        and not any(r in e.reasons for r in ("node_offline", "node_unhealthy", "watchdog_paused"))
        for e in relevant_evals
    )
    if any_busy:
        if request.task_kind != TASK_CONTROL and queue_depth >= policy.max_queue_size:
            return ScheduleDecision(
                action=ACTION_REJECT,
                http_status=429,
                reason="queue_full",
                retry_after_s=policy.queue_full_retry_after_s,
                quota_summary=quota_summary,
                evaluations=all_evals,
            )
        return ScheduleDecision(
            action=ACTION_QUEUE,
            http_status=202,
            reason="all_nodes_busy",
            quota_summary=quota_summary,
            evaluations=all_evals,
        )

    node_by_id = {n.node_id: n for n in nodes}
    quota_blocked_groups = {
        node_by_id[e.node_id].account_group
        for e in relevant_evals
        if any(r in e.reasons for r in ("quota_exhausted", "quota_critical_new_task_blocked"))
        and e.node_id in node_by_id
    }
    any_quota_exhausted = any("quota_exhausted" in e.reasons for e in relevant_evals)
    retry_after = (
        _retry_after_from_quotas(quota_summary, quota_blocked_groups, now)
        if quota_blocked_groups
        else None
    )
    fallback_reason = (
        "quota_exhausted"
        if any_quota_exhausted
        else ("quota_critical_new_task_blocked" if quota_blocked_groups else "no_eligible_node")
    )
    return ScheduleDecision(
        action=ACTION_WAIT,
        http_status=503,
        reason=fallback_reason,
        retry_after_s=retry_after,
        quota_summary=quota_summary,
        evaluations=all_evals,
    )


def _apply_virtual_dispatch(
    nodes: Sequence[NodeSnapshot],
    request: ScheduleRequest,
    decision: ScheduleDecision,
) -> List[NodeSnapshot]:
    """Return updated node snapshots reflecting one virtual dispatch."""
    updated: List[NodeSnapshot] = []
    for node in nodes:
        if node.node_id != decision.selected_node:
            updated.append(node)
            continue
        add_gen = 0 if request.task_kind == TASK_CONTROL else 1
        add_super = add_gen if request.task_kind == TASK_SUPERAGENT_SUBTASK else 0
        add_reg = add_gen - add_super
        add_win = 1 if request.requires_window_op else 0
        updated.append(
            replace(
                node,
                active_generations=node.active_generations + add_reg,
                active_superagent_generations=node.active_superagent_generations + add_super,
                active_window_ops=node.active_window_ops + add_win,
                window_busy=True if add_win else node.window_busy,
            )
        )
    return updated


def plan_queue_dispatch(
    queued_requests: Sequence[ScheduleRequest],
    nodes: Sequence[NodeSnapshot],
    *,
    now: float,
    policy: SchedulerPolicy = DEFAULT_POLICY,
) -> List[Tuple[ScheduleRequest, ScheduleDecision]]:
    """Pure batch planner: rank queued requests with aging and simulate capacity-safe dispatches."""
    ordered = sorted(
        queued_requests,
        key=lambda req: (
            -effective_priority_score(req, now, policy),
            req.enqueued_at,
            req.request_id,
        ),
    )
    working_nodes: List[NodeSnapshot] = list(nodes)
    plan: List[Tuple[ScheduleRequest, ScheduleDecision]] = []
    for req in ordered:
        decision = schedule_request(
            req,
            working_nodes,
            now=now,
            policy=policy,
            queue_depth=len(ordered),
        )
        plan.append((req, decision))
        if decision.action == ACTION_DISPATCH and decision.selected_node is not None:
            working_nodes = _apply_virtual_dispatch(working_nodes, req, decision)
    return plan


class TaskQueue:
    """In-memory deterministic priority queue with aging, cancel, reorder, timeout, and 429 guard."""

    def __init__(self, policy: SchedulerPolicy = DEFAULT_POLICY) -> None:
        self.policy = policy
        self._items: Dict[str, ScheduleRequest] = {}
        self._manual_order: Dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._items)

    def enqueue(self, request: ScheduleRequest, now: float) -> QueueAdmissionResult:
        if request.entry_source != ENTRY_API:
            return QueueAdmissionResult(
                accepted=False,
                http_status=400,
                reason="legacy_entrypoint_excluded",
                queue_depth=len(self._items),
            )
        if request.request_id in self._items:
            return QueueAdmissionResult(
                accepted=True,
                http_status=202,
                reason="already_queued",
                queue_depth=len(self._items),
            )
        non_control_count = sum(
            1 for r in self._items.values() if r.task_kind != TASK_CONTROL
        )
        if request.task_kind != TASK_CONTROL and non_control_count >= self.policy.max_queue_size:
            return QueueAdmissionResult(
                accepted=False,
                http_status=429,
                reason="queue_full",
                retry_after_s=self.policy.queue_full_retry_after_s,
                queue_depth=len(self._items),
            )
        enqueued_at = request.enqueued_at if request.enqueued_at > 0.0 else now
        stored = replace(request, enqueued_at=enqueued_at)
        self._items[request.request_id] = stored
        return QueueAdmissionResult(
            accepted=True,
            http_status=202,
            reason="queued",
            queue_depth=len(self._items),
        )

    def cancel(self, request_id: str) -> bool:
        self._manual_order.pop(request_id, None)
        return self._items.pop(request_id, None) is not None

    def expire_timed_out(self, now: float) -> List[ScheduleRequest]:
        expired: List[ScheduleRequest] = []
        for req_id, req in list(self._items.items()):
            limit = req.max_wait_s if req.max_wait_s is not None else self.policy.default_max_wait_s
            if limit >= 0.0 and (now - req.enqueued_at) > limit:
                expired.append(self._items.pop(req_id))
                self._manual_order.pop(req_id, None)
        return expired

    def ordered_requests(self, now: float) -> List[ScheduleRequest]:
        def sort_key(req: ScheduleRequest) -> Tuple[object, ...]:
            is_control = 0 if req.task_kind == TASK_CONTROL else 1
            manual = self._manual_order.get(req.request_id)
            has_manual = 0 if manual is not None else 1
            manual_rank = manual if manual is not None else 0
            score = effective_priority_score(req, now, self.policy)
            return (is_control, has_manual, manual_rank, -score, req.enqueued_at, req.request_id)

        return sorted(self._items.values(), key=sort_key)

    def reorder(self, request_id: str, new_index: int, now: float) -> bool:
        """Move a queued non-control task to `new_index` among non-control tasks."""
        if request_id not in self._items:
            return False
        ordered = self.ordered_requests(now)
        target = self._items[request_id]
        same_bucket = [
            r for r in ordered
            if (r.task_kind == TASK_CONTROL) == (target.task_kind == TASK_CONTROL)
            and r.request_id != request_id
        ]
        clamped = max(0, min(new_index, len(same_bucket)))
        same_bucket.insert(clamped, target)
        for idx, req in enumerate(same_bucket):
            self._manual_order[req.request_id] = idx
        return True

    def view(self, now: float) -> List[Dict[str, object]]:
        rows: List[Dict[str, object]] = []
        for position, req in enumerate(self.ordered_requests(now)):
            limit = req.max_wait_s if req.max_wait_s is not None else self.policy.default_max_wait_s
            rows.append({
                "position": position,
                "request_id": req.request_id,
                "task_kind": req.task_kind,
                "model": req.model,
                "pinned_node": req.pinned_node,
                "wait_s": round(max(0.0, now - req.enqueued_at), 3),
                "max_wait_s": limit,
                "effective_priority": round(effective_priority_score(req, now, self.policy), 3),
            })
        return rows

    def dispatch_ready(
        self,
        nodes: Sequence[NodeSnapshot],
        now: float,
    ) -> List[Tuple[ScheduleRequest, ScheduleDecision]]:
        """Plan and pop all queued requests that can currently dispatch."""
        ordered = self.ordered_requests(now)
        working_nodes: List[NodeSnapshot] = list(nodes)
        dispatched: List[Tuple[ScheduleRequest, ScheduleDecision]] = []
        for req in ordered:
            decision = schedule_request(
                req,
                working_nodes,
                now=now,
                policy=self.policy,
                queue_depth=len(self._items),
            )
            if decision.action == ACTION_DISPATCH and decision.selected_node is not None:
                self._items.pop(req.request_id, None)
                self._manual_order.pop(req.request_id, None)
                working_nodes = _apply_virtual_dispatch(working_nodes, req, decision)
                dispatched.append((req, decision))
        return dispatched
