"""Regression for an already-passing checkout receiving a new UI Loop Goal."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import acp
import acp_goal
import server


class UiGoalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.evidence = self.root / '.uiloop'
        self.evidence.mkdir()
        self.command = 'node uiloop-run.mjs gate'
        (self.root / 'uiloop-run.mjs').write_text(
            "import {existsSync} from 'node:fs'; process.exitCode = existsSync('broken') ? 1 : 0;\n")
        # The real gate may return success for a prior internally consistent run.
        for ctx in (patch.object(acp_goal, 'UI_LOOP_GATE', self.command, create=True),
                    patch.object(server, 'SUPPORT', self.root)):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.assertIsNotNone(shutil.which('node'))
        self.objective = '[SuperAgent Orchestration Mode]\n[Loop Preset Contract: uiloop]\n## Objective\npolish'

    def evidence_for(self, request_id):
        task = self.evidence/'task.json'
        task.write_text(json.dumps({'bridgeRequestId': request_id}))
        session = {'id':'example-run', 'complete':True, 'taskHash':hashlib.sha256(task.read_bytes()).hexdigest()}
        (self.evidence/'session.json').write_text(json.dumps(session))
        for name in ('checker-verdict.json', 'dom-probe.json', 'skill-receipt.json'):
            (self.evidence/name).write_text(json.dumps({'runId':session['id']}))
        (self.evidence/'uiloop-acceptance-report.html').write_text('report')

    def test_prior_pass_cannot_complete_new_goal_even_if_model_says_complete(self):
        self.evidence_for('prior-request')
        self.assertTrue(acp_goal.run_verify_command(self.command, str(self.root))[0])
        frames = []
        agent = acp.Agent(frames.append)
        session = 'gemini-' + 'b' * 24
        agent.working_directories[session] = str(self.root)
        with patch.object(agent, '_execute_prompt_turn', return_value=(
                'completed', session, 'Old report PASS\n[GOAL_STATUS: COMPLETE]')) as turn:
            agent.prompt(1, session, [{'type':'text','text':f'/goal --verify "{self.command}" {self.objective}'}], threading.Event())
        goal = agent.goal_store.get([session])
        self.assertEqual(goal['status'], 'paused')
        self.assertEqual(turn.call_count, 2)
        self.assertNotIn('Goal 已达成', str(frames))
        self.assertIn('UI_LOOP_STALE', str(frames))
        for call in turn.call_args_list:
            self.assertIn(acp_goal.ui_request_id(goal), call.args[2])

    def test_default_preset_detection_and_explicit_verification(self):
        import superagent_slash
        with patch.object(acp_goal, 'UI_LOOP_GATE', 'node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-run.mjs gate'):
            text = superagent_slash.compose_slash_message('/superagent uiloop polish现在的组件',
                                                           discover_fn=lambda: ([], {}))
            options, objective = acp_goal.extract_goal_flags(text.removeprefix('/goal '))
            goal = dict(verify_cmd=options['verify_cmd'], objective=objective, created_at=time.time())
            self.assertTrue(acp_goal.ui_request_id(goal))
            self.assertTrue(acp_goal.ui_request_id(dict(goal, verify_cmd=acp_goal.LEGACY_UI_LOOP_GATE)))
            self.assertEqual(acp_goal.goal_verify_command(dict(goal, verify_cmd='npm test')), 'npm test')
            self.assertEqual(acp_goal.goal_verify_command(dict(goal, verify_cmd='')), '')

    def test_e2e_touched_old_or_mixed_receipts_are_not_current(self):
        from datetime import datetime, timezone
        start = time.time() - 5
        goal = dict(verify_cmd='true project_verify.py e2e --scope smoke',
                    objective='[Loop Preset Contract: e2eloop:smoke]', created_at=start)
        command = acp_goal.goal_verify_command(goal)
        state = self.root/'.codex/loops/e2e-student/state'
        state.mkdir(parents=True)
        marker = state/'bridge-request-id'
        marker.write_text(acp_goal.loop_request_id(goal))
        os.utime(marker, (start+1, start+1))
        meta = dict(loop='e2e-student', run_id='run42', started_at_epoch=start+2)
        proof = dict(id='abc', e2eRun='run42', at=datetime.now(timezone.utc).isoformat())
        folder = self.root/'.verify/e2e'
        folder.mkdir(parents=True)
        for run, receipt, ok in [(meta, proof, True), (dict(meta, started_at_epoch=start-200), proof, False),
                                 (meta, dict(proof, e2eRun='old'), False), (meta, dict(proof, at='invalid'), False),
                                 (meta, dict(proof, bridgeRequestId='other'), False)]:
            (state/'.run-meta.json').write_text(json.dumps(run))
            (folder/'receipt.json').write_text(json.dumps(receipt))
            passed, _, output = acp_goal.run_verify_command(command, str(self.root))
            self.assertEqual(passed, ok, output)
            if not ok:
                self.assertIn('E2E_LOOP_STALE', output)

    def test_binding_stays_on_resume_and_changes_on_repetition(self):
        goal = dict(verify_cmd=self.command, objective=self.objective, created_at=time.time(), max_turns=36)
        request = acp_goal.ui_request_id(goal)
        self.assertIn(request, acp_goal.build_initial_prompt(goal))
        self.assertIn(request, acp_goal.build_continuation_prompt(dict(goal, iterations=3), is_resume=True))
        self.assertNotEqual(request, acp_goal.ui_request_id(dict(goal, created_at=goal['created_at']+1)))
        self.assertFalse(acp_goal.ui_request_id(dict(goal, objective='ordinary check')))
        self.assertFalse(acp_goal.ui_request_id(dict(goal, verify_cmd='npm test')))
        self.evidence_for(request)
        def check():
            return acp_goal.run_verify_command(acp_goal.goal_verify_command(goal), str(self.root))
        self.assertTrue(check()[0])
        (self.root/'broken').touch()
        self.assertFalse(check()[0])
        (self.root/'broken').unlink()
        for name in ('task.json','session.json','dom-probe.json','checker-verdict.json','skill-receipt.json'):
            with self.subTest(name=name):
                path = self.evidence/name
                before = path.read_bytes()
                path.write_text('{"runId":"other"}')
                self.assertFalse(check()[0])
                path.write_bytes(before)
        report = self.evidence/'uiloop-acceptance-report.html'
        os.utime(report, (1, 1))
        self.assertFalse(check()[0])
