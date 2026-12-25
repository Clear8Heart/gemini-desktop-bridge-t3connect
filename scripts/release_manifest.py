"""Release contract shared by the builder and the isolated, bundled installer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import zipfile

BUILTIN_HOSTS = {
    'deemac': ('arm64', '26CBECF56A8BAB8F2BA25F35E22E9FBAA8CA8904'),
    'lamac': ('arm64', '6AF8064DEE162F8D917FE2DD0D0F1DC702BDA4EE'),
    'win-mac': ('x86_64', '9F5D879511021CA3A5EF37E26A06B395C7B2F3F6'),
}
# A custom build appends a single-host binding to the installer copy only.
HOSTS = BUILTIN_HOSTS
DESKTOP_ID = 'local.gemini.desktop.bridge'
TERMINAL_ID = 'io.desktopacp.terminal-host'
LOCAL = ('api_server.py', 'policy_shim.py', 'superagent_slash.py')
EXCLUDED = (*LOCAL, 'local_tools.py', 'tools_server.py')
INSTALLERS = ('install_unified.py', 'release_manifest.py', 'release_backup.py')
PYTHON = Path('Contents/Resources/python/bin/python3')
EXECUTABLES = {'acp.py', 'acp_pool.py', 'remote_acp.py', 'doctor.py', 'server.py',
               'gemini_watchdog.py', 'bridge_status.py', 'superagent_memguard.py'}
COMMAND = '安装 Gemini Bridge.command'
ARCHIVE_MANIFEST = 'Gemini Bridge.app/Contents/Resources/manifest.json'


def sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def tree_hash(root):
    """Hash relative names, contents, modes and link text without following links."""
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError('Invalid directory: ' + root.name)
    digest = hashlib.sha256()
    def visit(directory):
        for path in sorted(directory.iterdir()):
            if path.is_symlink():
                value = os.readlink(path)
            elif path.is_file():
                value = sha(path)
            elif path.is_dir():
                value = None
                visit(path)
            else:
                raise RuntimeError('Unexpected file type: ' + path.name)
            digest.update(json.dumps([str(path.relative_to(root)), path.lstat().st_mode, value]).encode())
    visit(root)
    return digest.hexdigest()


def inventories(directory):
    managed, optional = {}, {}
    for path in sorted(directory.iterdir()):
        if (not path.is_file() or path.is_symlink() or path.name in EXCLUDED or
                not re.fullmatch(r'[a-z][a-z0-9_]*\.py|tasks\.json', path.name)):
            raise RuntimeError('Unexpected bundled module: ' + path.name)
        # API modules ship only inside the signed bundle. No API service is registered.
        target = optional if path.name.startswith('api_') else managed
        target[path.name] = sha(path)
    required = {'acp.py', 'acp_pool.py', 'remote_acp.py', 'server.py', 'doctor.py',
                'bridge_status.py', 'gemini_watchdog.py', 'tasks.json'}
    if not required <= managed.keys():
        raise RuntimeError('Incomplete Bridge runtime')
    return managed, optional


def build_hosts(host, arch=None, identity=None):
    """Resolve explicit build inputs only. Never learn a signer from a release."""
    if host in BUILTIN_HOSTS:
        if arch is not None or identity is not None:
            raise ValueError('Cannot override a built-in host')
        return BUILTIN_HOSTS
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,47}', host) or '..' in host or
            host.lower() == 'auto' or host.lower() in BUILTIN_HOSTS):
        raise ValueError('Invalid or reserved host name')
    if arch not in ('arm64', 'x86_64') or not re.fullmatch(r'[0-9a-fA-F]{40}', identity or ''):
        raise ValueError('Custom host requires --arch and a 40-hex-digit --signing-sha1')
    identity = identity.upper()
    if any(identity == leaf for _, leaf in BUILTIN_HOSTS.values()):
        raise ValueError('Cannot reuse a built-in signing identity')
    return {host: (arch, identity)}


def host_identity(host, hosts=None):
    trusted = HOSTS if hosts is None else hosts
    if not isinstance(host, str) or host not in trusted:
        raise RuntimeError('Host not trusted by this installer')
    return trusted[host]


def check_host(meta, host, hosts=None):
    arch, identity = host_identity(host, hosts)
    daemon = 'local.gemini-desktop-bridge.' + ('native' if host == 'win-mac' else 'allow')
    if tuple(meta.get(key) for key in ('host', 'arch', 'signing', 'daemon')) != (host, arch, identity, daemon):
        raise RuntimeError('Wrong host, architecture, signer or daemon')


def signature_requirement(host, hosts=None, bundle_id='io.desktopacp.bridge-console'):
    _, identity = host_identity(host, hosts)
    return f'identifier "{bundle_id}" and certificate leaf = H"{identity}"'


def write_release(out, package, app, meta, hosts=None):
    """Publish the printed pin independently of the artifacts being verified."""
    check_host(meta, meta['host'], hosts)
    receipt = {k: meta[k] for k in ('host', 'arch', 'version', 'build', 'release', 'signing', 'daemon')}
    receipt.update(schema=1, archive=package.name, sha256=sha(package),
                   manifestSha256=sha(app/'Contents/Resources/manifest.json'))
    check_archive(package, receipt, meta['host'], hosts)
    path = out/'release.json'
    path.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
    (out/'SHA256SUMS.txt').write_text(receipt['sha256'] + '  ' + package.name + '\n' + sha(path) + '  release.json\n')
    return sha(path)


def verify_release(path, trusted_sha256, host):
    """Verify a complete offline ZIP against an independently trusted release.json digest."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != trusted_sha256:
        raise RuntimeError('Untrusted release manifest')
    receipt = json.loads(raw)
    check_host(receipt, host)
    name = receipt['archive']
    if receipt['schema'] != 1 or Path(name).name != name or not name.endswith('.zip'):
        raise RuntimeError('Invalid release archive')
    archive = path.parent/name
    if archive.is_symlink() or not archive.is_file() or sha(archive) != receipt['sha256']:
        raise RuntimeError('Damaged release archive')
    check_archive(archive, receipt, host)
    return receipt


def check_archive(archive, receipt, host, hosts=None):
    with zipfile.ZipFile(archive) as package:
        names = package.namelist()
        if names.count(ARCHIVE_MANIFEST) != 1 or names.count(COMMAND) != 1:
            raise RuntimeError('Incomplete or ambiguous release archive')
        manifest = package.read(ARCHIVE_MANIFEST)
    if hashlib.sha256(manifest).hexdigest() != receipt['manifestSha256']:
        raise RuntimeError('Archived manifest differs from release')
    meta = json.loads(manifest)
    check_host(meta, host, hosts)
    if any(meta[key] != receipt[key] for key in ('version', 'build', 'release')):
        raise RuntimeError('Mismatched archive version')
