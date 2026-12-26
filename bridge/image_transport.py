"""Explicit visual capability check for the local Bridge console."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import shutil
import tempfile
import time

from image_routing import (challenge, finalize, folder, instructions, mode_at, proof_path,
                           reads, route, stage, terminal_ready, verified, version_key)


def check(model):
    import server
    import bridge_status
    support = server.SUPPORT
    key = version_key(support, model)
    if not key or model not in [m['label'] for m in server.read_model_catalog('task') if m.get('available')]:
        raise ValueError('模型或本机版本未知')
    if not terminal_ready():
        raise ValueError('Terminal 暂未就绪')
    state = bridge_status.snapshot(json.loads((support/'bridge-release.json').read_text()))
    if state['busy'] or state['calls'] or (server.invoke_daemon('health', 5) or {}).get('status') != 'ready':
        raise ValueError('请在 Gemini 窗口就绪、节点空闲后再验证')
    with tempfile.TemporaryDirectory() as tmp:
        samples = [challenge(), challenge()]
        files = []
        for i, (_, png) in enumerate(samples):
            path = Path(tmp)/f'{i}.png'
            path.write_bytes(png)
            files.append(path)
        batch = stage(support, files)
    task_id = 'vision-check-' + secrets.token_hex(10)
    prompt = instructions(support, batch) + ('This is a visual test. Each image has five vertical bars. '
              'Return their colors left to right as letters (R red, G green, B blue, Y yellow), '
              'one five-letter group per image. Nothing else. Only use read_file. Do not use code or other tools.')
    proof = proof_path(support, key)
    proof.unlink(missing_ok=True)
    result = server.call('gemini_submit_task', dict(task_id=task_id, message=prompt, model=model, timeout_seconds=180))
    end = time.monotonic() + 180
    while result['status'] in ('running', 'submission_unknown') and time.monotonic() < end:
        time.sleep(2)
        result = server.get_result(task_id, use_watch_snapshot=True)
    count = reads(support, batch)
    ok = (result['status'] == 'completed' and count == len(samples)
          and ''.join(str(result.get('reply', '')).upper().split()) == ''.join(x[0] for x in samples))
    if ok:
        with tempfile.NamedTemporaryFile(mode='w', dir=support, delete=False) as f:
            json.dump({'key': key, 'time': time.time()}, f)
        Path(f.name).replace(proof)
    if result['status'] in ('completed', 'task_failed', 'not_submitted', 'busy'):
        shutil.rmtree(folder(support, batch), ignore_errors=True)
    return {'verified': ok, 'reads': count, 'status': result['status'], 'task_id': task_id}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', required=True, metavar='MODEL_LABEL')
    try:
        print(json.dumps(check(parser.parse_args().check), ensure_ascii=False))
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
