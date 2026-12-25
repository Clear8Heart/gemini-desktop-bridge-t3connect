import sys
import unittest
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import api_scheduler as sched


def make_default_cluster(
    *,
    lamac_active: int = 0,
    lamac_superagent: int = 0,
    lamac_win_busy: bool = False,
    lamac_online: bool = True,
    lamac_mem_free: float = 55.0,
    winmac_active: int = 0,
    winmac_superagent: int = 0,
    winmac_win_busy: bool = False,
    winmac_online: bool = True,
    winmac_mem_free: float = 55.0,
    deemac_active: int = 0,
    deemac_win_busy: bool = False,
    deemac_online: bool = True,
    quota_a_pct: float = 80.0,
    quota_b_pct: float = 90.0,
):
    return [
        sched.NodeSnapshot(
            node_id="lamac",
            account_group="A",
            role=sched.ROLE_PRIMARY,
            max_generation_concurrency=3,
            max_window_ops_concurrency=1,
            active_generations=lamac_active,
            active_superagent_generations=lamac_superagent,
            window_busy=lamac_win_busy,
            online=lamac_online,
            mem_free_pct=lamac_mem_free,
            weight=1.2,
            quota_reading=sched.QuotaReading(
                node_id="lamac",
                account_group="A",
                five_hour_remaining_pct=quota_a_pct,
                weekly_remaining_pct=quota_a_pct,
                five_hour_reset_at=2000.0,
                observed_at=1000.0,
            ),
        ),
        sched.NodeSnapshot(
            node_id="win-mac",
            account_group="A",
            role=sched.ROLE_PRIMARY,
            max_generation_concurrency=2,
            max_window_ops_concurrency=1,
            active_generations=winmac_active,
            active_superagent_generations=winmac_superagent,
            window_busy=winmac_win_busy,
            online=winmac_online,
            mem_free_pct=winmac_mem_free,
            weight=1.0,
            quota_reading=sched.QuotaReading(
                node_id="win-mac",
                account_group="A",
                five_hour_remaining_pct=quota_a_pct,
                weekly_remaining_pct=quota_a_pct,
                five_hour_reset_at=2000.0,
                observed_at=1000.0,
            ),
        ),
        sched.NodeSnapshot(
            node_id="deemac",
            account_group="B",
            role=sched.ROLE_STANDBY,
            max_generation_concurrency=3,
            max_window_ops_concurrency=1,
            active_generations=deemac_active,
            window_busy=deemac_win_busy,
            online=deemac_online,
            weight=1.0,
            quota_reading=sched.QuotaReading(
                node_id="deemac",
                account_group="B",
                five_hour_remaining_pct=quota_b_pct,
                weekly_remaining_pct=quota_b_pct,
                five_hour_reset_at=3000.0,
                observed_at=1000.0,
            ),
        ),
    ]


