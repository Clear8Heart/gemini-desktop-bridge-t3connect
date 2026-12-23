import threading
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import gemini_watchdog
import journal_store
import server
import superagent_contract


class ModelCatalogAutoRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_read_model_catalog_record_tracks_changes_and_preserves_efforts(self):
        with journal_store.journal(self.support, wait_seconds=2) as db, db:
            changed1 = journal_store.save_model_catalog(
                db,
                "task",
                {
                    "mode": "task",
                    "status": "ready",
                    "selected": "更深入的分析、Neon",
                    "models": [
                        {"label": "日常帮助、氦", "available": True, "selected": False, "efforts": ["low", "high"]},
                        {"label": "更深入的分析、Neon", "available": True, "selected": True, "efforts": []},
                    ],
                },
                updated_at=1000.0,
                app_version="1.159.4.1815",
            )
            self.assertTrue(changed1)

            # Same labels -> changed=False, unselected efforts preserved
            changed2 = journal_store.save_model_catalog(
                db,
                "task",
                {
                    "mode": "task",
                    "status": "ready",
                    "selected": "更深入的分析、Neon",
                    "models": [
                        {"label": "日常帮助、氦", "available": True, "selected": False, "efforts": []},
                        {"label": "更深入的分析、Neon", "available": True, "selected": True, "efforts": []},
                    ],
                },
                updated_at=2000.0,
                app_version="1.159.4.1815",
            )
            self.assertFalse(changed2)

        rec = journal_store.read_model_catalog_record(self.support, "task")
        self.assertEqual(rec["updated_at"], 2000.0)
        self.assertEqual(rec["app_version"], "1.159.4.1815")
        self.assertEqual(rec["models"][0]["efforts"], ["low", "high"])

    def test_watchdog_maybe_refresh_triggers_on_empty_stale_or_version_change(self):
        stamps = {}
        refreshed_calls = []

        def fake_refresh(mode="task", **kwargs):
            refreshed_calls.append(mode)
            return {
                "mode": mode,
                "status": "ready",
                "models": [{"label": "日常帮助、氦", "available": True, "selected": True, "efforts": []}],
            }

        with (
            mock.patch.object(server, "read_model_catalog_record", return_value={}),
            mock.patch.object(server, "refresh_model_catalog", side_effect=fake_refresh),
            mock.patch.object(server, "_gemini_app_version", return_value="1.159.4.1815"),
            mock.patch.object(gemini_watchdog, "_load_vacuum_stamps", side_effect=lambda: dict(stamps)),
            mock.patch.object(gemini_watchdog, "_save_vacuum_stamps", side_effect=lambda s: stamps.update(s)),
            mock.patch.object(gemini_watchdog, "log_line"),
        ):
            res1 = gemini_watchdog.maybe_refresh_model_catalog(now=10000.0)
            self.assertEqual(res1["status"], "ready")
            self.assertEqual(len(refreshed_calls), 1)

            # Within 30 min cooldown -> skipped
            res2 = gemini_watchdog.maybe_refresh_model_catalog(now=10100.0)
            self.assertEqual(res2["status"], "cooldown")
            self.assertEqual(len(refreshed_calls), 1)

        # Fresh record with same app_version -> skipped
        fresh_rec = {
            "models": [{"label": "日常帮助、氦", "available": True}],
            "updated_at": 20000.0,
            "app_version": "1.159.4.1815",
        }
        with (
            mock.patch.object(server, "read_model_catalog_record", return_value=fresh_rec),
            mock.patch.object(server, "_gemini_app_version", return_value="1.159.4.1815"),
        ):
            res3 = gemini_watchdog.maybe_refresh_model_catalog(now=20100.0)
            self.assertEqual(res3["status"], "fresh")

        # App version changed -> triggers refresh
        stamps.clear()
        with (
            mock.patch.object(server, "read_model_catalog_record", return_value=fresh_rec),
            mock.patch.object(server, "refresh_model_catalog", side_effect=fake_refresh),
            mock.patch.object(server, "_gemini_app_version", return_value="1.160.0.1900"),
            mock.patch.object(gemini_watchdog, "_load_vacuum_stamps", side_effect=lambda: dict(stamps)),
            mock.patch.object(gemini_watchdog, "_save_vacuum_stamps", side_effect=lambda s: stamps.update(s)),
            mock.patch.object(gemini_watchdog, "log_line"),
        ):
            res4 = gemini_watchdog.maybe_refresh_model_catalog(now=20100.0)
            self.assertEqual(res4["status"], "ready")
            self.assertEqual(len(refreshed_calls), 2)

    def test_superagent_dynamic_tier_resolution_tracks_renamed_models(self):
        with journal_store.journal(self.support, wait_seconds=2) as db, db:
            journal_store.save_model_catalog(
                db,
                "task",
                {
                    "mode": "task",
                    "status": "ready",
                    "models": [
                        {"label": "日常帮助、氦", "available": True, "selected": False, "efforts": []},
                        {"label": "更深入的分析、Neon", "available": True, "selected": True, "efforts": []},
                        {"label": "代码和复杂工作、Carbon", "available": True, "selected": False, "efforts": []},
                    ],
                },
            )
        fast_slug, fast_label = superagent_contract.resolve_gemini_tier_model("fast", support_dir=self.support)
        deep_slug, deep_label = superagent_contract.resolve_gemini_tier_model("deep", support_dir=self.support)
        self.assertEqual(fast_label, "日常帮助、氦")
        self.assertEqual(fast_slug, "gemini-8b0ee5cabd04d5ba")
        self.assertEqual(deep_label, "更深入的分析、Neon")
        self.assertEqual(deep_slug, "gemini-5fd0a487730c84de")

    def test_refresh_only_invalidates_the_bridge_picker(self):
        cache = self.support / ".t3/caches"
        cache.mkdir(parents=True)
        bridge = cache / "gemini-desktop-bridge.json"
        other = cache / "acp-model-options-other.json"
        bridge.touch()
        other.touch()
        with mock.patch.object(Path, "home", return_value=self.support):
            server._invalidate_t3_model_caches()
        self.assertFalse(bridge.exists())
        self.assertTrue(other.exists())


