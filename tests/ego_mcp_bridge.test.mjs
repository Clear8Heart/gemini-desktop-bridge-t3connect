import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { chmod, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import http from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  appendEgoBridgeTools,
  detectLocalHost,
  EGO_BRIDGE_TOOLS,
  handleEgoBridgeToolCall,
  parseProbeCombinedOutput,
  parseStartProcessEgoCommand,
  resolveTargetHost,
  validateServerName,
} from '../src/ego_mcp_bridge.mjs'
import { recordToolEvent, summarizeToolCall } from '../src/bridge.mjs'
import { interceptToolCall } from '../src/task_guard.mjs'

const HOST_SCRIPT = fileURLToPath(new URL('../src/host.mjs', import.meta.url))

function rawRequest(port, method, path, headers = {}, body = null) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method, path, headers }, res => {
      let data = ''
      res.setEncoding('utf8')
      res.on('data', chunk => { data += chunk })
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, data }))
    })
    req.on('error', reject)
    if (body != null) req.write(body)
    req.end()
  })
}

async function waitForEndpoint(file, timeoutMs = 6000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const parsed = JSON.parse(await readFile(file, 'utf8'))
      if (parsed?.port && parsed?.token) return parsed
    } catch {}
    await new Promise(r => setTimeout(r, 50))
  }
  throw new Error('timed out waiting for endpoint.json')
}

async function stopChild(child) {
  if (!child || child.exitCode !== null) return
  const exited = new Promise(resolve => child.once('exit', resolve))
  child.kill('SIGTERM')
  await Promise.race([exited, new Promise(r => setTimeout(r, 3000))])
  if (child.exitCode === null) child.kill('SIGKILL')
}

test('detectLocalHost and resolveTargetHost map aliases across deemac, lamac, and win-mac', () => {
  assert.equal(detectLocalHost({ env: { GTB_LOCAL_HOST: 'lamac' }, currentHostname: 'other', currentUser: 'nobody', localIps: new Set() }), 'lamac')
  assert.equal(detectLocalHost({ env: {}, currentHostname: 'DeedeMacBook-Air-2.local', currentUser: 'dee', localIps: new Set() }), 'deemac')
  assert.equal(detectLocalHost({ env: {}, currentHostname: 'LadeMacBook-Air-2.local', currentUser: 'layuncheng', localIps: new Set() }), 'lamac')
  assert.equal(detectLocalHost({ env: {}, currentHostname: 'win-mac', currentUser: 'layuncheng', localIps: new Set() }), 'win-mac')
  assert.equal(detectLocalHost({ env: {}, currentHostname: 'unknown-host', currentUser: 'layuncheng', localIps: new Set(['100.126.35.46']) }), 'win-mac')

  const localRes = resolveTargetHost('local', { localHost: 'deemac' })
  assert.equal(localRes.id, 'deemac')
  assert.equal(localRes.isLocal, true)

  const laRes = resolveTargetHost('la', { localHost: 'deemac' })
  assert.equal(laRes.id, 'lamac')
  assert.equal(laRes.isLocal, false)

  const winRes = resolveTargetHost('hackintosh', { localHost: 'win-mac' })
  assert.equal(winRes.id, 'win-mac')
  assert.equal(winRes.isLocal, true)

  assert.throws(() => resolveTargetHost('nonexistent-box', { localHost: 'deemac' }), /Unknown ego host/)
})

test('validateServerName enforces strict ego-browser token rules', () => {
  assert.equal(validateServerName(''), '')
  assert.equal(validateServerName(undefined), '')
  assert.equal(validateServerName('app-a_1.2'), 'app-a_1.2')
  assert.throws(() => validateServerName('bad; rm -rf /'), /Invalid server_name/)
  assert.throws(() => validateServerName('has space'), /Invalid server_name/)
  assert.throws(() => validateServerName('a'.repeat(65)), /Invalid server_name/)
})

