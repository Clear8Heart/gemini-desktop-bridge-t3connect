import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises'
import http from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const HOST_SCRIPT = fileURLToPath(new URL('../src/host.mjs', import.meta.url))
const FAKE_CMD = fileURLToPath(new URL('./fake_commander.mjs', import.meta.url))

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

async function waitForEndpoint(file, prevPid = null, timeoutMs = 6000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const parsed = JSON.parse(await readFile(file, 'utf8'))
      if (parsed?.port && parsed?.token && parsed.pid !== prevPid) return parsed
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

test('host.mjs: persistent GTB_TOKEN_FILE, path-token auth, CSRF guards, and PID-safe stop', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gtb-host-test-'))
  const endpointDir = join(dir, 'ep')
  const tokenFile = join(dir, 'nested', 'secrets', 'http-token')
  const endpointFile = join(endpointDir, 'endpoint.json')
  let child1 = null
  let child2 = null
  try {
    // 1. Start host #1 with GTB_TOKEN_FILE in non-existent nested dir
    child1 = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...process.env,
        GTB_ENDPOINT_DIR: endpointDir,
        GTB_TOKEN_FILE: tokenFile,
        GTB_PORT: '0',
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const ep1 = await waitForEndpoint(endpointFile)
    assert.match(ep1.token, /^[0-9a-f]{64}$/)
    const saved = (await readFile(tokenFile, 'utf8')).trim()
    assert.equal(saved, ep1.token)
    if (process.platform !== 'win32') {
      const mode = (await stat(tokenFile)).mode & 0o777
      assert.equal(mode, 0o600)
    }

    // 2. Health check
    const health = await rawRequest(ep1.port, 'GET', '/health')
    assert.equal(health.status, 200)

    // 3. Auth matrix on path-token & Bearer routes
    assert.equal((await rawRequest(ep1.port, 'POST', `/mcp/terminal/${'0'.repeat(64)}`)).status, 403)
    assert.equal((await rawRequest(ep1.port, 'POST', `/mcp/terminal/${ep1.token}/extra`)).status, 404)
    assert.equal((await rawRequest(ep1.port, 'POST', `/mcp/terminal/${ep1.token}`, { Origin: 'https://evil.example' })).status, 403)
    assert.equal((await rawRequest(ep1.port, 'POST', `/mcp/terminal/${ep1.token}`, { 'Sec-Fetch-Site': 'cross-site' })).status, 403)
    const getRes = await rawRequest(ep1.port, 'GET', `/mcp/terminal/${ep1.token}`)
    assert.equal(getRes.status, 405)
    assert.equal(getRes.headers.allow, 'POST, DELETE')
    assert.equal((await rawRequest(ep1.port, 'DELETE', `/mcp/terminal/${ep1.token}`)).status, 204)

    // 4. Malformed URL must NOT crash host
    const badRes = await rawRequest(ep1.port, 'POST', 'http://[invalid')
    assert.ok(badRes.status === 400 || badRes.status === 404)
    assert.equal((await rawRequest(ep1.port, 'GET', '/health')).status, 200)

    // 5. Valid initialize via path-token AND via legacy Bearer header
    const initBody = JSON.stringify({
      jsonrpc: '2.0',
      id: 1,
      method: 'initialize',
      params: { protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 'test', version: '1.0' } },
    })
    const postHeaders = { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' }
    const pathInit = await rawRequest(ep1.port, 'POST', `/mcp/terminal/${ep1.token}`, postHeaders, initBody)
    assert.equal(pathInit.status, 200)
    assert.equal(JSON.parse(pathInit.data).result.serverInfo.name, 'desktop-commander')

    const bearerInit = await rawRequest(
      ep1.port,
      'POST',
      '/mcp',
      { ...postHeaders, Authorization: `Bearer ${ep1.token}` },
      initBody,
    )
    assert.equal(bearerInit.status, 200)

    // 6. Start host #2 with the SAME GTB_TOKEN_FILE, then SIGTERM host #1 -> endpoint.json must survive!
    child2 = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...process.env,
        GTB_ENDPOINT_DIR: endpointDir,
        GTB_TOKEN_FILE: tokenFile,
        GTB_PORT: '0',
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const ep2 = await waitForEndpoint(endpointFile, ep1.pid)
    assert.equal(ep2.token, ep1.token)
    assert.notEqual(ep2.pid, ep1.pid)

    await stopChild(child1)
    child1 = null
    const surviving = JSON.parse(await readFile(endpointFile, 'utf8'))
    assert.equal(surviving.pid, ep2.pid)
    assert.equal(surviving.token, ep2.token)

    // Stopping host #2 cleans up its own endpoint.json
    await stopChild(child2)
    child2 = null
    await assert.rejects(readFile(endpointFile, 'utf8'))
  } finally {
    await stopChild(child1)
    await stopChild(child2)
    await rm(dir, { recursive: true, force: true })
  }
})

