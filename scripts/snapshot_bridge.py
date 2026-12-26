#!/usr/bin/env python3
"""Take a host-local pre-migration snapshot without stopping Bridge services."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time


def sqlite_copy(source, target):
    deadline = time.monotonic() + 90
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('SQLite backup timed out')
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as live, sqlite3.connect(target) as copy:
        live.backup(copy, pages=256, progress=progress)
        if copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Database integrity check failed')
        tables = copy.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        counts = {name: copy.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
                  for (name,) in tables}
    live.close()
    copy.close()
    return counts


def digest(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def snapshot(home):
    support = home / 'Library/Application Support/Gemini Desktop Bridge'
    app = home / 'Applications/Gemini Bridge.app'
    installed = json.loads((support / 'bridge-release.json').read_text())
    resources = app / 'Contents/Resources'
    if installed != json.loads((resources / 'manifest.json').read_text()):
        raise RuntimeError('Inconsistent release manifests')
    backups = home / 'Library/Application Support/Gemini Bridge Snapshots'
    backups.mkdir(mode=0o700, exist_ok=True)
    if backups.is_symlink() or backups.stat().st_mode & 0o077:
        raise PermissionError('Snapshot root must be private')
    dst = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=backups))
    index = dict(host=installed['host'], release=installed['release'], files={}, links={}, databases={})
    def collect(src):
        rel = str(src.relative_to(home))
        target = dst / rel
        if src.is_symlink():
            index['links'][rel] = os.readlink(src)
            if not src.is_file():
                return
        if src.is_dir():
            for child in src.iterdir():
                collect(child)
        elif src.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            if src.suffix in ('.db', '.sqlite3', '.sqlite') and src.stat().st_size:
                index['databases'][rel] = sqlite_copy(src, target)
            else:
                shutil.copy2(src, target)
                if digest(src) != digest(target):
                    raise RuntimeError('Source changed during snapshot: ' + rel)
            index['files'][rel] = digest(target)
    for file in support.iterdir():
        if file.name.startswith(('daemon-call-', 'daemon-readonly', 'before-', 'backup-', 'unified-backups')):
            continue
        if file.name == 'api-v3' and file.is_dir():
            if file.is_symlink():
                raise ValueError('Unexpected API data link')
            for entry in file.iterdir():
                if entry.is_symlink():
                    raise ValueError('Unexpected API file link')
                if entry.is_file() and (entry.name == 'bridge.toml' or entry.suffix in
                                        ('.json', '.key', '.pem', '.sqlite3', '.sqlite', '.plist')):
                    collect(entry)
            continue
        if file.is_dir() and file.name not in ('profiles', 'thread-mirror', 'acp-attachments', 'conversation-pins', 'superagent', 'goals'):
            continue
        if file.name.endswith(('-wal', '-shm', '-journal', '.lock', '.log', '.sock')):
            continue
        collect(file)
    for file in (home / 'Library/LaunchAgents').glob('*gemini*bridge*.plist'):
        collect(file)
    for rel in ('.t3/userdata/settings.json', '.local/share/gemini-mcp/terminal-bridge/host-config.json',
                '.claude-server-commander/config.json', '.gemini-allow.conf'):
        if (home / rel).is_file():
            collect(home / rel)
    shutil.copytree(app, dst / app.name, symlinks=True)
    subprocess.run(['codesign', '--verify', '--strict', '--deep', dst / app.name], check=True, timeout=60)
    if digest(dst / app.name / 'Contents/Resources/terminal.tgz') != installed['terminalArchive']:
        raise RuntimeError('Incorrect terminal archive')
    (dst / 'snapshot.json').write_text(json.dumps(index, sort_keys=True, indent=2))
    print(index['host'], index['release'], dst.name, 'files', len(index['files']), 'databases', len(index['databases']),
          'rows', {k:v for tables in index['databases'].values() for k,v in tables.items() if k in ('task','conversation','goal','sticky_routes')})


if __name__ == '__main__':
    os.umask(0o077)
    snapshot(Path.home())
