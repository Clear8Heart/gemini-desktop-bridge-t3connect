"""Offline API file tests. All storage and the fake HTTP service are local."""
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import acp_context
from bridge import api_files, api_formats, api_http


DATA = b'\x00example\xff'
UPLOAD = {'filename': '图 1.bin', 'mime_type': 'application/octet-stream',
          'data': base64.b64encode(DATA).decode('ascii')}
DAY = 86400


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'files'
        self.now = 1000
        self.files = api_files.FileStore(self.root, clock=lambda: self.now)
        self.meta = self.files.upload('alice', UPLOAD)
        self.fid = self.meta['file_id']
        self.part = {'type': 'file', 'file_id': self.fid}

    def test_protocols_stage_embedded_resources(self):
        def message(part):
            return [{'role': 'user', 'content': [{'type': 'text', 'text': 'read'}, part]}]

        cases = [
            ('/v1/turns', {'parts': [{'type': 'text', 'text': 'read'}, self.part]}),
            ('/v1/turns', {'messages': message(self.part)}),
            ('/v1/chat/completions', {'messages': message({'type': 'file', 'file': {'file_id': self.fid}})}),
            ('/v1/responses', {'input': message({'type': 'input_file', 'file_id': self.fid})}),
            ('/v1/messages', {'messages': message({'type': 'document', 'source': self.part})}),
        ]
        for index, (path, body) in enumerate(cases):
            with self.subTest(path=path):
                parts = api_formats.normalize(path, body)['parts']
                self.assertEqual(parts, [{'type': 'text', 'text': 'read'}, self.part])
                expanded = self.files.expand('alice', parts, 'turn_a')
                self.assertEqual(expanded[0], parts[0])
                self.assertEqual(expanded[1], {'type': 'resource', 'resource': {
                    'name': UPLOAD['filename'], 'mimeType': UPLOAD['mime_type'], 'blob': UPLOAD['data']}})
                paths, refs = acp_context.prompt_attachments(expanded, self.root.parent / str(index))
                self.assertEqual(refs, [])
                self.assertEqual(Path(paths[0]).read_bytes(), DATA)

    def test_expiry_and_pins_survive_restart_and_require_matching_owner_and_turn(self):
        artifact = self.files.publish('alice', 'turn_a', 'report.txt', 'text/plain', b'done')
        self.assertEqual(artifact['turn_id'], 'turn_a')
        self.assertEqual(artifact['expires_at'], self.now + 30 * DAY)
        self.assertEqual(self.meta['expires_at'], self.now + 7 * DAY)
        for tid in ('turn_a', 'turn_a', 'turn_b'):
            self.files.expand('alice', [self.part], tid)
        self.now += 7 * DAY
        reopened = api_files.FileStore(self.root, clock=lambda: self.now)
        with self.assertRaises(KeyError):
            reopened.download('alice', self.fid)
        reopened.release('bob', 'turn_b')
        reopened.release('alice', 'turn_a')
        self.assertEqual(reopened.cleanup(), 0)
        reopened.release('alice', 'turn_b')
        reopened.release('alice', 'turn_b')
        self.assertEqual(reopened.cleanup(), 1)
        self.assertEqual(reopened.download('alice', artifact['file_id']), (artifact, b'done'))
        self.now += 23 * DAY
        self.assertEqual(reopened.cleanup(), 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_concurrent_pins_and_cleanup(self):
        other = api_files.FileStore(self.root, clock=lambda: self.now)
        expiry = self.meta['expires_at']

        def pin(i):
            store = self.files if i % 2 else other
            store.expand('alice', [self.part], f'turn_{i}')

        def release(i):
            other.release('alice', f'turn_{i}')
            return self.files.cleanup(expiry)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(pin, range(6)))
            self.assertEqual(other.cleanup(expiry), 0)
            self.assertEqual(sum(pool.map(release, range(6))), 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_rejected_expansion_does_not_pin_or_read_paths(self):
        other = self.files.upload('bob', UPLOAD)
        with self.assertRaises(KeyError):
            self.files.expand('alice', [self.part, dict(self.part, file_id=other['file_id'])], 'turn_x')
        with self.assertRaises(ValueError):
            self.files.expand('alice', [self.part] * 11, 'turn_x')
        with self.assertRaises(ValueError):
            self.files.expand('alice', [{'type': 'resource_link', 'uri': 'file:///fake'}], 'turn_x')
        for part in (dict(self.part, path='/fake'), dict(self.part, file_id='../fake'),
                     dict(self.part, file_data='YQ=='), {'type': 'resource', 'resource': {'uri': 'file:///fake'}}):
            with self.assertRaises(ValueError):
                api_formats.normalize('/v1/turns', {'parts': [part]})
        self.assertEqual(self.files.cleanup(self.now + 7 * DAY), 2)

    def test_symlinks_are_not_followed(self):
        outside = self.root.parent / 'other'
        path = self.root / self.fid
        path.rename(outside)
        path.symlink_to(outside)
        with self.assertRaises(KeyError):
            self.files.download('alice', self.fid)
        self.assertEqual(self.files.cleanup(self.now + 7 * DAY), 0)
        self.assertTrue(outside.is_file())
        link = self.root.parent / 'link'
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            api_files.FileStore(link / 'child')
        self.assertFalse((self.root / 'child').exists())
        self.root.rename(self.root.parent / 'old')
        self.root.symlink_to(self.root.parent / 'old', target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.files.upload('alice', UPLOAD)
        self.assertEqual(len(list((self.root.parent / 'old').iterdir())), 1)

    def test_filename_mime_base64_and_size(self):
        for name in ('../a', '/fake', 'C:\\fake', 'a\x00b', 'a\nabc', '.hidden', 'a／b', '图' * 90):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.files.upload('alice', dict(UPLOAD, filename=name))
        for bad in ({'mime_type': 'text/plain\r\nX: y'}, {'data': '!'}, {'data': ''}, {'path': '/fake'},
                    {'client': 'bob'}, {'turn_id': 'other'}, {'mime': 'text/html'}):
            with self.assertRaises(ValueError):
                self.files.upload('alice', dict(UPLOAD, **bad))
        with patch.object(api_files, 'MAX_FILE_BYTES', 1):
            for encoded in ('YWI=', 'YWJjZA=='):
                with self.assertRaises(api_files.FileTooLarge):
                    self.files.upload('alice', dict(UPLOAD, data=encoded))
            with self.assertRaises(api_files.FileTooLarge):
                self.files.publish('alice', 'turn_x', 'report', 'text/plain', b'aa')

    def test_authenticated_http_files(self):
        service = SimpleNamespace(files=self.files)
        server = api_http.make_server(0, service, {'fake-a': 'alice', 'fake-b': 'bob'}.get)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(method, suffix='', token='fake-a', body=None):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                headers = {'Authorization': 'Bearer ' + token} if token else {}
                conn.request(method, '/v1/files' + suffix, json.dumps(body) if body else None, headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        self.assertEqual(request('POST', token='', body=UPLOAD)[0], 401)
        self.assertEqual(request('POST', body=dict(UPLOAD, path='/fake'))[0], 400)
        self.assertEqual(request('GET')[0], 405)
        status, _, raw = request('POST', body=UPLOAD)
        self.assertEqual(status, 201)
        self.assertNotIn(b'alice', raw)
        self.assertNotIn(str(self.root).encode(), raw)
        artifact = self.files.publish('alice', 'turn_x', 'report', 'text/plain', b'output')
        for meta, data in ((json.loads(raw), DATA), (artifact, b'output')):
            suffix = '/' + meta['file_id']
            self.assertEqual(request('GET', suffix, '')[0], 401)
            denied = request('GET', suffix, 'fake-b')
            self.assertEqual(denied[0], 404)
            self.assertEqual(denied[2], request('GET', '/..%2Ffake')[2])
            status, headers, content = request('GET', suffix)
            self.assertEqual((status, content), (200, data))
            self.assertEqual(headers['Content-Type'], meta['mime_type'])
            self.assertTrue(headers['Content-Disposition'].startswith('attachment; filename*='))
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(headers['Cache-Control'], 'no-store')
        self.now += 30 * DAY
        self.assertEqual(request('GET', suffix)[0], 404)


if __name__ == '__main__':
    unittest.main()
