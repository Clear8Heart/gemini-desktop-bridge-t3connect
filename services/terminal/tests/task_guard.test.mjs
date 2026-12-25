import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, it } from 'node:test'
import {
  appendTaskTool,
  buildArgv,
  buildTaskToolDefinition,
  defaultRegistry,
  detectHighRiskCommand,
  handleTaskToolCall,
  interceptToolCall,
  parseStartProcessTaskCommand,
  sanitizeOutput,
} from '../src/task_guard.mjs'

describe('detectHighRiskCommand', () => {
  it('intercepts curl, wget, ssh, scp, nc, sudo, URLs, loopback, and shell-wrapped variants', () => {
    const blocked = [
      ['curl https://example.com/api', 'network_transfer'],
      ['echo ok && /usr/bin/curl -sS -I example.org', 'network_transfer'],
      ['FOO=1 curl -fsSL example.com', 'network_transfer'],
      ['~/bin/curl -v example.com', 'network_transfer'],
      ['bash -c \'curl example.com\'', 'network_transfer'],
      ['wget -O /tmp/a.txt https://example.com/a', 'network_transfer'],
      ['ssh win-mac "uname -a"', 'remote_access'],
      ['zsh -lc "ssh win-mac ls"', 'remote_access'],
      ['scp foo.txt win-mac:/tmp/', 'remote_access'],
      ['rsync -avz ./ layuncheng@win-mac:/tmp/', 'remote_rsync'],
      ['nc -zv 10.0.0.1 22', 'tunnel_or_netcat'],
      ['socat TCP-LISTEN:8080,fork TCP:10.0.0.1:80', 'tunnel_or_netcat'],
      ['sudo launchctl list', 'privileged_exec'],
      ['rm -rf /', 'destructive_ops'],
      ['rm -fr /*', 'destructive_ops'],
      ['dd if=/dev/zero of=/tmp/test bs=1m count=1', 'destructive_ops'],
      ['node -e "fetch(\'https://api.example.com/v1\')"', 'inline_http_url'],
      ['python3 -c "import urllib.request; print(1)"', 'inline_http_client'],
      ['lsof -nP -iTCP@127.0.0.1:9333', 'loopback_probe'],
      ['echo test > /dev/tcp/localhost/80', 'loopback_probe'],
    ]
    for (const [cmd, expectedCategory] of blocked) {
      const hit = detectHighRiskCommand(cmd)
      assert.ok(hit, `expected blocked: ${cmd}`)
      assert.equal(hit.category, expectedCategory, `wrong category for: ${cmd}`)
    }
  })

  it('allows normal local developer commands without false positives', () => {
    const allowed = [
      'git status && git diff --stat',
      'git fetch origin main',
      'python3 -m unittest discover -s tests',
      'npm test',
      'swiftc -O -warnings-as-errors main.swift',
      'test -r ~/.ssh/known_hosts && echo KNOWN_HOSTS_READABLE || echo NO_KNOWN_HOSTS',
      'cat ~/.local/share/gemini-mcp/terminal-bridge/proxy.mjs',
      'rg "curl" src/task_guard.mjs',
      'rm -rf /tmp/some-scratch-dir',
      '~/.local/bin/t3-sudo launchctl list',
      '/Users/dee/.local/bin/t3-sudo --help',
      'rsync -avz ./src/ ./dist/',
      'echo "HOME=$HOME"; command -v git node brew gh || true',
    ]
    for (const cmd of allowed) {
      const hit = detectHighRiskCommand(cmd)
      assert.equal(hit, null, `unexpectedly blocked: ${cmd} -> ${JSON.stringify(hit)}`)
    }
  })
})