test('parseProbeCombinedOutput extracts version, update notice, and marker JSON from stderr-only output', () => {
  const raw = [
    '__EGO_VER_START__',
    'ego-browser 0.6.4.31',
    '  chromium 158.0.8127.89',
    '  node v26.13.0',
    '__EGO_VER_END__',
    '[ego-browser:notice] Ego Lite update is available (current 0.6.4.31).',
    '__EGO_PROBE_JSON__{"profiles":[{"id":"Default","isDefault":true,"name":"La"}],"spaces":[{"id":1,"ownership":"user"}]}',
  ].join('\n')
  const parsed = parseProbeCombinedOutput(raw)
  assert.deepEqual(parsed.version, { ego: '0.6.4.31', chromium: '158.0.8127.89', node: 'v26.13.0' })
  assert.match(parsed.updateNotice, /0\.6\.4\.31/)
  assert.equal(parsed.data.profiles.length, 1)
  assert.equal(parsed.data.spaces[0].id, 1)
})

test('parseStartProcessEgoCommand parses gtb-ego / gemini-ego and rejects bad payloads', () => {
  assert.equal(parseStartProcessEgoCommand('ls -la'), null)
  assert.deepEqual(parseStartProcessEgoCommand('gtb-ego {"tool":"ego_status","host":"all"}'), {
    tool: 'ego_status',
    args: { host: 'all' },
  })
  assert.deepEqual(parseStartProcessEgoCommand(`gemini-ego '{"host":"lamac","script":"console.log(1)"}'`), {
    tool: 'ego_run',
    args: { host: 'lamac', script: 'console.log(1)' },
  })
  assert.match(parseStartProcessEgoCommand('gtb-ego {"tool":"evil"}').error, /未知工具/)
  assert.match(parseStartProcessEgoCommand('gtb-ego {bad json').error, /合法 JSON/)
})

