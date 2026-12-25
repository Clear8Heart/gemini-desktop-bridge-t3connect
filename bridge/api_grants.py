"""Durable execution grants for a configured Bridge membership (ADR 0013).

This module contains no network transport. Each authenticated node owns one
voter. An acquired grant is only a routing decision. The executor must win a
fresh majority of start votes immediately before the sole native submission.
Ambiguous or interrupted dispatch is reconciled through the original task ID.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
import os
import secrets
import sqlite3
import threading


from api_membership import LEGACY_MEMBERS, majority, membership, node_name


class NoQuorum(RuntimeError):
    pass


class ConflictingTurn(ValueError):
    pass


@dataclass(frozen=True)
class Grant:
    client: str
    session: str | None
    key: str
    fingerprint: str
    turn_id: str
    owner: str

    def __post_init__(self):
        node_name(self.owner)
        for field in (self.client, self.key, self.fingerprint, self.turn_id):
            if not isinstance(field,str) or not field.strip():
                raise ValueError('A grant requires a client, key, fingerprint and turn ID')
        if self.session is not None and (not isinstance(self.session,str) or not self.session.strip()):
            raise ValueError('Invalid session')


class Voter:
    """One durable vote per retry key and at most one open turn per session."""
    def __init__(self, name, path):
        self.name = node_name(name)
        self.path = path
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._tx() as db:
            db.execute('CREATE TABLE IF NOT EXISTS member (id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO member VALUES(1,?)', (name,))
            if db.execute('SELECT name FROM member').fetchone()[0] != name:
                raise ValueError('Database belongs to another voter')
            db.execute('''CREATE TABLE IF NOT EXISTS grants(
                client TEXT NOT NULL, session TEXT, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                turn_id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL, attempt TEXT, outcome TEXT,
                PRIMARY KEY(client,key))''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS open_session ON grants(client,session)
                          WHERE outcome IS NULL AND session IS NOT NULL''')

    @contextmanager
    def _tx(self):
        with closing(sqlite3.connect(self.path,timeout=2)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _read(db, grant):
        row = db.execute('SELECT client,session,key,fingerprint,turn_id,owner,attempt,outcome FROM grants '
                         'WHERE client=? AND key=?',(grant.client,grant.key)).fetchone()
        return (Grant(*row[:6]),row[6],row[7]) if row else (None,None,None)

    def locate(self, client, key, session):
        """Read routing metadata only. A missing replica cannot prove a task was unsent."""
        with self._tx() as db:
            retry = db.execute('SELECT fingerprint,turn_id,owner FROM grants WHERE client=? AND key=?',
                               (client,key)).fetchone()
            binding = db.execute("SELECT owner FROM grants WHERE client=? AND session=? "
                                 "AND outcome='completed' ORDER BY rowid DESC LIMIT 1",
                                 (client,session)).fetchone() if session else None
            return {'retry':list(retry) if retry else None, 'bound':binding[0] if binding else None}

    def vote(self, grant):
        with self._tx() as db:
            current, _, _ = self._read(db,grant)
            if current:
                if current.session != grant.session or current.fingerprint != grant.fingerprint:
                    raise ConflictingTurn('Retry key has different content')
                return current
            try:
                db.execute('INSERT INTO grants(client,session,key,fingerprint,turn_id,owner) VALUES(?,?,?,?,?,?)',
                           (grant.client,grant.session,grant.key,grant.fingerprint,grant.turn_id,grant.owner))
            except sqlite3.IntegrityError as exc:
                raise ConflictingTurn('Session or turn already reserved') from exc
            return grant

    def confirm(self, grant):
        with self._tx() as db:
            current, _, outcome = self._read(db,grant)
            return current == grant and outcome is None

    def start(self, grant, attempt):
        with self._tx() as db:
            current, previous, outcome = self._read(db,grant)
            if current != grant or outcome is not None:
                return False
            if previous is not None:
                return previous == attempt
            db.execute('UPDATE grants SET attempt=? WHERE turn_id=?',(attempt,grant.turn_id))
            return True

    def finish(self, grant, outcome):
        if outcome not in ('completed','failed','cancelled'):
            raise ValueError('A confirmed terminal status is required')
        with self._tx() as db:
            current, _, prior = self._read(db,grant)
            if current != grant or (prior is not None and prior != outcome):
                return False
            db.execute('UPDATE grants SET outcome=? WHERE turn_id=?',(outcome,grant.turn_id))
            return True


class Quorum:
    """Only count distinct, configured voters. The threshold never shrinks."""
    def __init__(self, voters, *, members=LEGACY_MEMBERS):
        # Legacy callers can supply just the reachable subset of the original pool.
        # The runtime always passes the complete configured membership explicitly.
        self.members = membership(members)
        self.required = majority(len(self.members))
        self.peers = {p.name:p for p in voters}
        if len(self.peers)!=len(voters) or not set(self.peers).issubset(self.members):
            raise ValueError('Peer list contains an unknown or duplicate member')
        self._dispatch_lock = threading.Lock()

    def _votes(self, operation, *args):
        if len(self.peers)<self.required or args[0].owner not in self.members:
            return
        for name in sorted(self.peers):
            try:
                yield getattr(self.peers[name],operation)(*args)
            except (OSError,sqlite3.OperationalError):
                continue

    def acquire(self, grant):
        counts = Counter()
        conflicts = 0
        if grant.owner not in self.members:
            raise ConflictingTurn('Unknown execution node')
        if len(self.peers) < self.required:
            raise NoQuorum(f'Execution requires {self.required} of {len(self.members)} configured nodes')
        for name in sorted(self.peers):
            try:
                voted = self.peers[name].vote(grant)
            except ConflictingTurn:
                conflicts += 1
            except (OSError,sqlite3.OperationalError):
                continue
            else:
                counts[voted] += 1
        for candidate, votes in counts.items():
            if votes >= self.required:
                return candidate
        if conflicts:
            raise ConflictingTurn('Resolve the previous turn before submitting again')
        raise NoQuorum('No majority on turn ownership')

    def confirm(self, grant):
        return sum(self._votes('confirm',grant))>=self.required

    def start(self, grant):
        # Each invocation uses a new nonce. After a crash the previous nonce
        # cannot be reused to obtain a second permission to send.
        with self._dispatch_lock:
            nonce = secrets.token_hex(16)
            return sum(self._votes('start',grant,nonce))>=self.required

    def finish(self, grant, outcome):
        if sum(self._votes('finish',grant,outcome))<self.required:
            raise NoQuorum('Cannot release this task without majority confirmation')
