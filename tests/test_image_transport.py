import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import image_transport as images
import server


class RoutingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.key = ['node-a', 'build', 'gemini-version', 'gemini-5fd0a487730c84de']
        for target in (patch.object(server, 'SUPPORT', self.root),
                       patch.object(server, 'network_interrupted', return_value=False),
                       patch.object(server, 'wait_for_mcp_registration_ready'),
                       patch.object(images, 'version_key', return_value=self.key),
                       patch.object(images, 'terminal_ready', return_value=True)):
            target.start()
            self.addCleanup(target.stop)
        self.paths = []
        for i in range(6):
            p = self.root / f'case {i}.png'
            p.write_bytes(images.challenge()[1])
            self.paths.append(str(p))
        self.proof = images.proof_path(self.root, self.key)
        self.proof.write_text(json.dumps({'key': self.key, 'time': time.time()}))

    def select(self, mode):
        (self.root/'image-mode').write_text(mode)

    def route(self, paths=None):
        return images.route(self.root, paths or self.paths, 'Neon', 'inspect', 16000)

    def test_auto_needs_current_local_visual_proof(self):
        self.assertEqual(self.route(self.paths[:1])[2], 'single')
        for key, age in ((['other', *self.key[1:]], 1), (self.key, 8 * 86400), (None, 0)):
            self.proof.write_text(json.dumps({'key': key, 'time': time.time() - age}))
            self.assertEqual(self.route(), ('inspect', None, 'unverified'))
        self.proof.unlink()
        self.assertEqual(self.route()[2], 'unverified')

    def test_native_never_touches_terminal(self):
        self.select('native')
        with patch.object(images, 'terminal_ready', side_effect=AssertionError):
            self.assertEqual(self.route(), ('inspect', None, 'native'))

    def test_preflight_fallback_and_explicit_terminal(self):
        with patch.object(images, 'terminal_ready', return_value=False):
            self.assertEqual(self.route(), ('inspect', None, 'preflight_failed'))
            self.select('terminal')
            with self.assertRaises(ValueError):
                self.route()
        self.assertEqual(self.route(self.paths[:1])[2], 'terminal')
        self.select('auto')
        with patch.object(images, 'MAX_BYTES', 10):
            self.assertEqual(self.route()[2], 'preflight_failed')
        self.assertEqual(images.route(self.root, self.paths, 'Neon', 'inspect', 10)[2], 'preflight_failed')

    def test_each_image_requires_its_own_matching_receipt(self):
        _, batch, _ = self.route()
        _, other, _ = self.route()
        root = images.folder(self.root, batch)
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        for i, name in enumerate(batch['expected']):
            self.assertEqual((root/name).read_bytes(), Path(self.paths[i]).read_bytes())
            (root/(name+'.read')).write_text('wrong' if i == 2 else batch['expected'][name])
        self.assertEqual(images.reads(self.root, batch), 5)
        self.assertEqual(images.reads(self.root, other), 0)
        item = dict(image_batch=batch, status='completed', reply='guess', reply_markdown='guess')
        images.finalize(self.root, item)
        self.assertEqual(item['code'], 'image_read_unverified')
        self.assertNotIn('reply', item)
        self.assertFalse(root.exists())
        self.assertFalse(self.proof.exists())
        self.assertTrue(all(Path(p).exists() for p in self.paths))

    def test_task_route_is_durable_and_deduplicated(self):
        doc = self.root / 'input.md'
        doc.write_text('notes')
        args = dict(task_id='check-images', message='inspect', files=self.paths + [str(doc)])
        def submit(*_, **kw):
            self.assertEqual(kw['files'], [])
            self.assertIn(str(doc), kw['message'])
            self.assertIn('terminal', kw['message'].lower())
            self.assertNotIn(self.paths[0], kw['message'])
            for path in (self.root/'image-inputs').glob('*/*.png'):
                self.assertIn(str(path), kw['message'])
                Path(str(path)+'.read').write_text(hashlib.sha256(path.read_bytes()).hexdigest())
            return {'status':'completed','reply':'seen'}
        with patch.object(server, 'invoke_with_foreground_recovery', side_effect=submit) as ui:
            result = server.call('gemini_submit_task', args)
            self.select('native')
            again = server.call('gemini_submit_task', args)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(again['image_route'], 'terminal')
        self.assertEqual(again['image_reads'], 6)
        self.assertNotIn('image_batch', again)
        self.assertEqual(ui.call_count, 1)
        self.assertFalse(list((self.root/'image-inputs').iterdir()))

    def test_missing_reads_do_not_trigger_second_submission(self):
        with patch.object(server, 'invoke_with_foreground_recovery', return_value={'status':'completed','reply':'guess'}) as ui:
            result = server.call('gemini_submit_task', dict(task_id='skip', message='see', files=self.paths))
        self.assertEqual((result['status'], result['image_reads']), ('task_failed', 0))
        self.assertEqual(ui.call_count, 1)
        self.assertEqual(self.route()[2], 'unverified')

    def test_explicit_inability_overrides_successful_tool_calls(self):
        _, batch, _ = self.route()
        item = dict(image_batch=batch, status='completed', reply=images.UNSEEN)
        with patch.object(images, 'reads', return_value=6):
            images.finalize(self.root, item)
        self.assertEqual(item['status'], 'task_failed')

    def test_chat_keeps_native_attachment(self):
        self.select('terminal')
        with patch.object(server, 'invoke_with_foreground_recovery', return_value={'status':'completed','reply':'ok'}) as ui:
            server.call('gemini_submit_chat', dict(task_id='chat-test', message='see', files=self.paths))
        self.assertEqual(ui.call_args.kwargs['files'], self.paths)