test('handleEgoBridgeToolCall: parallel ego_status, ego_run stdin dispatch, ego_guide, and error resilience', async () => {
  const calls = []
  const fakeExecute = async (target, subArgs, opts) => {
    calls.push({ host: target.id, isLocal: target.isLocal, subArgs, input: opts.input, serverName: opts.serverName })
    if (target.id === 'win-mac' && subArgs[0] === 'nodejs' && opts.input?.includes('__EGO_PROBE_JSON__')) {
      return { code: 255, out: '', err: 'ssh: connect to host win-mac port 22: Operation timed out', timedOut: false, spawnError: null }
    }
    if (subArgs[0] === '--version') {
      return { code: 0, out: '', err: `ego-browser 0.6.4.${target.id === 'deemac' ? '23' : '31'}\n  chromium 158.0.8127.89\n  node v26.13.0\n` }
    }
    if (subArgs[0] === 'skill') {
      return { code: 0, out: `[ego-browser:skill] guide for ${target.id}\n[ego-browser:skill] end of guide\n`, err: '' }
    }
    if (subArgs[0] === 'nodejs' && opts.input?.includes('__EGO_PROBE_JSON__')) {
      return {
        code: 0,
        out: '',
        err: `[ego-browser:notice] Update available for ${target.id}\n__EGO_PROBE_JSON__${JSON.stringify({
          profiles: [{ id: 'Default', name: target.id, isDefault: true }],
          spaces: [{ id: 10, name: `space-${target.id}`, ownership: 'agent' }],
        })}\n`,
      }
    }
    if (subArgs[0] === 'nodejs') {
      if (opts.input.includes('THROW_ERR')) {
        return { code: 1, out: '', err: 'ReferenceError: boom\n' }
      }
      return { code: 0, out: '', err: `ran@${target.id}:${opts.input.trim()}\n` }
    }
    return { code: 1, out: '', err: 'unexpected' }
  }

  // 1. ego_status probes all 3 hosts in parallel; 1 unreachable host must not fail the other 2
  const statusRes = await handleEgoBridgeToolCall('ego_status', { host: 'all' }, { localHost: 'deemac', executeEgo: fakeExecute })
  assert.equal(statusRes.isError, undefined)
  const statusJson = JSON.parse(statusRes.content[0].text)
  assert.equal(statusJson.localHost, 'deemac')
  assert.equal(statusJson.hosts.length, 3)
  const byHost = Object.fromEntries(statusJson.hosts.map(h => [h.host, h]))
  assert.equal(byHost.deemac.reachable, true)
  assert.equal(byHost.deemac.isLocal, true)
  assert.equal(byHost.deemac.version.ego, '0.6.4.23')
  assert.equal(byHost.lamac.reachable, true)
  assert.equal(byHost.lamac.isLocal, false)
  assert.equal(byHost.lamac.version.ego, '0.6.4.31')
  assert.equal(byHost['win-mac'].reachable, false)
  assert.match(byHost['win-mac'].error, /timed out/i)

  // 2. ego_run passes verbatim script with quotes & Unicode and preserves clean output on exit 0
  const fancyScript = `console.log("你好 'world'", \`sum=\${1+2}\`);`
  const runRes = await handleEgoBridgeToolCall(
    'ego_run',
    { host: 'lamac', script: fancyScript, server_name: 'work-1' },
    { localHost: 'deemac', executeEgo: fakeExecute },
  )
  assert.equal(runRes.isError, false)
  assert.equal(runRes.content[0].text, `ran@lamac:${fancyScript}`)
  assert.ok(!runRes.content[0].text.includes('[stderr]'))

  // 3. ego_run propagates non-zero exit as isError=true
  const failRes = await handleEgoBridgeToolCall(
    'ego_run',
    { host: 'local', script: 'THROW_ERR' },
    { localHost: 'deemac', executeEgo: fakeExecute },
  )
  assert.equal(failRes.isError, true)
  assert.match(failRes.content[0].text, /ReferenceError: boom/)

  // 4. ego_guide returns full skill or topic help()
  const guideRes = await handleEgoBridgeToolCall('ego_guide', { host: 'lamac' }, { localHost: 'deemac', executeEgo: fakeExecute })
  assert.equal(guideRes.isError, false)
  assert.match(guideRes.content[0].text, /guide for lamac/)

  const helpRes = await handleEgoBridgeToolCall('ego_guide', { host: 'deemac', topic: 'page.click' }, { localHost: 'deemac', executeEgo: fakeExecute })
  assert.equal(helpRes.isError, false)
  assert.equal(helpRes.content[0].text, 'ran@deemac:help("page.click");')

  const idxRes = await handleEgoBridgeToolCall('ego_guide', { host: 'deemac', topic: '*' }, { localHost: 'deemac', executeEgo: fakeExecute })
  assert.equal(idxRes.isError, false)
  assert.equal(idxRes.content[0].text, 'ran@deemac:help();')
})

test('task_guard hints built-in ego_* tools when start_process invokes ego-browser with URL or SSH', () => {
  const urlBlocked = interceptToolCall('start_process', {
    command: `ego-browser nodejs -e 'await page.goto("https://example.com")'`,
  })
  assert.equal(urlBlocked.isError, true)
  assert.match(urlBlocked.content[0].text, /ego_status/)
  assert.match(urlBlocked.content[0].text, /ego_run/)

  const sshBlocked = interceptToolCall('start_process', {
    command: 'ssh lamac ego-browser nodejs -e "console.log(1)"',
  })
  assert.equal(sshBlocked.isError, true)
  assert.match(sshBlocked.content[0].text, /ego_run/)
})

test('appendEgoBridgeTools adds 3 draft-07 schema tools cleanly without duplicates', () => {
  const once = appendEgoBridgeTools({ tools: [{ name: 'start_process' }] })
  assert.equal(once.tools.length, 1 + EGO_BRIDGE_TOOLS.length)
  const twice = appendEgoBridgeTools(once)
  assert.equal(twice.tools.length, once.tools.length)
  for (const tool of EGO_BRIDGE_TOOLS) {
    assert.equal(tool.inputSchema.$schema, 'http://json-schema.org/draft-07/schema#')
    assert.ok(!JSON.stringify(tool.inputSchema).includes('"additionalProperties":true'))
  }
})

