"""Bounded, read-only Bridge status snapshots. No prompts, credentials or raw logs on the mesh."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import bridge_gate
import image_routing
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import time
import urllib.request

import doctor
import server

HOME = Path.home()
SUPPORT = server.SUPPORT
LEGACY_HOSTS = ('deemac', 'lamac', 'win-mac')
TERMINAL = 'local.gemini-terminal-bridge.host'
WATCHDOG = 'local.gemini-desktop-bridge.watchdog'


config = bridge_gate.read_config


def valid_node(name):
    return (isinstance(name, str) and name.lower() != 'auto' and '..' not in name
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,47}', name) is not None)


def pool_target(row):
    # Match pool_state's default alias, without accepting arbitrary SSH options,
    # usernames, or addresses supplied by a remote snapshot or an API peer.
    hosts = row.get('hosts', [row['id']])
    if isinstance(hosts, str):
        hosts = hosts.split(',')
    if row.get('is_local') or not isinstance(hosts, list) or not hosts:
        return None
    target = hosts[0]
    return target if valid_node(target) and target != 'local' else None


def topology(manifest):
    api_path = SUPPORT / 'api-v3/config.json'
    pool_path = SUPPORT / 'pool.json'
    api, pool = config(api_path), config(pool_path)
    members = api.get('nodes')
    rows = pool.get('nodes')
    by_id = {row['id']: row for row in rows if isinstance(row, dict) and valid_node(row.get('id'))} \
        if isinstance(rows, list) else {}
    pool_local = pool.get('self_node')
    if not valid_node(pool_local):
        pool_local = next((name for name, row in by_id.items()
                           if row.get('is_local') or row.get('hosts') in ('local', ['local'])), None)
    local = pool_local or manifest.get('host')
    targets = {name: pool_target(row) for name, row in by_id.items() if name != pool_local}
    valid_members = {name: row for name, row in members.items()
                     if valid_node(name) and isinstance(row, dict)} \
        if isinstance(members, dict) else {}
    # bootstrap-local creates an API-only membership. It must not erase the
    # independent ACP pool topology shown by the console. Older single-node
    # API configs had no marker, so retain the three-host legacy view when no
    # pool config exists on one of the original hosts.
    api_only = api.get('local_only') is True
    legacy_single_api = (len(valid_members) == 1 and local in valid_members and local in LEGACY_HOSTS
                         and api.get('expected_count') == 1 and api.get('local_only') is not False
                         and valid_members[local].get('address') == '127.0.0.1') or (
                             len(valid_members) == 1 and not by_id and local in LEGACY_HOSTS and api_path.exists())
    use_api_members = bool(valid_members) and not api_only and not legacy_single_api
    if use_api_members:
        if valid_node(api.get('name')):
            local = api['name']
        else:
            targets = {}
        by_id = {name: dict(row, spillover_only=row.get('role') == 'standby')
                 for name, row in valid_members.items()}
    elif not by_id:
        legacy = local in LEGACY_HOSTS and ((not api_path.exists() and not pool_path.exists()) or legacy_single_api)
        by_id = {name: {} for name in (LEGACY_HOSTS if legacy else [local]) if valid_node(name)}
        if legacy:
            targets = {name: name for name in LEGACY_HOSTS}
    routing, allowed = [], {}
    for name, row in by_id.items():
        target = targets.get(name)
        if local in by_id and name != local and target and target not in (local, pool_local):
            allowed[name] = target
        route = dict(host=name, weight=row.get('weight', 1), standby=bool(row.get('spillover_only')),
                     ssh=name in allowed)
        if type(route['weight']) is not int:
            route['weight'] = 1
        for key in ('capacity', 'max_capacity'):
            value = row.get(key, row.get('target_slots') if key == 'capacity' else None)
            if type(value) is int and value > 0:
                route[key] = value
        routing.append(route)
    return local, routing, allowed


def agent(label):
    return config(HOME / 'Library/LaunchAgents' / (label + '.plist'))


def terminal_config():
    return bridge_gate.terminal_config(HOME)


def terminal_health(port):
    start = time.monotonic()
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f'http://127.0.0.1:{port}/health', timeout=1.6) as response:
            data = json.loads(response.read(32768))
        bridge = data.get('bridge') or {}
        ready = (data.get('ok') is True and bridge.get('commanderConnected') is True
                 and not bridge.get('closed') and '/mcp/terminal' in data.get('routes', []))
        return dict(terminal=ready, worker=int(data.get('pid') or 0), calls=int(data.get('inflightCalls') or 0),
                    latency=max(1, round((time.monotonic()-start)*1000)), reconnects=int(bridge.get('reconnectCount') or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return dict(terminal=False, worker=0, calls=0, latency=0, reconnects=0)


def task_summary():
    with server.read_journal() as db:
        if db is None:
            return [], []
        rows = db.execute('''SELECT id, json_extract(item,'$.status'), json_extract(item,'$.phase'),
            json_extract(item,'$.submitted_at'), json_extract(item,'$.acp_delivered'),
            json_extract(item,'$.acp_owner_pid'), json_extract(item,'$.acp_track_detached'),
            active, json_extract(item,'$.expires_at'),json_extract(item,'$.binding_id')
            FROM task WHERE json_extract(item,'$.status') NOT IN ('released','not_submitted','task_failed','timed_out')
            AND (json_extract(item,'$.status') != 'completed' OR json_extract(item,'$.acp_delivered') = 0)
            ORDER BY rowid DESC''').fetchall()
        tasks = []
        for key, state, phase, submitted, delivered, owner, detached, active, expiry, binding in rows:
            if (not active and not binding and not detached and not owner and expiry
                    and expiry <= time.time() and state != 'completed'):
                continue
            age = max(0, int(time.time()-(submitted or time.time())))
            if state == 'completed':
                state = 'pending_sync'
            elif phase == 'user_input_required':
                state = 'waiting'
            elif detached or (owner and not doctor.acp._pid_alive(owner)) or (not owner and age > 120 and key.startswith('acp-')):
                state = 'detached'
            tasks.append(dict(id=key, state=state, age=age, phase=phase or ''))
        recent = db.execute('SELECT task_id,to_status,ts,phase FROM task_events ORDER BY rowid DESC LIMIT 100').fetchall()
    events = []
    seen_events = set()
    for row in recent:
        key = (row[0], row[1] or '', row[3] or '')
        if key in seen_events:
            continue
        seen_events.add(key)
        events.append(dict(id=str(row[0]), state=row[1] or '', age=max(0,int(time.time()-row[2])), phase=row[3] or ''))
        if len(events) >= 12:
            break
    return tasks, events


def loaded(label):
    try:
        return subprocess.run(['/bin/launchctl', 'print', f'gui/{os.getuid()}/{label}'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,timeout=2).returncode == 0
    except (OSError,subprocess.TimeoutExpired):
        return False


def snapshot(manifest, full=False):
    start = time.monotonic()
    label = manifest['daemon']
    port, token = terminal_config()
    terminal = terminal_health(port)
    ping = server.invoke_daemon('ping', 2) or {}
    proc = doctor.check_gemini_process()
    tasks, events = task_summary()
    models = [m['label'] for m in server.read_model_catalog('task') if m.get('available')]
    issues = []
    if not proc.get('running'): issues.append('Gemini 未运行')
    if ping.get('status') != 'ready': issues.append('桌面助手未响应')
    if ping.get('binary_stale'): issues.append('桌面助手需重载')
    window = '未检查'
    if ping.get('allow') == 'accessibility_required':
        issues.append('桌面助手缺少辅助功能权限')
    elif ping.get('status') == 'ready' and proc.get('running'):
        if full:
            health = server.invoke_daemon('health', 4) or {}
            status = health.get('status') or 'daemon_unavailable'
            window = '就绪' if status == 'ready' else str(status)
            if status != 'ready': issues.append('Gemini 窗口未就绪 · ' + window)
        else:
            sidebar = server.invoke_daemon('sidebar-status', 2) or {}
            if sidebar.get('status') == 'ready' and sidebar.get('window_found') is not None:
                window = '已检测到' if sidebar['window_found'] else '未检测到'
                if not sidebar['window_found']:
                    admission = server.invoke_daemon('submit-readiness', 1.5) if ping.get('submission_probe') else None
                    if (admission or {}).get('status') == 'login_required':
                        window = '需要登录'
                        issues.append('请在本机登录 Gemini，已暂停分配新会话')
                    else:
                        issues.append('未检测到 Gemini 窗口')
    if not terminal['terminal']: issues.append('终端工具未连接' if terminal['worker'] else '终端未响应')
    if token == '文件缺失': issues.append('终端配置文件缺失')
    if not loaded(WATCHDOG): issues.append('守护任务未加载')
    if any(t['state'] == 'detached' or (t['state']=='waiting' and t['age']>86400) for t in tasks): issues.append('有待核对的任务')
    if ping.get('ax_backoff_s'): issues.append('辅助功能退避中')
    if full:
        report = doctor.collect_report()
        issues.extend(report['health_reasons'])
        for name, expected in manifest.get('python', {}).items():
            p = SUPPORT / name
            if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != expected:
                issues.append('版本偏差 · ' + name)
    env = agent(WATCHDOG).get('EnvironmentVariables', {})
    threshold = env.get('GEMINI_WATCHDOG_MACLATOR_RSS_ROTATE_MB' if manifest['host']=='win-mac' else 'GEMINI_WATCHDOG_RSS_ROTATE_MB')
    local, routing, _ = topology(manifest)
    running = any(t['state'] in ('running','submission_unknown') for t in tasks)
    return dict(host=local, arch=platform.machine(), version=manifest['version'], release=manifest['release'],
                routing=routing, window=window,
                sampled=int(time.time()), duration=max(1,round((time.monotonic()-start)*1000)),
                daemon=label, desktop=ping.get('status')=='ready', pid=int(ping.get('pid') or 0),
                busy=bool(running or ping.get('ui_busy') or ping.get('queued') or server.submission_pending()),
                ax=ping.get('allow') or 'unknown', rss=int(proc.get('rss_mb') or 0), threshold=int(float(threshold or 0)),
                port=port, token=token, tasks=tasks[:60], events=events, models=models,
                verifiedImageModels=[label for label in models if image_routing.verified(
                    SUPPORT, image_routing.version_key(SUPPORT, label))],
                issues=list(dict.fromkeys(issues)), **terminal)


def remote_snapshot(host, deadline=None):
    if not valid_node(host):
        raise ValueError('Invalid node')
    _, _, allowed = topology(config(SUPPORT / 'bridge-release.json'))
    if host not in allowed:
        raise ValueError('Unknown node')
    timeout = 9 if deadline is None else min(9, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError('Mesh deadline exceeded')
    from remote_acp import remote_interpreter
    cmd = remote_interpreter() + ' -B "$HOME/Library/Application Support/Gemini Desktop Bridge/bridge_status.py" local'
    proc = subprocess.run(['/usr/bin/ssh','-T','-oBatchMode=yes','-oConnectTimeout=3',
                           '-oStrictHostKeyChecking=yes','--',allowed[host],cmd],
                          stdin=subprocess.DEVNULL,capture_output=True,timeout=timeout,check=True)
    result = json.loads(proc.stdout)
    if result.get('host') != host: raise ValueError('Wrong node')
    return result


def restart(manifest, service):
    before = snapshot(manifest)
    if before['busy'] or before['calls'] or any(t['state'] in ('running','submission_unknown') for t in before['tasks']):
        raise RuntimeError('有请求正在处理，稍后再试')
    term = service == 'terminal'
    label = TERMINAL if term else manifest['daemon']
    args = agent(label).get('ProgramArguments', [])
    if (not args or args[0] == '/usr/bin/open' or
            not any('Gemini Bridge.app/Contents/Helpers/' in s or '/Gemini Desktop Bridge/terminal/' in s for s in args)):
        raise RuntimeError('服务尚未迁移，不能确认重启目标')
    pid = 'worker' if term else 'pid'
    subprocess.run(['/bin/launchctl','kickstart','-k',f'gui/{os.getuid()}/{label}'],timeout=7,check=True,
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    deadline = time.monotonic()+12
    while time.monotonic()<deadline:
        time.sleep(.4)
        after = snapshot(manifest)
        if after[service] and after[pid] and after[pid] != before[pid]: return after
    raise RuntimeError('重启后未确认新进程就绪')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('local','mesh','doctor','desktop','terminal'))
    action = parser.parse_args().action
    manifest = config(SUPPORT / 'bridge-release.json')
    if action == 'local':
        print(json.dumps(snapshot(manifest), ensure_ascii=False))
        return
    errors = {}
    nodes = []
    # Keep the entire mesh within the console's 35 s subprocess budget.
    deadline = time.monotonic() + 22
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {}
        if action == 'mesh':
            _, _, allowed = topology(manifest)
            jobs = {host: pool.submit(remote_snapshot, host, deadline) for host in allowed}
        if action in ('desktop','terminal'):
            nodes.append(restart(manifest, action))
        else:
            nodes.append(snapshot(manifest, full=action=='doctor'))
        for host, job in jobs.items():
            try: nodes.append(job.result())
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, AttributeError): errors[host]='未连接或未升级'
    print(json.dumps(dict(nodes=nodes,errors=errors),ensure_ascii=False))


if __name__ == '__main__':
    try: main()
    except Exception as error:
        print(str(error) if isinstance(error, RuntimeError) else type(error).__name__,file=__import__('sys').stderr)
        raise SystemExit(1)