class StableModelIdTests(unittest.TestCase):
    TIERS = [
        ("gemini-8b0ee5cabd04d5ba", "gemini-7da352d86aa7d53d", "日常帮助、氦"),
        ("gemini-5fd0a487730c84de", "gemini-176fec66c83cabd3", "更深入的分析、Neon"),
        ("gemini-4bb5948c97f86429", "gemini-74b47bad3d6e26fc", "代码和复杂工作、Carbon"),
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        support = mock.patch.object(server, "SUPPORT", self.root)
        support.start()
        self.addCleanup(support.stop)
        self.save([label for _, _, label in self.TIERS])

    def save(self, labels):
        models = [{"label": label, "available": True, "efforts": [{"value": "high", "label": "High"}]}
                  for label in labels]
        with server.journal() as db, db:
            journal_store.save_model_catalog(db, "task", {"models": models})

    def test_picker_has_one_option_per_tier_and_accepts_both_id_generations(self):
        models = acp.task_models()
        agent = acp.Agent()
        option = agent.configuration("test", models)[0]
        self.assertEqual(option["options"], [acp.DEFAULT] + [
            {"value": stable, "name": label} for stable, _, label in self.TIERS])
        for stable, alias, label in self.TIERS:
            agent.set_option("test", "model", alias, models)
            agent.set_option("test", "effort", "high", models)
            agent.set_option("test", "model", stable, models)
            self.assertEqual(agent.selection("test"), (stable, "high"))
            self.assertEqual(models[stable]["label"], label)
        with self.assertRaises(ValueError):
            agent.set_option("test", "model", "gemini-aaaaaaaaaaaaaaaa", models)

    def test_bound_session_resolves_interim_id_after_another_live_rename(self):
        stable, alias, _ = self.TIERS[1]
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.test",
                "title": "test", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            stored = server.binding(db, binding)
            stored["acp_selection"] = [alias, "high"]
            server.save_conversation(db, stored)
        frames = []
        agent = acp.Agent(frames.append)
        self.assertEqual(agent.configuration(binding, acp.task_models())[0]["currentValue"], stable)
        renamed = "新的分析说明、Gemini 5.1 Neon"
        self.save([renamed, "高级编程、5 Carbon", "快速回答、氦"])
        config = agent.configuration(binding, acp.task_models())
        self.assertEqual([opt["currentValue"] for opt in config], [stable, "high"])
        self.assertEqual(config[0]["options"][1], {"value": stable, "name": renamed})
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + binding}), \
             mock.patch.object(server, "call", return_value={"status": "completed", "reply": "ok"}) as submit:
            agent.prompt(1, binding, [{"type": "text", "text": "test"}], threading.Event())
        self.assertEqual(submit.call_args.args[1]["model"], renamed)
        self.assertEqual(submit.call_args.args[1]["effort"], "high")
        self.assertEqual(superagent_contract.resolve_gemini_tier_model("deep", support_dir=self.root), (stable, renamed))

    def test_new_names_keep_the_same_id_across_releases_even_without_a_known_tier(self):
        self.save(["旧版说明、4 Argon Plus", "更深入的分析、4 Neon"])
        argon, neon = acp.task_models()
        self.assertEqual(neon, self.TIERS[1][0])
        self.save(["日常帮助、NEON", "Other description, Gemini v6.1 ARGON  Plus"])
        self.assertEqual(list(acp.task_models()), [neon, argon])
        self.save(["更深入的分析、6 Argon Plus", "代码和复杂工作、New Model"])
        models = acp.task_models()
        self.assertIn(argon, models)
        self.assertNotIn(neon, models)
        with self.assertRaises(ValueError):
            acp.updated_selection(acp.DEFAULT_SELECTION, "model", neon, models)

    def test_concurrent_variants_are_separate_and_keep_exact_legacy_selections(self):
        stable, alias, current = self.TIERS[1]
        previous = "更深入的分析、4 Neon"
        self.save([current, previous])
        models = acp.task_models()
        self.assertEqual(models[stable]["label"], previous)
        self.assertEqual(models[alias]["label"], current)
        self.assertEqual(acp.updated_selection(acp.DEFAULT_SELECTION, "model", alias, models)[0], alias)

    def test_unknown_ambiguous_and_disabled_options_do_not_steal_favorites(self):
        catalog = [{"label": "日常帮助、氦", "available": False},
                   {"label": "更深入的分析、A", "available": True},
                   {"label": "更深入的分析、B", "available": True},
                   {"label": "Other", "available": True}]
        with mock.patch.object(server, "read_model_catalog", return_value=catalog):
            models = acp.task_models()
        self.assertEqual([m["label"] for m in models.values()], [m["label"] for m in catalog[1:]])
        for stable, alias, _ in self.TIERS:
            for value in (stable, alias):
                with self.assertRaises(ValueError):
                    acp.updated_selection(acp.DEFAULT_SELECTION, "model", value, models)
        self.assertEqual(acp.updated_selection(acp.DEFAULT_SELECTION, "model", acp.MODEL, models), acp.DEFAULT_SELECTION)


if __name__ == "__main__":
    unittest.main()