test('host.mjs: /mcp/ego/<token> and bundled /mcp/terminal/<token> serve ego tools, enforce auth, and execute live fake ego-browser', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gtb-host-ego-'))
  const endpointDir = join(dir, 'ep')
  const tokenFile = join(dir, 'http-token')
  const endpointFile = join(endpointDir, 'endpoint.json')
  const fakeEgo = join(dir, 'fake-ego-browser')
  const localArtifact = join(dir, 'shot.png')
  await writeFile(localArtifact, Buffer.from([0x89, 0x50, 0x4e, 0x47]))

  await writeFile(
    fakeEgo,
    [
      `#!${process.execPath}`,
      'import { readFileSync } from "node:fs";',
      'const args = process.argv.slice(2);',
      'const sub = args.filter(a => !a.startsWith("--ego-server-name="));',
      'if (sub[0] === "--version") {',
      '  process.stderr.write("ego-browser 0.6.4.99\\n  chromium 158.0.0.1\\n  node v26.13.0\\n");',
      '  process.exit(0);',
      '}',
      'if (sub[0] === "skill") {',
      '  process.stdout.write("[ego-browser:skill] fake guide v0.6.4.99\\n[ego-browser:skill] end of guide\\n");',
      '  process.exit(0);',
      '}',
      'if (sub[0] === "nodejs") {',
      '  const script = readFileSync(0, "utf8");',
      '  if (script.includes("__EGO_PROBE_JSON__")) {',
      '    process.stderr.write("__EGO_PROBE_JSON__" + JSON.stringify({ profiles: [{ id: "Default", isDefault: true, name: "Fake" }], spaces: [{ id: 7, name: "demo", ownership: "agent" }] }) + "\\n");',
      '    process.exit(0);',
      '  }',
      '  process.stderr.write("FAKE_RUN:" + script.trim() + "\\n");',
      '  process.exit(0);',
      '}',
      'process.stderr.write("unknown arg: " + args.join(" ") + "\\n");',
      'process.exit(2);',
    ].join('\n'),
  )
  await chmod(fakeEgo, 0o755)

  let child = null
  try {
    child = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...process.env,
        GTB_ENDPOINT_DIR: endpointDir,
        GTB_TOKEN_FILE: tokenFile,
        GTB_PORT: '0',
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
        GTB_LOCAL_HOST: 'deemac',
        EGO_BROWSER_BIN: fakeEgo,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const ep = await waitForEndpoint(endpointFile)
    const postHeaders = { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' }

    // 1. /health advertises /mcp/ego
    const healthRes = await rawRequest(ep.port, 'GET', '/health')
    assert.equal(healthRes.status, 200)
    assert.ok(JSON.parse(healthRes.data).routes.includes('/mcp/ego'))

    // 2. Auth & CSRF checks on /mcp/ego/<token>
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/ego/${'0'.repeat(64)}`)).status, 403)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/ego/${ep.token}/extra`)).status, 404)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/ego/${ep.token}`, { Origin: 'https://evil.example' })).status, 403)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/ego/${ep.token}`, { 'Sec-Fetch-Site': 'cross-site' })).status, 403)

    // 3. /mcp/ego/<token> tools/list exposes all 3 ego tools
    const listRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/ego/${ep.token}`,
      postHeaders,
      JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
    )
    assert.equal(listRes.status, 200)
    const listed = JSON.parse(listRes.data).result.tools
    assert.deepEqual(listed.map(t => t.name), ['ego_status', 'ego_run', 'ego_guide'])

    // 4. /mcp/ego/<token> live ego_status(host="local")
    const statusRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/ego/${ep.token}`,
      postHeaders,
      JSON.stringify({
        jsonrpc: '2.0',
        id: 2,
        method: 'tools/call',
        params: { name: 'ego_status', arguments: { host: 'local' } },
      }),
    )
    assert.equal(statusRes.status, 200)
    const statusPayload = JSON.parse(JSON.parse(statusRes.data).result.content[0].text)
    assert.equal(statusPayload.localHost, 'deemac')
    assert.equal(statusPayload.hosts[0].reachable, true)
    assert.equal(statusPayload.hosts[0].version.ego, '0.6.4.99')
    assert.equal(statusPayload.hosts[0].spaces[0].id, 7)

    // 5. Bundled ego_run directly on /mcp/terminal/<token> with local pull_files verification
    const termRunRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/terminal/${ep.token}`,
      postHeaders,
      JSON.stringify({
        jsonrpc: '2.0',
        id: 3,
        method: 'tools/call',
        params: {
          name: 'ego_run',
          arguments: {
            host: 'deemac',
            script: 'console.log("hello-terminal-ego")',
            pull_files: [localArtifact],
          },
        },
      }),
    )
    assert.equal(termRunRes.status, 200)
    const termRunText = JSON.parse(termRunRes.data).result.content[0].text
    assert.match(termRunText, /FAKE_RUN:console\.log\("hello-terminal-ego"\)/)
    assert.match(termRunText, /"bytes":4/)

    // 6. Old-session fallback via start_process("gtb-ego ...") on /mcp/terminal/<token>
    const fallbackRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/terminal/${ep.token}`,
      postHeaders,
      JSON.stringify({
        jsonrpc: '2.0',
        id: 4,
        method: 'tools/call',
        params: {
          name: 'start_process',
          arguments: { command: 'gtb-ego {"tool":"ego_guide","host":"local"}' },
        },
      }),
    )
    assert.equal(fallbackRes.status, 200)
    assert.match(JSON.parse(fallbackRes.data).result.content[0].text, /fake guide v0\.6\.4\.99/)
  } finally {
    await stopChild(child)
    await rm(dir, { recursive: true, force: true })
  }
})