class ApiSchedulerTests(unittest.TestCase):
    def test_only_api_entrypoint_uses_dynamic_placement(self):
        nodes = make_default_cluster()
        acp_req = sched.ScheduleRequest(request_id="acp-1", entry_source=sched.ENTRY_ACP)
        dec = sched.schedule_request(acp_req, nodes, now=1000.0)
        self.assertEqual(dec.action, sched.ACTION_BYPASS)
        self.assertEqual(dec.reason, "legacy_entrypoint_excluded")
        self.assertIsNone(dec.selected_node)

        # Entry node can differ from execution node for API requests
        api_req = sched.ScheduleRequest(
            request_id="api-1",
            entry_source=sched.ENTRY_API,
            entry_node="deemac",
            model="gemini-neon",
        )
        dec_api = sched.schedule_request(api_req, nodes, now=1000.0)
        self.assertEqual(dec_api.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec_api.selected_node, "lamac")

    def test_account_group_quota_deduplication_and_unknown_tracking(self):
        nodes = [
            sched.NodeSnapshot(
                node_id="lamac",
                account_group="A",
                role=sched.ROLE_PRIMARY,
                quota_reading=sched.QuotaReading(
                    node_id="lamac",
                    account_group="A",
                    five_hour_remaining_pct=60.0,
                    weekly_remaining_pct=70.0,
                    observed_at=1000.0,
                ),
            ),
            sched.NodeSnapshot(
                node_id="win-mac",
                account_group="A",
                role=sched.ROLE_PRIMARY,
                quota_reading=sched.QuotaReading(
                    node_id="win-mac",
                    account_group="A",
                    five_hour_remaining_pct=60.0,
                    weekly_remaining_pct=70.0,
                    observed_at=1000.0,
                ),
            ),
            sched.NodeSnapshot(
                node_id="deemac",
                account_group="B",
                role=sched.ROLE_STANDBY,
                quota_reading=sched.QuotaReading(
                    node_id="deemac",
                    account_group="B",
                    five_hour_remaining_pct=None,
                    weekly_remaining_pct=None,
                    observed_at=1000.0,
                    last_valid_at=850.0,
                ),
            ),
        ]
        summary = sched.aggregate_account_quotas(nodes)
        # Same account reported by two nodes must NOT double to 120%
        self.assertEqual(summary["A"].five_hour_remaining_pct, 60.0)
        self.assertEqual(summary["A"].weekly_remaining_pct, 70.0)
        self.assertEqual(summary["A"].effective_remaining_pct, 60.0)
        self.assertEqual(summary["A"].tier, sched.QUOTA_NORMAL)
        self.assertEqual(summary["A"].model_quotas, {})

        # Unreadable quota shows unknown and preserves last_valid_at
        self.assertEqual(summary["B"].tier, sched.QUOTA_UNKNOWN)
        self.assertIsNone(summary["B"].effective_remaining_pct)
        self.assertEqual(summary["B"].last_valid_at, 850.0)

    def test_quota_thresholds_critical_and_exhausted(self):
        nodes = make_default_cluster(quota_a_pct=8.0, quota_b_pct=0.0)
        new_req = sched.ScheduleRequest(
            request_id="new-1",
            task_kind=sched.TASK_USER_NEW,
            model="gemini-neon",
        )
        # Group A (<10%) blocks new tasks (resets in 1000s); Group B (0%) is exhausted (resets in 2000s)
        dec_new = sched.schedule_request(new_req, nodes, now=1000.0)
        self.assertEqual(dec_new.action, sched.ACTION_WAIT)
        self.assertEqual(dec_new.retry_after_s, 1000)

        # Degraded quota (10-30%) is deprioritized behind normal (>=30%) when both are eligible
        degraded_nodes = [
            sched.NodeSnapshot(
                node_id="lamac",
                account_group="A",
                role=sched.ROLE_PRIMARY,
                weight=2.0,
                quota_reading=sched.QuotaReading(
                    node_id="lamac",
                    account_group="A",
                    five_hour_remaining_pct=20.0,
                    observed_at=1000.0,
                ),
            ),
            sched.NodeSnapshot(
                node_id="win-mac",
                account_group="C",
                role=sched.ROLE_PRIMARY,
                weight=1.0,
                quota_reading=sched.QuotaReading(
                    node_id="win-mac",
                    account_group="C",
                    five_hour_remaining_pct=80.0,
                    observed_at=1000.0,
                ),
            ),
        ]
        dec_deg = sched.schedule_request(new_req, degraded_nodes, now=1000.0)
        self.assertEqual(dec_deg.selected_node, "win-mac")

        # Existing session follow-up is still allowed on Group A (<10%)
        followup = sched.ScheduleRequest(
            request_id="follow-1",
            task_kind=sched.TASK_SESSION_FOLLOWUP,
            session_id="sess-1",
            bound_account_group="A",
            model="gemini-neon",
        )
        dec_follow = sched.schedule_request(followup, nodes, now=1000.0)
        self.assertEqual(dec_follow.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec_follow.selected_node, "lamac")

    def test_primary_3_plus_2_and_standby_3_hard_caps_and_superagent_accounting(self):
        # Primary has room -> must never use standby deemac
        nodes = make_default_cluster(lamac_active=2, lamac_superagent=1, winmac_active=1)
        req = sched.ScheduleRequest(request_id="r1", model="gemini-neon")
        dec = sched.schedule_request(req, nodes, now=1000.0)
        self.assertEqual(dec.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec.selected_node, "win-mac")

        # Primary full (lamac 2+1=3, win-mac 1+1=2 -> 5/5) -> spills to standby deemac
        nodes_full_primary = make_default_cluster(
            lamac_active=2,
            lamac_superagent=1,
            winmac_active=1,
            winmac_superagent=1,
            deemac_active=2,
        )
        dec_spill = sched.schedule_request(req, nodes_full_primary, now=1000.0)
        self.assertEqual(dec_spill.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec_spill.selected_node, "deemac")
        self.assertFalse(dec_spill.cross_account_handoff)

        # All 8 slots full (3+2+3=8) -> queues
        nodes_all_full = make_default_cluster(
            lamac_active=3,
            winmac_active=2,
            deemac_active=3,
        )
        dec_q = sched.schedule_request(req, nodes_all_full, now=1000.0)
        self.assertEqual(dec_q.action, sched.ACTION_QUEUE)
        self.assertEqual(dec_q.http_status, 202)

        # Even if node snapshot advertises 10, hard cap clamps lamac to 3
        over_cap_node = sched.NodeSnapshot(
            node_id="lamac",
            account_group="A",
            role=sched.ROLE_PRIMARY,
            max_generation_concurrency=10,
            active_generations=3,
        )
        cap = sched.compute_effective_capacity(over_cap_node)
        self.assertEqual(cap.hard_limit, 3)
        self.assertEqual(cap.available_generations, 0)

    def test_window_busy_and_memory_degradation(self):
        # lamac has window_busy -> automatic placement routes to win-mac
        nodes = make_default_cluster(lamac_win_busy=True)
        req = sched.ScheduleRequest(request_id="w1", model="gemini-neon")
        dec = sched.schedule_request(req, nodes, now=1000.0)
        self.assertEqual(dec.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec.selected_node, "win-mac")

        # Memory pressure degrades lamac 3 -> 2; with 2 active, lamac is full
        mem_nodes = make_default_cluster(lamac_active=2, lamac_mem_free=15.0)
        lamac_cap = sched.compute_effective_capacity(mem_nodes[0])
        self.assertEqual(lamac_cap.effective_limit, 2)
        self.assertEqual(lamac_cap.available_generations, 0)
        self.assertIn("memory_pressure", lamac_cap.degradation_reasons)
        dec_mem = sched.schedule_request(req, mem_nodes, now=1000.0)
        self.assertEqual(dec_mem.selected_node, "win-mac")

        # Critical memory (<10%) drops effective limit to 0
        crit_node = sched.NodeSnapshot(
            node_id="lamac",
            account_group="A",
            role=sched.ROLE_PRIMARY,
            max_generation_concurrency=3,
            mem_free_pct=8.0,
        )
        crit_cap = sched.compute_effective_capacity(crit_node)
        self.assertEqual(crit_cap.effective_limit, 0)
        self.assertIn("memory_critical", crit_cap.degradation_reasons)

    def test_explicit_pinned_node_is_strict(self):
        # lamac offline, win-mac idle -> pinned task stays waiting on lamac
        nodes = make_default_cluster(lamac_online=False)
        req = sched.ScheduleRequest(request_id="pin-1", model="gemini-neon@lamac")
        dec = sched.schedule_request(req, nodes, now=1000.0)
        self.assertEqual(dec.action, sched.ACTION_WAIT)
        self.assertIsNone(dec.selected_node)
        self.assertEqual(dec.reason, "pinned_node_offline")

        # Conflicting model@node and pinned_node -> 400 reject
        conflict_req = sched.ScheduleRequest(
            request_id="pin-conflict",
            model="gemini-neon@lamac",
            pinned_node="win-mac",
        )
        dec_conflict = sched.schedule_request(conflict_req, nodes, now=1000.0)
        self.assertEqual(dec_conflict.action, sched.ACTION_REJECT)
        self.assertEqual(dec_conflict.http_status, 400)
        self.assertEqual(dec_conflict.reason, "pinned_node_conflict")

    def test_cross_account_switching_requires_explicit_approval(self):
        # Primary group A full, standby group B idle
        nodes = make_default_cluster(lamac_active=3, winmac_active=2, deemac_active=0)
        bound_req = sched.ScheduleRequest(
            request_id="sess-follow-1",
            task_kind=sched.TASK_SESSION_FOLLOWUP,
            session_id="sess-A",
            bound_account_group="A",
            allow_cross_account_handoff=False,
            model="gemini-neon",
        )
        # Must NOT spill to deemac (group B) without explicit authorization
        dec_blocked = sched.schedule_request(bound_req, nodes, now=1000.0)
        self.assertEqual(dec_blocked.action, sched.ACTION_QUEUE)
        self.assertIsNone(dec_blocked.selected_node)

        # Pinned to group B without authorization -> 403 reject
        pinned_cross = sched.ScheduleRequest(
            request_id="sess-follow-2",
            task_kind=sched.TASK_SESSION_FOLLOWUP,
            session_id="sess-A",
            bound_account_group="A",
            pinned_node="deemac",
            allow_cross_account_handoff=False,
            model="gemini-neon",
        )
        dec_403 = sched.schedule_request(pinned_cross, nodes, now=1000.0)
        self.assertEqual(dec_403.action, sched.ACTION_REJECT)
        self.assertEqual(dec_403.http_status, 403)
        self.assertEqual(dec_403.reason, "cross_account_forbidden")

        # With explicit approval -> dispatches to deemac and flags new native task handoff
        approved_req = sched.ScheduleRequest(
            request_id="sess-follow-3",
            task_kind=sched.TASK_SESSION_FOLLOWUP,
            session_id="sess-A",
            bound_account_group="A",
            allow_cross_account_handoff=True,
            model="gemini-neon",
        )
        dec_ok = sched.schedule_request(approved_req, nodes, now=1000.0)
        self.assertEqual(dec_ok.action, sched.ACTION_DISPATCH)
        self.assertEqual(dec_ok.selected_node, "deemac")
        self.assertTrue(dec_ok.cross_account_handoff)
        self.assertTrue(dec_ok.requires_new_native_task)

    def test_priority_aging_queue_ops_and_429_admission(self):
        policy = sched.SchedulerPolicy(
            max_queue_size=2,
            aging_interval_s=30.0,
            aging_step=50.0,
            max_aging_bonus=350.0,
        )
        q = sched.TaskQueue(policy)

        bg = sched.ScheduleRequest(
            request_id="bg-old",
            task_kind=sched.TASK_BACKGROUND,
            enqueued_at=0.0,
            max_wait_s=500.0,
        )
        user = sched.ScheduleRequest(
            request_id="user-new",
            task_kind=sched.TASK_USER_NEW,
            enqueued_at=180.0,
            max_wait_s=500.0,
        )
        overflow = sched.ScheduleRequest(
            request_id="user-overflow",
            task_kind=sched.TASK_USER_NEW,
            enqueued_at=180.0,
        )
        ctrl = sched.ScheduleRequest(
            request_id="ctrl-1",
            task_kind=sched.TASK_CONTROL,
            enqueued_at=180.0,
        )

        self.assertTrue(q.enqueue(bg, now=0.0).accepted)
        self.assertTrue(q.enqueue(user, now=180.0).accepted)

        # Queue is full (2/2): new non-control task gets HTTP 429
        rej = q.enqueue(overflow, now=180.0)
        self.assertFalse(rej.accepted)
        self.assertEqual(rej.http_status, 429)
        self.assertEqual(rej.reason, "queue_full")

        # Control task bypasses queue-full 429 and always stays first
        adm_ctrl = q.enqueue(ctrl, now=180.0)
        self.assertTrue(adm_ctrl.accepted)

        # At t=180: bg waited 180s -> base 100 + (180/30)*50 = 400 > user-new (300),
        # while control (1000) still beats both!
        order_ids = [row["request_id"] for row in q.view(now=180.0)]
        self.assertEqual(order_ids, ["ctrl-1", "bg-old", "user-new"])

        # Reorder moves user-new ahead of bg-old, keeping ctrl-1 on top
        self.assertTrue(q.reorder("user-new", 0, now=180.0))
        self.assertEqual(
            [row["request_id"] for row in q.view(now=180.0)],
            ["ctrl-1", "user-new", "bg-old"],
        )

        # Cancel removes task
        self.assertTrue(q.cancel("ctrl-1"))
        self.assertEqual(len(q), 2)

        # Max-wait expiration removes timed-out task
        expired = q.expire_timed_out(now=600.0)
        self.assertEqual([r.request_id for r in expired], ["bg-old"])
        self.assertEqual([r.request_id for r in q.ordered_requests(now=600.0)], ["user-new"])

    def test_batch_dispatch_respects_window_serialization(self):
        nodes = make_default_cluster()
        q = sched.TaskQueue()
        for idx in range(3):
            q.enqueue(
                sched.ScheduleRequest(
                    request_id=f"job-{idx}",
                    task_kind=sched.TASK_USER_NEW,
                    model="gemini-neon",
                    enqueued_at=float(idx),
                ),
                now=10.0,
            )
        dispatched = q.dispatch_ready(nodes, now=10.0)
        # Only 1 window op per node can dispatch concurrently:
        # job-0 -> lamac, job-1 -> win-mac, job-2 -> deemac (both primaries window-busy)
        chosen_nodes = [dec.selected_node for _, dec in dispatched]
        self.assertEqual(chosen_nodes, ["lamac", "win-mac", "deemac"])
        self.assertEqual(len(q), 0)

    def test_gemini_auto_model_selection_and_explicit_preservation(self):
        avail = (sched.MODEL_HELIUM, sched.MODEL_NEON, sched.MODEL_CARBON)
        self.assertEqual(
            sched.select_auto_model("gemini-auto", avail, prompt_hint="请帮我翻译这段话")[0],
            sched.MODEL_HELIUM,
        )
        self.assertEqual(
            sched.select_auto_model("gemini-auto", avail, prompt_hint="请重构这个模块并排查根因")[0],
            sched.MODEL_CARBON,
        )
        self.assertEqual(
            sched.select_auto_model("gemini-auto", avail, prompt_hint="分析一下这段代码")[0],
            sched.MODEL_NEON,
        )
        # Session model stays sticky
        self.assertEqual(
            sched.select_auto_model(
                "gemini-auto", avail, session_model="gemini-carbon", prompt_hint="翻译一下"
            )[0],
            sched.MODEL_CARBON,
        )
        # Explicit model is never silently replaced
        self.assertIsNone(
            sched.select_auto_model("gemini-carbon", (sched.MODEL_HELIUM, sched.MODEL_NEON))[0]
        )


if __name__ == "__main__":
    unittest.main()
