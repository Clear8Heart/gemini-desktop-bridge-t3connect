import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import snapshot_bridge


class SnapshotTests(unittest.TestCase):
    def test_live_wal_and_link_are_backed_up_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            res = home / 'Applications/Gemini Bridge.app/Contents/Resources'
            support = home / 'Library/Application Support/Gemini Desktop Bridge'
            res.mkdir(parents=True)
            support.mkdir(parents=True)
            (res / 'terminal.tgz').write_bytes(b'archive')
            manifest = json.dumps(dict(host='test', release='baseline',
                                       terminalArchive=hashlib.sha256(b'archive').hexdigest()))
            (res / 'manifest.json').write_text(manifest)
            (support / 'bridge-release.json').write_text(manifest)
            (home / 'original.py').write_text('version=1')
            (support / 'acp.py').symlink_to(home / 'original.py')
            api = support / 'api-v3'
            api.mkdir(mode=0o700)
            (api/'config.json').write_text('{}')
            (api/'bridge.toml').write_text('[driver]\nname="web2api_gemini"\n')
            (api/'membership.lock').touch()
            with sqlite3.connect(api/'jobs.sqlite') as jobs:
                jobs.execute('CREATE TABLE jobs(id TEXT)')
            jobs.close()
            db = sqlite3.connect(support / 'tasks.sqlite3')
            try:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE task(id TEXT)')
                db.execute("INSERT INTO task VALUES ('one')")
                db.commit()
                db.execute("INSERT INTO task VALUES ('uncommitted')")
                with patch.object(snapshot_bridge.subprocess, 'run') as verify:
                    snapshot_bridge.snapshot(home)
                verify.assert_called_once()
                root = home / 'Library/Application Support/Gemini Bridge Snapshots'
                snap, = root.iterdir()
                self.assertEqual(snap.stat().st_mode & 0o077, 0)
                data = json.loads((snap / 'snapshot.json').read_text())
                rel = support.relative_to(home)
                self.assertEqual(data['databases'][str(rel/'api-v3/jobs.sqlite')], {'jobs': 0})
                self.assertIn(str(rel/'api-v3/config.json'), data['files'])
                self.assertEqual((snap/rel/'api-v3/bridge.toml').read_bytes(), (api/'bridge.toml').read_bytes())
                self.assertFalse((snap/rel/'api-v3/membership.lock').exists())
                self.assertEqual(data['databases'][str(rel/'tasks.sqlite3')], {'task': 1})
                self.assertEqual(data['links'][str(rel/'acp.py')], str(home/'original.py'))
                self.assertFalse((snap / rel / 'acp.py').is_symlink())
                self.assertEqual((snap / rel / 'acp.py').read_text(), 'version=1')
                self.assertTrue((support/'acp.py').is_symlink())
            finally:
                db.close()