test('bridge.mjs: summarizeToolCall redacts secrets and recordToolEvent writes compact JSONL', async () => {
  assert.equal(summarizeToolCall('start_process', { command: 'npm test -- --watch\nsecond line' }), 'npm test -- --watch second line')
  const redacted = summarizeToolCall('start_process', { command: 'curl -H "Authorization: Bearer secret1234567890" https://x' })
  assert.ok(!redacted.includes('secret1234567890'))
  assert.ok(redacted.includes('<redacted>'))
  assert.equal(summarizeToolCall('write_file', { path: '/Users/dee/src/app/BridgeDaemon.swift' }), 'app/BridgeDaemon.swift')
  assert.equal(summarizeToolCall('ego_run', { host: 'lamac', script: 'console.log(1)' }), 'host=lamac')
  assert.equal(summarizeToolCall('task', { task: 'sh.exec', body: 'c2VjcmV0' }), 'sh.exec')

  const dir = await mkdtemp(join(tmpdir(), 'gtb-tool-events-'))
  const eventsFile = join(dir, 'tool-events.jsonl')
  try {
    await recordToolEvent({ phase: 'start', tool: 'write_file', summary: 'app/Foo.swift' }, { eventsPath: eventsFile })
    await recordToolEvent({ phase: 'end', tool: 'write_file', summary: 'app/Foo.swift', ms: 42, ok: true }, { eventsPath: eventsFile })
    const lines = (await readFile(eventsFile, 'utf8')).trim().split('\n').map(l => JSON.parse(l))
    assert.equal(lines.length, 2)
    assert.equal(lines[0].phase, 'start')
    assert.equal(lines[0].tool, 'write_file')
    assert.equal(lines[0].summary, 'app/Foo.swift')
    assert.equal(lines[1].phase, 'end')
    assert.equal(lines[1].ms, 42)
    assert.equal(lines[1].ok, true)
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})
