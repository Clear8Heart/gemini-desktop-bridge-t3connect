"""Private, client-owned API files. Names supplied by clients are metadata only."""
from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import unicodedata

MAX_FILE_BYTES = 10 * 1024 * 1024
_FILE_ID = re.compile(r'file_[0-9a-f]{32}')
_MIME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9!#$&^_.+-]{0,63}/[a-zA-Z0-9][a-zA-Z0-9!#$&^_.+-]{0,126}')
_DAY = 86400


class FileTooLarge(ValueError):
    http_status = 413
    code = 'payload_too_large'


def _validate(name, mime):
    if not isinstance(name, str) or not isinstance(mime, str) or not _MIME.fullmatch(mime):
        raise ValueError('A filename and valid MIME type are required.')
    leaf = unicodedata.normalize('NFKC', name)
    if (not leaf or leaf.startswith('.') or leaf.strip() != leaf or leaf.endswith('.')
            or any(c in '/\\:*?"<>|' or unicodedata.category(c).startswith('C') for c in leaf)
            or len(name.encode()) > 180):
        raise ValueError('Invalid filename.')


def _check_turn(turn_id):
    if not isinstance(turn_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', turn_id):
        raise ValueError('Invalid turn ID.')


def _pin_prefix(client, turn_id):
    _check_turn(turn_id)
    return 'pin_' + hashlib.sha256(json.dumps([client, turn_id]).encode()).hexdigest() + '_'


class FileStore:
    def __init__(self, root: Path, *, clock=time.time):
        self.root = root.absolute()
        self.clock = clock
        # macOS exposes its system temp directories through these aliases.
        if sys.platform == 'darwin' and self.root.parts[1:2] in (('tmp',), ('var',)):
            self.root = Path('/private').joinpath(*self.root.parts[1:])
        if '..' in self.root.parts or self.root.resolve() != self.root:
            raise ValueError('File storage requires a directory without symbolic links.')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._identity = self.root.lstat()
        if (not stat.S_ISDIR(self._identity.st_mode) or self._identity.st_uid != os.geteuid()
                or self._identity.st_mode & 0o077):
            raise ValueError('A private file storage directory is required.')
        self.cleanup()

    @contextmanager
    def _directory(self):
        # Pin the directory for the whole operation, including checks and unlink.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(os.fstat(fd), self._identity):
                raise ValueError('File storage directory changed.')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)

    def upload(self, client, body):
        fields = body.copy()

        def take(*keys):
            for key in keys:
                if key in fields:
                    return fields.pop(key)
            raise ValueError('Expected filename, mime_type and base64 data.')

        name = take('filename', 'name')
        mime = take('mime_type', 'mime', 'mimeType')
        encoded = take('data', 'data_base64', 'base64')
        if fields or not isinstance(encoded, str):
            raise ValueError('Unsupported upload fields or data.')
        if len(encoded) > 4 * ((MAX_FILE_BYTES + 2) // 3):
            raise FileTooLarge('Attachment exceeds the size limit.')
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError('Invalid base64 data.') from exc
        return self._save(client, None, name, mime, data)

    def publish(self, client, turn_id, name, mime, data: bytes):
        _check_turn(turn_id)
        return self._save(client, turn_id, name, mime, data)

    def _save(self, client, turn_id, name, mime, data):
        if not isinstance(client, str) or not client.strip():
            raise ValueError('A client identity is required.')
        _validate(name, mime)
        if not isinstance(data, bytes) or not data:
            raise ValueError('Non-empty file bytes are required.')
        if len(data) > MAX_FILE_BYTES:
            raise FileTooLarge('File exceeds the size limit.')
        now = self.clock()
        if now >= self._next_cleanup:
            self.cleanup()
        file_id = 'file_' + secrets.token_hex(16)
        meta = {'file_id': file_id, 'filename': name, 'mime_type': mime.lower(), 'size': len(data),
                'kind': 'artifact' if turn_id else 'attachment', 'created_at': now,
                'expires_at': now + (30 if turn_id else 7) * _DAY}
        if turn_id:
            meta['turn_id'] = turn_id
        header = json.dumps([client, meta]).encode() + b'\n'
        if len(header) > 8192:
            raise ValueError('File metadata exceeds the size limit.')
        with self._directory() as directory:
            fd = os.open(file_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(header)
                    stream.write(data)
            except Exception:
                os.unlink(file_id, dir_fd=directory)
                raise
        return meta

    @staticmethod
    @contextmanager
    def _open(directory, file_id):
        if not isinstance(file_id, str) or not _FILE_ID.fullmatch(file_id):
            raise KeyError('File not found')
        try:
            fd = os.open(file_id, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise KeyError
                owner, meta = json.loads(stream.readline(8192))
                if meta['file_id'] != file_id:
                    raise KeyError
                yield stream, owner, meta, info.st_nlink
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise KeyError('File not found') from exc

    def _read(self, directory, file_id, client):
        with self._open(directory, file_id) as (stream, owner, meta, _):
            if owner != client or meta['expires_at'] <= self.clock():
                raise KeyError
            _validate(meta['filename'], meta['mime_type'])
            data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) != meta['size'] or not 0 < len(data) <= MAX_FILE_BYTES:
                raise KeyError
            return meta, data

    def download(self, client, file_id):
        with self._directory() as directory:
            return self._read(directory, file_id, client)

    def expand(self, client, parts, turn_id):
        prefix = _pin_prefix(client, turn_id)
        if sum(p['type'] != 'text' for p in parts) > 10:
            raise ValueError('At most ten attachments are supported.')
        result, ids = [], set()
        with self._directory() as directory:
            for part in parts:
                if part['type'] in ('text', 'image'):
                    result.append(part)
                    continue
                if part['type'] != 'file' or set(part) != {'type', 'file_id'}:
                    raise ValueError('Unsupported attachment.')
                file_id = part['file_id']
                meta, data = self._read(directory, file_id, client)
                ids.add(file_id)
                result.append({'type': 'resource', 'resource': {
                    'name': meta['filename'], 'mimeType': meta['mime_type'],
                    'blob': base64.b64encode(data).decode('ascii')}})
            # Hard links are persistent per-turn references, including across restarts.
            created = []
            try:
                for file_id in ids:
                    try:
                        os.link(file_id, prefix + file_id, src_dir_fd=directory,
                                dst_dir_fd=directory, follow_symlinks=False)
                        created.append(prefix + file_id)
                    except FileExistsError:
                        source = os.stat(file_id, dir_fd=directory, follow_symlinks=False)
                        pin = os.stat(prefix + file_id, dir_fd=directory, follow_symlinks=False)
                        if not os.path.samestat(source, pin):
                            raise ValueError('Invalid file reference.')
            except Exception:
                for name in created:
                    os.unlink(name, dir_fd=directory)
                raise
        return result

    def release(self, client, turn_id):
        prefix = _pin_prefix(client, turn_id)
        with self._directory() as directory:
            for name in os.listdir(directory):
                if name.startswith(prefix) and _FILE_ID.fullmatch(name[len(prefix):]):
                    os.unlink(name, dir_fd=directory)

    def cleanup(self, now=None):
        now = self.clock() if now is None else now
        removed = 0
        with self._directory() as directory:
            for name in os.listdir(directory):
                if not _FILE_ID.fullmatch(name):
                    continue
                try:
                    with self._open(directory, name) as (_, owner, meta, links):
                        expired = meta['expires_at'] <= now and links == 1
                except KeyError:
                    continue
                if expired:
                    os.unlink(name, dir_fd=directory)
                    removed += 1
            self._next_cleanup = now + 3600
        return removed