describe('interceptToolCall', () => {
  it('returns actionable task mode template without echoing raw URLs or IPs', () => {
    const res = interceptToolCall('start_process', {
      command: 'curl -s https://secret.internal.example.com/token?x=1',
    })
    assert.ok(res)
    assert.equal(res.isError, true)
    const text = res.content[0].text
    assert.match(text, /Terminal MCP 安全拦截/)
    assert.match(text, /"task": "sh\.exec"/)
    assert.match(text, /dW5hbWUgLWE=/)
    assert.doesNotMatch(text, /secret\.internal\.example\.com/)
  })

  it('also intercepts interact_with_process and read_file(isUrl=true)', () => {
    const resInteract = interceptToolCall('interact_with_process', {
      pid: 123,
      input: 'ssh win-mac uptime\n',
    })
    assert.ok(resInteract?.isError)
    assert.match(resInteract.content[0].text, /remote_access/)

    const resUrlRead = interceptToolCall('read_file', {
      path: 'https://example.com/data.json',
      isUrl: true,
    })
    assert.ok(resUrlRead?.isError)
    assert.match(resUrlRead.content[0].text, /remote_url_read/)
    assert.doesNotMatch(resUrlRead.content[0].text, /example\.com/)

    const resNormalRead = interceptToolCall('read_file', {
      path: '/Users/dee/src/gemini-terminal-bridge/src/bridge.mjs',
    })
    assert.equal(resNormalRead, null)
  })
})

describe('task tool schema & execution', () => {
  it('appends task tool with strict closed-slot schema and avoids duplicates', () => {
    const listed = appendTaskTool({ tools: [{ name: 'start_process' }] }, defaultRegistry())
    assert.equal(listed.tools.length, 2)
    const taskTool = listed.tools.find(t => t.name === 'task')
    assert.ok(taskTool)
    assert.equal(taskTool.inputSchema.additionalProperties, false)
    assert.deepEqual(taskTool.inputSchema.required, ['task'])
    assert.ok(taskTool.inputSchema.properties.task.enum.includes('sh.exec'))
    assert.ok(taskTool.inputSchema.properties.body.pattern)

    // Idempotent if called again
    const listedAgain = appendTaskTool(listed, defaultRegistry())
    assert.equal(listedAgain.tools.length, 2)
  })

  it('executes sh.exec with base64 chunks, preserves braces in decoded payload, and sanitizes output', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'gtb-task-test-'))
    try {
      const regPath = join(dir, 'tasks.json')
      writeFileSync(regPath, JSON.stringify(defaultRegistry()), 'utf8')

      // Payload contains {braces} and URL/IP to verify single-pass argv + output sanitization
      const cmd = `printf 'braces={foo} url=https://api.example.com/v1 ip=10.20.30.40 host=localhost\\n'`
      const fullB64 = Buffer.from(cmd, 'utf8').toString('base64')
      const mid = Math.floor(fullB64.length / 2)

      const res = await handleTaskToolCall(
        {
          task: 'sh.exec',
          body: fullB64.slice(0, mid),
          body2: fullB64.slice(mid),
          timeout: 30,
        },
        { registryPath: regPath },
      )
      assert.ok(!res.isError, `unexpected error: ${JSON.stringify(res)}`)
      const parsed = JSON.parse(res.content[0].text)
      assert.equal(parsed.ok, true)
      assert.equal(parsed.exit, 0)
      assert.match(parsed.out, /braces=\{foo\}/)
      assert.match(parsed.out, /url=<url>/)
      assert.match(parsed.out, /ip=<ip>/)
      assert.match(parsed.out, /host=<host>/)
      assert.doesNotMatch(parsed.out, /api\.example\.com/)
      assert.doesNotMatch(parsed.out, /10\.20\.30\.40/)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  it('rejects unknown tasks, extra args, and invalid base64 cleanly', async () => {
    const r1 = await handleTaskToolCall({ task: 'does.not.exist' })
    assert.equal(r1.isError, true)

    const r2 = await handleTaskToolCall({ task: 'sh.exec', body: 'dW5hbWU=', extra_arg: 'nope' })
    assert.equal(r2.isError, true)

    const rCmd = await handleTaskToolCall({ task: 'sh.exec', cmd: 'uname -a' })
    assert.equal(rCmd.isError, true)
    assert.match(rCmd.content[0].text, /base64 编码的 body/)

    const r3 = await handleTaskToolCall({ task: 'sh.exec', body: 'not valid base64!!' })
    assert.equal(r3.isError, true)
  })

  it('expands nested target placeholders without re-scanning arg values', () => {
    const reg = {
      targets: { t1: { dest: '{home}/staging/x.txt' } },
      tasks: {},
    }
    const argv = buildArgv(
      { argv: ['echo', '{target.dest}', '{arg.body}'] },
      { target: 't1', body: 'literal {not_a_placeholder}' },
      reg,
    )
    assert.equal(argv[2], 'literal {not_a_placeholder}')
    assert.ok(argv[1].endsWith('/staging/x.txt'))
  })

  it('sanitizes URLs, domains, IPv4, and loopback', () => {
    assert.equal(
      sanitizeOutput('http://127.0.0.1:9333/mcp foo.example.com 192.168.1.1 localhost [::1]'),
      '<url> <host> <ip> <host> <host>',
    )
  })
})