test('host.mjs: loads host-config.json (port, tokenFile, mirrorEndpointDirs) and env vars override it', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gtb-host-cfg-test-'))
  const primaryDir = join(dir, 'primary')
  const mirrorDir = join(dir, 'mirror')
  const tokenFile = join(dir, 'secrets', 'http-token')
  const fixedToken = 'a'.repeat(64)
  let child1 = null
  let child2 = null
  try {
    await import('node:fs/promises').then(fs => fs.mkdir(primaryDir, { recursive: true }))
    await import('node:fs/promises').then(fs => fs.mkdir(join(dir, 'secrets'), { recursive: true }))
    await writeFile(tokenFile, `${fixedToken}\n`, { mode: 0o600 })
    // Pick a free ephemeral port first so the test does not collide with live services
    const probe = http.createServer()
    await new Promise(resolve => probe.listen(0, '127.0.0.1', resolve))
    const freePort = probe.address().port
    await new Promise(resolve => probe.close(resolve))

    await writeFile(
      join(primaryDir, 'host-config.json'),
      JSON.stringify({
        port: freePort,
        tokenFile,
        mirrorEndpointDirs: [mirrorDir, primaryDir],
      }),
    )

    // Launch WITHOUT GTB_PORT or GTB_TOKEN_FILE env vars (simulating Gemini Terminal Bridge.app)
    const cleanEnv = { ...process.env }
    delete cleanEnv.GTB_PORT
    delete cleanEnv.GTB_TOKEN_FILE
    delete cleanEnv.GTB_TOKEN
    delete cleanEnv.GTB_HOST_CONFIG
    child1 = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...cleanEnv,
        GTB_ENDPOINT_DIR: primaryDir,
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    const epPrimary = await waitForEndpoint(join(primaryDir, 'endpoint.json'))
    const epMirror = await waitForEndpoint(join(mirrorDir, 'endpoint.json'))
    assert.equal(epPrimary.port, freePort)
    assert.equal(epPrimary.token, fixedToken)
    assert.deepEqual(epMirror, epPrimary)

    const health = await rawRequest(freePort, 'GET', '/health')
    assert.equal(health.status, 200)
    assert.match(String(health.headers['keep-alive'] || ''), /timeout=65/)
    const healthJson = JSON.parse(health.data)
    assert.equal(healthJson.ok, true)
    assert.equal(typeof healthJson.pid, 'number')
    assert.equal(typeof healthJson.inflightCalls, 'number')
    assert.equal(typeof healthJson.bridge?.commanderConnected, 'boolean')

    const healthz = await rawRequest(freePort, 'GET', '/healthz')
    assert.equal(healthz.status, 200)

    // Explicit env GTB_PORT=0 overrides host-config.json port
    const altDir = join(dir, 'alt')
    child2 = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...cleanEnv,
        GTB_ENDPOINT_DIR: altDir,
        GTB_HOST_CONFIG: join(primaryDir, 'host-config.json'),
        GTB_PORT: '0',
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const epAlt = await waitForEndpoint(join(altDir, 'endpoint.json'))
    assert.notEqual(epAlt.port, freePort)
    assert.equal(epAlt.token, fixedToken)
    // The same config publishes to both mirrors. Wait for the new owner to
    // finish publishing before directly testing its shutdown cleanup.
    for (const path of [primaryDir, mirrorDir]) {
      const published = await waitForEndpoint(join(path, 'endpoint.json'), epPrimary.pid)
      assert.equal(published.pid, epAlt.pid)
    }
    await stopChild(child2)
    child2 = null
    for (const path of [primaryDir, mirrorDir, altDir]) {
      await assert.rejects(readFile(join(path, 'endpoint.json'), 'utf8'), { code: 'ENOENT' })
    }
    assert.equal((await rawRequest(freePort, 'GET', '/health')).status, 200)
    await stopChild(child1)
    child1 = null
    await assert.rejects(readFile(join(primaryDir, 'endpoint.json'), 'utf8'))
  } finally {
    await stopChild(child1)
    await stopChild(child2)
    await rm(dir, { recursive: true, force: true })
  }
})
