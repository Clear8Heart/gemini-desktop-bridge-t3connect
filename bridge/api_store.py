"""Local SQLite turn ledger for Gemini Bridge 0.3 API entrypoints.

Implements per-client turn registration, caller-scoped idempotency, single-open-turn
session binding with continuation tracking, conditional atomic status transitions
with monotonic per-turn event logs, and restart-safe open-turn queries
(docs/0.3/api.md, ADR 0011, ADR 0013).
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import stat
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple, TypeVar

from api_membership import turn_prefix

INITIAL_STATUS = "queued"
TERMINAL_STATUSES: FrozenSet[str] = frozenset({"completed", "failed", "cancelled"})
HOLD_OCCUPANCY_STATUSES: FrozenSet[str] = frozenset({"verifying_delivery", "needs_input"})

_STATUS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}\Z")
_RESERVED_FIELDS: FrozenSet[str] = frozenset({
    "turn_id", "client", "session_id", "continue_from_task_id",
    "key", "idempotency_key", "fingerprint", "seq",
})
_LOCK_RETRIES = 24
_T = TypeVar("_T")

_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS turns ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL UNIQUE, "
    "client TEXT NOT NULL, idempotency_key TEXT, fingerprint TEXT NOT NULL, "
    "session_id TEXT, model TEXT, node TEXT, "
    "status TEXT NOT NULL, is_open INTEGER NOT NULL CHECK (is_open IN (0, 1)), "
    "continue_from_task_id TEXT, fields_json TEXT NOT NULL DEFAULT '{}', "
    "last_seq INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL, "
    "UNIQUE (client, idempotency_key))",
    "CREATE TABLE IF NOT EXISTS pending_release(turn_id TEXT PRIMARY KEY REFERENCES turns(turn_id))",
    "CREATE TABLE IF NOT EXISTS queued_inputs(turn_id TEXT PRIMARY KEY REFERENCES turns(turn_id) ON DELETE CASCADE, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS instructions(parent TEXT REFERENCES turns(turn_id) ON DELETE CASCADE, "
    "message_id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(parent, message_id))",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_turns_open_session "
    "ON turns(client, session_id) WHERE session_id IS NOT NULL AND is_open = 1",
    "CREATE INDEX IF NOT EXISTS idx_turns_session_history "
    "ON turns(client, session_id, status, id DESC) WHERE session_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_turns_is_open ON turns(is_open, id ASC) WHERE is_open = 1",
    "CREATE TABLE IF NOT EXISTS turn_events ("
    "turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE, "
    "seq INTEGER NOT NULL CHECK (seq >= 1), status TEXT NOT NULL, "
    "payload_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, "
    "PRIMARY KEY (turn_id, seq))",
)


def _require_token(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > 512:
        raise ValueError(f"Invalid {field}.")
    return value


def _optional_token(value: Any, field: str) -> Optional[str]:
    return None if value is None else _require_token(value, field)


def _require_status(value: Any) -> str:
    if not isinstance(value, str) or not _STATUS_RE.fullmatch(value):
        raise ValueError(f"Invalid turn status: {value!r}.")
    return value


def _normalize_expected(expected: Any) -> FrozenSet[str]:
    if isinstance(expected, (str, bytes)) or not isinstance(expected, Iterable):
        raise ValueError("expected must be a collection of status strings.")
    out: List[str] = []
    for item in expected:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ValueError(f"Invalid expected status: {item!r}.")
        out.append(item)
    return frozenset(out)


def _validate_fields(fields: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    for key in fields:
        if not isinstance(key, str) or not key or "\x00" in key or key in _RESERVED_FIELDS:
            raise ValueError(f"Invalid or immutable update field: {key!r}.")
    if "model" in fields:
        _optional_token(fields["model"], "model")
    if "node" in fields:
        _optional_token(fields["node"], "node")
    if "ownership_version" in fields:
        ver = fields["ownership_version"]
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
            raise ValueError("ownership_version must be a positive integer.")
    try:
        return dict(fields), json.dumps(fields, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Fields must be JSON-serializable: {exc}") from exc


def _tighten_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.is_symlink():
            raise ValueError(f"Refusing symlinked SQLite sidecar: {sidecar}")
        if sidecar.exists():
            with contextlib.suppress(OSError):
                os.chmod(sidecar, 0o600)


def _prepare_private_db(db_path: Path) -> None:
    if str(db_path) in ("", ".", ":memory:") or db_path.is_symlink() or db_path.is_dir():
        raise ValueError(f"Invalid database path: {db_path}")
    parent, missing = db_path.parent, []
    cur = parent
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for d in reversed(missing):
        if d.is_symlink():
            raise ValueError(f"Refusing symlinked directory: {d}")
        with contextlib.suppress(FileExistsError):
            os.mkdir(d, 0o700)
            os.chmod(d, 0o700)
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError(f"Invalid parent directory: {parent}")
    try:
        fd = os.open(str(db_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise ValueError(f"Invalid database path: {db_path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Database path is not a regular file: {db_path}")
        if (st.st_mode & 0o777) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    _tighten_sidecars(db_path)


def _build_turn(
    tid: str, cid: str, sid: Optional[str], mdl: Optional[str],
    nde: Optional[str], st: str, cont: Optional[str], extra: Dict[str, Any],
) -> Dict[str, Any]:
    turn = dict(extra)
    turn.update({
        "turn_id": tid, "client": cid, "session_id": sid,
        "model": mdl, "node": nde, "status": st, "continue_from_task_id": cont,
    })
    return turn


def _row_to_turn(r: sqlite3.Row) -> Dict[str, Any]:
    raw = json.loads(r["fields_json"])
    return _build_turn(
        r["turn_id"], r["client"], r["session_id"], r["model"],
        r["node"], r["status"], r["continue_from_task_id"], raw if isinstance(raw, dict) else {},
    )


def _row_to_event(r: sqlite3.Row) -> Dict[str, Any]:
    raw = json.loads(r["payload_json"])
    ev = dict(raw) if isinstance(raw, dict) else {}
    ev.update({"seq": int(r["seq"]), "status": r["status"], "turn_id": r["turn_id"]})
    return ev


class Store:
    """Local SQLite ledger for API Bridge 0.3 turns and monotonic turn events."""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, (Path, os.PathLike, str)) or not str(path).strip() or "\x00" in str(path):
            raise ValueError("path must be a non-empty filesystem path.")
        self.path = Path(path)
        self._lock = threading.Lock()
        _prepare_private_db(self.path)
        self._tx(lambda c: [c.execute(s) for s in _SCHEMA_SQL], write=True, wal=True)
        _tighten_sidecars(self.path)

    def _connect(self) -> sqlite3.Connection:
        if self.path.is_symlink():
            raise ValueError(f"Refusing symlinked database path: {self.path}")
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _tx(self, fn: Callable[[sqlite3.Connection], _T], *, write: bool = False, wal: bool = False) -> _T:
        with (self._lock if write else contextlib.nullcontext()):
            for attempt in range(_LOCK_RETRIES):
                conn: Optional[sqlite3.Connection] = None
                try:
                    conn = self._connect()
                    if wal:
                        conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    try:
                        res = fn(conn)
                        conn.execute("COMMIT")
                        return res
                    except Exception:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("ROLLBACK")
                        raise
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" not in msg and "busy" not in msg) or attempt + 1 >= _LOCK_RETRIES:
                        raise
                    time.sleep(min(0.05, 0.002 * (2 ** min(attempt, 4))) + random.uniform(0.0, 0.004))
                finally:
                    if conn is not None:
                        conn.close()
            raise RuntimeError("Lock retry exhausted.")

    def create(
        self, client: str, key: Optional[str], fingerprint: str,
        session_id: Optional[str], model: Optional[str] = None, node: Optional[str] = None,
        *, proposed_id=None, queued_input=None,
    ) -> Tuple[Dict[str, Any], bool]:
        cid, ikey = _require_token(client, "client"), _optional_token(key, "key")
        fp, sid = _require_token(fingerprint, "fingerprint"), _optional_token(session_id, "session_id")
        mdl, nde = _optional_token(model, "model"), _optional_token(node, "node")

        def op(conn: sqlite3.Connection) -> Tuple[Dict[str, Any], bool]:
            if ikey is not None:
                row = conn.execute(
                    "SELECT turn_id, client, session_id, model, node, "
                    "fingerprint, status, continue_from_task_id, fields_json "
                    "FROM turns WHERE client = ? AND idempotency_key = ?", (cid, ikey),
                ).fetchone()
                if row is not None:
                    if row["fingerprint"] != fp:
                        raise ValueError(f"Idempotency key {ikey!r} fingerprint mismatch.")
                    return _row_to_turn(row), False
            cont: Optional[str] = None
            if sid is not None:
                if conn.execute(
                    "SELECT 1 FROM turns WHERE client = ? AND session_id = ? AND is_open = 1 LIMIT 1", (cid, sid),
                ).fetchone() is not None:
                    raise ValueError(f"Session {sid!r} already has an unfinished turn.")
                prev = conn.execute(
                    "SELECT turn_id FROM turns WHERE client = ? AND session_id = ? AND status = 'completed' "
                    "ORDER BY id DESC LIMIT 1", (cid, sid),
                ).fetchone()
                if prev is not None:
                    cont = prev["turn_id"]
            tid, now = proposed_id or f"turn_{secrets.token_hex(12)}", time.time()
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', tid):
                raise ValueError('Invalid proposed turn ID')
            try:
                conn.execute(
                    "INSERT INTO turns (turn_id, client, idempotency_key, fingerprint, session_id, "
                    "model, node, status, is_open, continue_from_task_id, "
                    "fields_json, last_seq, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, '{}', 1, ?, ?)",
                    (tid, cid, ikey, fp, sid, mdl, nde, INITIAL_STATUS, cont, now, now),
                )
                conn.execute(
                    "INSERT INTO turn_events (turn_id, seq, status, payload_json, created_at) VALUES (?, 1, ?, '{}', ?)",
                    (tid, INITIAL_STATUS, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Turn creation conflict: {exc}") from exc
            if queued_input is not None:
                conn.execute('INSERT INTO queued_inputs VALUES(?,?)',(tid,json.dumps(queued_input,ensure_ascii=False)))
            return _build_turn(tid, cid, sid, mdl, nde, INITIAL_STATUS, cont, {}), True

        return self._tx(op, write=True)

    def queued_input(self, tid):
        def read(db):
            row = db.execute('SELECT payload FROM queued_inputs WHERE turn_id=?',(tid,)).fetchone()
            return json.loads(row[0]) if row else None
        return self._tx(read)

    def steer(self, client, tid, text, message_id):
        def add(db):
            row=db.execute('SELECT status,last_seq FROM turns WHERE client=? AND turn_id=?',(client,tid)).fetchone()
            if not row:
                raise KeyError(tid)
            previous=db.execute('SELECT body FROM instructions WHERE parent=? AND message_id=?',(tid,message_id)).fetchone()
            if previous:
                if previous[0]!=text:
                    raise ValueError('Instruction ID already used')
                return
            if row['status'] not in ('running','queued','needs_input'):
                raise ValueError('No active turn for this instruction')
            if db.execute('SELECT COUNT(*) FROM instructions WHERE parent=?',(tid,)).fetchone()[0]>=16:
                raise ValueError('Instruction queue full')
            db.execute('INSERT INTO instructions VALUES(?,?,?)',(tid,message_id,text))
            seq=row['last_seq']+1
            db.execute('UPDATE turns SET last_seq=? WHERE turn_id=?',(seq,tid))
            db.execute('INSERT INTO turn_events VALUES(?,?,?,?,?)',(tid,seq,row['status'],
                       json.dumps({'type':'turn.steer_queued','message_id':message_id}),time.time()))
        self._tx(add,write=True)

    def grant(self, turn):
        from api_grants import Grant
        def read(conn):
            row = conn.execute('SELECT client,session_id,idempotency_key,fingerprint,turn_id,node FROM turns '
                               'WHERE client=? AND turn_id=?', (turn['client'],turn['turn_id'])).fetchone()
            if not row:
                raise KeyError(turn['turn_id'])
            key = 'key:'+row[2] if row[2] else 'turn:'+row[4]
            return Grant(row[0],row[1],key,row[3],row[4],row[5])
        return self._tx(read)

    def lookup(self, client, key, fingerprint):
        """Find a retry even when the current model directory or capacity changed."""
        def op(conn):
            row = conn.execute('SELECT * FROM turns WHERE client=? AND idempotency_key=?',
                               (client, key)).fetchone()
            if row is None:
                return None
            if row['fingerprint'] != fingerprint:
                raise ValueError('Idempotency key mismatch')
            return _row_to_turn(row)
        return self._tx(op)

    def latest(self, client, session_id):
        def op(conn):
            row = conn.execute("SELECT * FROM turns WHERE client=? AND session_id=? AND status='completed' "
                               "ORDER BY id DESC LIMIT 1", (client, session_id)).fetchone()
            return _row_to_turn(row) if row else None
        return self._tx(op)

    def get(self, client: str, turn_id: str) -> Dict[str, Any]:
        if not isinstance(client, str) or not isinstance(turn_id, str) or "\x00" in client or "\x00" in turn_id:
            raise KeyError(turn_id)

        def op(conn: sqlite3.Connection) -> Dict[str, Any]:
            row = conn.execute(
                "SELECT turn_id, client, session_id, model, node, status, continue_from_task_id, fields_json "
                "FROM turns WHERE turn_id = ? AND client = ?", (turn_id, client),
            ).fetchone()
            if row is None:
                raise KeyError(turn_id)
            return _row_to_turn(row)

        return self._tx(op)

    def update(
        self, client: str, turn_id: str, expected: Iterable[str], status: str, *, release_pending=False, **fields: Any,
    ) -> Dict[str, Any]:
        exp, st = _normalize_expected(expected), _require_status(status)
        clean, ev_json = _validate_fields(fields)
        if (not isinstance(client, str) or not isinstance(turn_id, str)
                or not client.strip() or not turn_id.strip() or "\x00" in client or "\x00" in turn_id):
            raise KeyError(turn_id)

        def op(conn: sqlite3.Connection) -> Dict[str, Any]:
            row = conn.execute(
                "SELECT turn_id, client, session_id, model, node, status, continue_from_task_id, fields_json, last_seq "
                "FROM turns WHERE turn_id = ? AND client = ?", (turn_id, client),
            ).fetchone()
            if row is None:
                raise KeyError(turn_id)
            cur_st = row["status"]
            if cur_st in TERMINAL_STATUSES or cur_st not in exp:
                raise ValueError(f"Status conflict on {turn_id!r}: {cur_st!r} not in {sorted(exp)!r}.")
            extra = json.loads(row["fields_json"])
            extra = extra if isinstance(extra, dict) else {}
            if "ownership_version" in clean and "ownership_version" in extra:
                prev_v = extra["ownership_version"]
                if isinstance(prev_v, int) and not isinstance(prev_v, bool) and clean["ownership_version"] < prev_v:
                    raise ValueError("Superseded ownership_version.")
            new_model = clean["model"] if "model" in clean else row["model"]
            new_node = clean["node"] if "node" in clean else row["node"]
            for k, v in clean.items():
                if k not in ("model", "node"):
                    extra[k] = v
            if cur_st=='queued' and st!='queued':
                conn.execute('DELETE FROM queued_inputs WHERE turn_id=?',(turn_id,))
            instructions = []
            if st in TERMINAL_STATUSES:
                instructions = conn.execute('SELECT body FROM instructions WHERE parent=? ORDER BY rowid',(turn_id,)).fetchall()
                conn.execute('DELETE FROM instructions WHERE parent=?',(turn_id,))
            if instructions:
                event = json.loads(ev_json)
                if st=='completed':
                    followup = turn_prefix(new_node)+secrets.token_hex(12)
                    event['next_turn_id'] = extra['next_turn_id'] = followup
                else:
                    event['discarded_instructions'] = extra['discarded_instructions'] = len(instructions)
                event_json = json.dumps(event,ensure_ascii=False)
            else:
                event_json = ev_json
            is_open, seq, now = (0 if st in TERMINAL_STATUSES else 1), int(row["last_seq"]) + 1, time.time()
            cur = conn.execute(
                "UPDATE turns SET model = ?, node = ?, status = ?, is_open = ?, fields_json = ?, last_seq = ?, updated_at = ? "
                "WHERE turn_id = ? AND client = ? AND status = ?",
                (new_model, new_node, st, is_open, json.dumps(extra, ensure_ascii=False, allow_nan=False), seq, now, turn_id, client, cur_st),
            )
            if cur.rowcount != 1:
                raise ValueError(f"Concurrent conflict on {turn_id!r}.")
            conn.execute(
                "INSERT INTO turn_events (turn_id, seq, status, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (turn_id, seq, st, event_json, now),
            )
            if instructions and st=='completed':
                payload = {'session_id':row['session_id'],'model':new_model,'environment':new_node,
                           'parts':[{'type':'text','text':'\n\n'.join(x[0] for x in instructions)}]}
                conn.execute('''INSERT INTO turns(turn_id,client,session_id,model,node,continue_from_task_id,
                             fingerprint,status,is_open,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'queued',1,?,?)''',
                             (followup,client,row['session_id'],new_model,new_node,turn_id,'steer:'+turn_id,now,now))
                conn.execute('INSERT INTO queued_inputs VALUES(?,?)',(followup,json.dumps(payload,ensure_ascii=False)))
                conn.execute('INSERT INTO turn_events VALUES(?,1,?,?,?)',(followup,'queued',json.dumps({'parent':turn_id}),now))
            if release_pending and st in TERMINAL_STATUSES:
                conn.execute('INSERT INTO pending_release VALUES(?)',(turn_id,))
            return _build_turn(turn_id, client, row["session_id"], new_model, new_node, st, row["continue_from_task_id"], extra)

        return self._tx(op, write=True)

    def events(self, client: str, turn_id: str, after: int = 0) -> List[Dict[str, Any]]:
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("after must be a non-negative integer.")
        if not isinstance(client, str) or not isinstance(turn_id, str) or "\x00" in client or "\x00" in turn_id:
            raise KeyError(turn_id)

        def op(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
            if conn.execute("SELECT 1 FROM turns WHERE turn_id = ? AND client = ?", (turn_id, client)).fetchone() is None:
                raise KeyError(turn_id)
            rows = conn.execute(
                "SELECT turn_id, seq, status, payload_json FROM turn_events WHERE turn_id = ? AND seq > ? ORDER BY seq ASC",
                (turn_id, after),
            ).fetchall()
            return [_row_to_event(r) for r in rows]

        return self._tx(op)

    def releases(self):
        return self._tx(lambda db: [dict(row) for row in db.execute(
            'SELECT client, turn_id, status FROM turns JOIN pending_release USING(turn_id)')])

    def released(self, turn_id):
        def remove(db):
            db.execute('DELETE FROM pending_release WHERE turn_id=?',(turn_id,))
        self._tx(remove, write=True)

    def open_turns(self) -> List[Dict[str, Any]]:
        def op(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
            rows = conn.execute(
                "SELECT turn_id, client, session_id, model, node, status, continue_from_task_id, fields_json "
                "FROM turns WHERE is_open = 1 ORDER BY id ASC"
            ).fetchall()
            return [_row_to_turn(r) for r in rows]

        return self._tx(op)