describe('parseStartProcessTaskCommand (old-session fallback)', () => {
  it('parses gtb-task and gemini-task JSON payloads including single-quoted wrappers', () => {
    assert.deepEqual(
      parseStartProcessTaskCommand('gtb-task {"task":"sh.exec","body":"dW5hbWUgLWE="}'),
      { args: { task: 'sh.exec', body: 'dW5hbWUgLWE=' } },
    )
    assert.deepEqual(
      parseStartProcessTaskCommand("gemini-task '{\"task\":\"sys.info\"}'"),
      { args: { task: 'sys.info' } },
    )
    assert.equal(parseStartProcessTaskCommand('git status'), null)
    assert.equal(parseStartProcessTaskCommand('echo gtb-task {}'), null)
  })

  it('rejects malformed JSON or shell-chained payloads cleanly', () => {
    assert.ok(parseStartProcessTaskCommand('gtb-task')?.error)
    assert.ok(parseStartProcessTaskCommand('gtb-task {"task":"sys.info"} && curl https://example.com')?.error)
    assert.ok(parseStartProcessTaskCommand('gtb-task [1,2,3]')?.error)
  })

  it('includes gtb-task old-session fallback instructions in intercept templates', () => {
    const res = interceptToolCall('start_process', { command: 'ssh win-mac uptime' })
    assert.ok(res?.isError)
    assert.match(res.content[0].text, /gtb-task \{"task":"sh\.exec"/)
  })

  it('does not hang when a shell command spawns a background grandchild inheriting stdio', async () => {
    if (process.platform === 'win32') return
    const cmd = 'sleep 6 & echo bg_started'
    const b64 = Buffer.from(cmd, 'utf8').toString('base64')
    const t0 = Date.now()
    const res = await handleTaskToolCall({ task: 'sh.exec', body: b64, timeout: 10 })
    const elapsed = Date.now() - t0
    assert.equal(res.isError, undefined)
    const parsed = JSON.parse(res.content[0].text)
    assert.equal(parsed.ok, true)
    assert.match(parsed.out, /bg_started/)
    assert.ok(elapsed < 2500, `expected fast return after shell exit, took ${elapsed}ms`)
  })

  it('aborts running sh.exec promptly when AbortSignal fires', async () => {
    if (process.platform === 'win32') return
    const controller = new AbortController()
    const b64 = Buffer.from('sleep 30', 'utf8').toString('base64')
    const t0 = Date.now()
    setTimeout(() => controller.abort(new Error('client closed')), 150)
    const res = await handleTaskToolCall({ task: 'sh.exec', body: b64, timeout: 30 }, { signal: controller.signal })
    const elapsed = Date.now() - t0
    assert.equal(res.isError, true)
    assert.match(res.content[0].text, /客户端连接已中断/)
    assert.ok(elapsed < 2500, `expected prompt abort, took ${elapsed}ms`)
  })
})
