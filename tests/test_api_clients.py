import json
from pathlib import Path
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
from api_clients import ClientRegistry, TaskGrantRequired


class ClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'clients.sqlite3'
        self.registry = ClientRegistry(self.path)

    def test_new_key_and_rotation_preserve_client_without_logging_secret(self):
        first, token = self.registry.create('Pi')
        self.assertEqual(self.registry.authenticate(token),first)
        self.assertIsNone(self.registry.authenticate('unrecognized'))
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        fresh = ClientRegistry(self.path)
        new = fresh.rotate(first)
        self.assertIsNone(self.registry.authenticate(token))
        self.assertEqual(self.registry.authenticate(new),first)
        self.assertNotEqual(token,new)
        for value in (token,new):
            self.assertNotIn(value,json.dumps(fresh.list_clients()))
            self.assertNotIn(value.encode(),self.path.read_bytes())
        fresh.revoke(first)
        self.assertIsNone(self.registry.authenticate(new))
        self.assertTrue(self.registry.list_clients()[0]['revoked'])
        with self.assertRaises(KeyError):
            self.registry.rotate(first)

    def test_same_name_does_not_confer_access_to_previous_session(self):
        original, _ = self.registry.create('T3')
        self.registry.revoke(original)
        replacement, token = self.registry.create('T3')
        self.assertNotEqual(original,replacement)
        self.assertEqual(self.registry.authenticate(token),replacement)

    def test_legacy_task_import_is_explicit_and_chat_never_elevated(self):
        original = {'api_key':'fake-task-credential', 'chat_only_key':'fake-chat-credential'}
        self.assertIsNone(self.registry.authenticate(original['api_key']))
        client = self.registry.import_legacy(original)
        self.assertEqual(self.registry.authenticate(original['api_key']),client)
        with self.assertRaises(TaskGrantRequired) as error:
            self.registry.authenticate(original['chat_only_key'])
        self.assertEqual(error.exception.http_status,403)
        self.registry.revoke(client)
        self.registry.import_legacy(original)
        self.assertIsNone(self.registry.authenticate(original['api_key']))
        with self.assertRaises(ValueError):
            self.registry.import_legacy({'api_key':'identical', 'chat_only_key':'identical'})

    def test_parallel_rotations_leave_only_one_valid_key(self):
        client,initial = self.registry.create('Pi')
        with ThreadPoolExecutor(3) as pool:
            all_keys = list(pool.map(lambda _: self.registry.rotate(client),range(5)))
        self.assertIsNone(self.registry.authenticate(initial))
        self.assertEqual(sum(self.registry.authenticate(key)==client for key in all_keys),1)
