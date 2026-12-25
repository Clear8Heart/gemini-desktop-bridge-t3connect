"""Immutable local rollback snapshots. Store their receipts outside the payload."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from release_manifest import sha, tree_hash


def private(directory):
    directory.mkdir(exist_ok=True, mode=0o700)
    info = directory.lstat()
    if (directory.is_symlink() or not directory.is_dir() or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise RuntimeError('Backup directory must be private')


def fingerprint(path):
    if path.is_symlink():
        raise RuntimeError('Unexpected link: ' + path.name)
    if not path.exists():
        return None
    if not path.is_file():
        raise RuntimeError('Unexpected file type: ' + path.name)
    return [sha(path), path.stat().st_mode]


def file_state(paths):
    return {key: fingerprint(path) for key, path in paths.items()}


def snapshot(root, apps, paths, plan, verify_app):
    private(root)
    private(root/'.verified')
    backup = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=root))
    files = backup/'files'
    files.mkdir()
    before = file_state(paths)
    for key, path in paths.items():
        if before[key] is not None:
            shutil.copy2(path, files/key)
    if before != file_state({key: files/key for key in paths}):
        raise RuntimeError('Files changed during backup')
    bundles = {}
    for app in apps:
        if app.is_symlink():
            raise RuntimeError('Unexpected application link')
        if app.exists():
            dest = backup/app.name
            shutil.copytree(app, dest, symlinks=True)
            verify_app(dest)
            bundles[app.name] = tree_hash(dest)
            if bundles[app.name] != tree_hash(app):
                raise RuntimeError('Application changed during backup')
    plan = dict(plan, created_ns=time.time_ns(), before=before, apps=bundles)
    (backup/'plan.json').write_text(json.dumps(plan, sort_keys=True, indent=2))
    receipt = {'digest': tree_hash(backup), 'host': plan['host'], 'committed': False}
    _write_receipt(backup, receipt)
    return backup


def _write_receipt(backup, receipt):
    target = backup.parent/'.verified'/backup.name
    with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as f:
        json.dump(receipt, f)
    Path(f.name).replace(target)


def verified(root, backup, host, committed=True):
    if (backup.parent != root or backup.is_symlink() or backup.name.startswith('.')
            or (root/'.verified').is_symlink() or root.is_symlink()):
        raise RuntimeError('Use a local Bridge backup directory')
    path = root/'.verified'/backup.name
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('Missing backup receipt')
    receipt = json.loads(path.read_text())
    if (receipt['host'] != host or (committed and not receipt['committed'])
            or tree_hash(backup) != receipt['digest']):
        raise RuntimeError('Unverified or mismatched backup')
    plan = json.loads((backup/'plan.json').read_text())
    if plan['host'] != host:
        raise RuntimeError('Wrong backup host')
    return plan, receipt


def mark(backup, receipt, **state):
    _write_receipt(backup, dict(receipt, **state))


def commit(backup, host, paths):
    plan, receipt = verified(backup.parent, backup, host, committed=False)
    if file_state(paths) != plan['after']:
        raise RuntimeError('Installed files changed before commit')
    mark(backup, receipt, committed=True)


def retain_three(root, host):
    """Never count or remove unindexed, foreign, incomplete or damaged snapshots."""
    valid = []
    for path in (root/'.verified').iterdir():
        backup = root/path.name
        try:
            plan, receipt = verified(root, backup, host)
            if not receipt.get('restoring'):
                valid.append((int(plan['created_ns']), backup))
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            continue
    for _, backup in sorted(valid, reverse=True)[3:]:
        verified(root, backup, host)
        shutil.rmtree(backup)
        (root/'.verified'/backup.name).unlink()
