"""Per-device API client registry. No management operations are exposed over HTTP."""
from contextlib import contextmanager, closing
import hashlib
import secrets
import sqlite3
import time

from api_store import _prepare_private_db


class TaskGrantRequired(PermissionError):
    http_status = 403
    code = 'task_grant_required'


def _digest(token):
    # Bridge issues opaque, high-entropy tokens. This registry never stores plaintext.
    return hashlib.sha256(token.encode('utf-8')).digest()


class ClientRegistry:
    def __init__(self, path):
        self.path = path
        _prepare_private_db(path)
        with self._db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS clients(
                id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash BLOB UNIQUE NOT NULL,
                suffix TEXT NOT NULL, issued REAL NOT NULL, revoked REAL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS legacy_keys(
                token_hash BLOB PRIMARY KEY, client_id TEXT REFERENCES clients(id))''')

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            yield db

    @staticmethod
    def _register(db, name, token):
        if not isinstance(name,str) or not name.strip() or len(name)>80 or not name.isprintable():
            raise ValueError('Invalid client name')
        client = 'client_'+secrets.token_hex(12)
        db.execute('INSERT INTO clients VALUES (?,?,?,?,?,NULL)',
                   (client,name.strip(),_digest(token),token[-4:] if len(token)>8 else '',time.time()))
        return client

    def create(self, name):
        token = 'gb_'+secrets.token_urlsafe(32)
        with self._db() as db:
            return self._register(db,name,token), token

    def rotate(self, client):
        token = 'gb_'+secrets.token_urlsafe(32)
        with self._db() as db:
            changed = db.execute('UPDATE clients SET token_hash=?,suffix=?,issued=? WHERE id=? AND revoked IS NULL',
                                 (_digest(token),token[-4:],time.time(),client))
            if changed.rowcount != 1:
                raise KeyError(client)
        return token

    def revoke(self, client):
        with self._db() as db:
            db.execute('UPDATE clients SET revoked=? WHERE id=? AND revoked IS NULL',(time.time(),client))

    def list_clients(self):
        with self._db() as db:
            return [dict(id=cid,name=name,masked='••••'+suffix,created_at=int(issued),revoked=revoked is not None)
                    for cid,name,suffix,issued,revoked in db.execute(
                        'SELECT id,name,suffix,issued,revoked FROM clients ORDER BY issued,id')]

    def authenticate(self, token):
        if not isinstance(token,str) or not token:
            return None
        key = _digest(token)
        with self._db() as db:
            match = db.execute('SELECT id FROM clients WHERE token_hash=? AND revoked IS NULL',(key,)).fetchone()
            if match:
                return match[0]
            if db.execute('SELECT 1 FROM legacy_keys WHERE token_hash=? AND client_id IS NULL',(key,)).fetchone():
                raise TaskGrantRequired('Chat-only credentials cannot run native tasks.')
            return None

    def import_legacy(self, config):
        """Import only explicitly supplied M6 grants. Repeated imports cannot undo revocation."""
        task, chat = config.get('api_key'), config.get('chat_only_key')
        for token in (task,chat):
            if token is not None and (not isinstance(token,str) or not token.strip()):
                raise ValueError('Invalid legacy credential')
        if task == chat or not (task or chat):
            raise ValueError('Expected distinct legacy credentials')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if chat:
                key = _digest(chat)
                if db.execute('SELECT 1 FROM clients WHERE token_hash=?',(key,)).fetchone():
                    raise ValueError('Conflicting legacy grant')
                db.execute('INSERT OR IGNORE INTO legacy_keys VALUES (?,NULL)',(key,))
            if not task:
                return None
            key = _digest(task)
            known = db.execute('SELECT client_id FROM legacy_keys WHERE token_hash=?',(key,)).fetchone()
            if known:
                if known[0] is None:
                    raise ValueError('Refusing to promote a chat-only key')
                return known[0]
            client = self._register(db,'M6',task)
            db.execute('INSERT INTO legacy_keys VALUES (?,?)',(key,client))
            return client
