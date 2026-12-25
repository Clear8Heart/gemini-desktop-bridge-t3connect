import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import http from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  clearT3SessionCache,
  handleT3BridgeToolCall,
  isAllowedEndpoint,
  loadT3Candidates,
  T3_BRIDGE_TOOLS,
} from '../src/t3_mcp_bridge.mjs'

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

function startMockT3Server({ validToken, useSse = false, failFirstSession404 = false }) {
  let sessionSeq = 0
  const activeSessions = new Set()
  let expiredOnce = false
  const calls = []

  const server = http.createServer((req, res) => {
    let raw = ''
    req.on('data', chunk => { raw += chunk })
    req.on('end', () => {
      if (req.headers.authorization !== `Bearer ${validToken}`) {
        res.writeHead(401, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ error: 'unauthorized' }))
        return
      }
      const msg = JSON.parse(raw)
      const send = (payload, extraHeaders = {}) => {
        if (useSse) {
          res.writeHead(200, { 'Content-Type': 'text/event-stream', ...extraHeaders })
          res.end(`event: message\ndata: ${JSON.stringify(payload)}\n\n`)
        } else {
          res.writeHead(200, { 'Content-Type': 'application/json', ...extraHeaders })
          res.end(JSON.stringify(payload))
        }
      }

      if (msg.method === 'initialize') {
        const sid = `mock-sid-${++sessionSeq}`
        activeSessions.add(sid)
        send({
          jsonrpc: '2.0',
          id: msg.id,
          result: {
            protocolVersion: '2025-03-26',
            capabilities: { tools: {} },
            serverInfo: { name: 'Mock T3 Code', version: '0.1.0' },
          },
        }, { 'Mcp-Session-Id': sid })
        return
      }

      if (msg.method === 'notifications/initialized') {
        res.writeHead(202).end()
        return
      }

      const sid = req.headers['mcp-session-id']
      if (!sid || !activeSessions.has(sid)) {
        res.writeHead(404).end('unknown session')
        return
      }
      if (failFirstSession404 && !expiredOnce && msg.method === 'tools/call') {
        expiredOnce = true
        activeSessions.delete(sid)
        res.writeHead(404).end('session expired')
        return
      }

      if (msg.method === 'tools/list') {
        send({
          jsonrpc: '2.0',
          id: msg.id,
          result: {
            tools: [
              {
                name: 't3_thread_read',
                description: 'Read a T3 thread',
                inputSchema: { type: 'object', properties: { threadId: { type: 'string' } }, required: ['threadId'] },
              },
              {
                name: 't3_thread_send',
                description: 'Send a message to a T3 thread',
                inputSchema: { type: 'object', properties: { threadId: { type: 'string' }, message: { type: 'string' } } },
              },
              {
                name: 'delegate_task',
                description: 'Delegate work to a child agent',
                inputSchema: { type: 'object', properties: { task: { type: 'string' } }, required: ['task'] },
              },
              {
                name: 'preview_open',
                description: 'Open a browser preview tab',
                inputSchema: { type: 'object', properties: { url: { type: 'string' } } },
              },
            ],
          },
        })
        return
      }

      if (msg.method === 'tools/call') {
        calls.push({ name: msg.params.name, arguments: msg.params.arguments, sid })
        send({
          jsonrpc: '2.0',
          id: msg.id,
          result: {
            content: [{
              type: 'text',
              text: JSON.stringify({ ok: true, tool: msg.params.name, args: msg.params.arguments, token: validToken }),
            }],
          },
        })
        return
      }

      res.writeHead(400).end('unsupported')
    })
  })

  return new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      resolve({
        url: `http://127.0.0.1:${server.address().port}/mcp`,
        calls,
        close: () => new Promise(r => server.close(() => r())),
      })
    })
  })
}

test('isAllowedEndpoint enforces loopback / Tailscale / RFC1918 only', () => {
  assert.equal(isAllowedEndpoint('http://127.0.0.1:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://localhost:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://[::1]:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://100.84.205.23:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://100.126.35.46:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://192.168.1.50:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://10.0.0.2:3773/mcp'), true)
  assert.equal(isAllowedEndpoint('http://172.16.5.1:3773/mcp'), true)

  assert.equal(isAllowedEndpoint('http://169.254.169.254/latest/meta-data'), false)
  assert.equal(isAllowedEndpoint('http://8.8.8.8:3773/mcp'), false)
  assert.equal(isAllowedEndpoint('http://100.63.0.1:3773/mcp'), false)
  assert.equal(isAllowedEndpoint('http://100.128.0.1:3773/mcp'), false)
  assert.equal(isAllowedEndpoint('https://evil.example/mcp'), false)
  assert.equal(isAllowedEndpoint('file:///etc/passwd'), false)
})

test('t3_mcp_bridge: 401 token failover, 404 session re-init, SSE parsing, env prioritization, and search/call', async () => {
  clearT3SessionCache()
  const dir = await mkdtemp(join(tmpdir(), 'gtb-t3-unit-'))
  const statePath = join(dir, 't3-acp-mcp.json')
  const srvA = await startMockT3Server({ validToken: 'token-live-a', useSse: true, failFirstSession404: true })
  const srvB = await startMockT3Server({ validToken: 'token-live-b', useSse: false })
  try {
    const now = Date.now() / 1000
    await writeFile(statePath, JSON.stringify({
      endpoint: srvA.url,
      authorization: 'Bearer token-expired',
      updated_at: now + 10,
      sessions: [
        // Newest token is expired -> must fail over cleanly to token-live-a
        { endpoint: srvA.url, authorization: 'Bearer token-expired', environment_id: 'env-a', updated_at: now + 10 },
        { endpoint: srvA.url, authorization: 'Bearer token-live-a', environment_id: 'env-a', updated_at: now + 5 },
        { endpoint: srvB.url, authorization: 'Bearer token-live-b', environment_id: 'env-b', updated_at: now + 2 },
        // Unsafe public URL must be ignored
        { endpoint: 'https://evil.example/mcp', authorization: 'Bearer x', environment_id: 'env-evil', updated_at: now + 99 },
      ],
    }))

    const candidates = await loadT3Candidates('env-b', statePath)
    assert.equal(candidates.length, 3)
    assert.equal(candidates[0].environmentId, 'env-b')

    // 1. t3_thread_read hits srvA, skips expired token (401), handles 404 re-init, and parses SSE!
    const readRes = await handleT3BridgeToolCall('t3_thread_read', { threadId: 't-123', view: 'messages' }, { statePath })
    assert.equal(readRes.isError, undefined)
    const readBody = JSON.parse(readRes.content[0].text)
    assert.equal(readBody.tool, 't3_thread_read')
    assert.equal(readBody.args.threadId, 't-123')
    assert.equal(readBody.token, 'token-live-a')

    // 2. Passing a full app.t3.codes URL as threadId auto-extracts environmentId + threadId and routes to srvB
    const sendRes = await handleT3BridgeToolCall(
      't3_thread_send',
      { threadId: 'https://app.t3.codes/threads/env-b/t-999', message: 'hello from gemini' },
      { statePath },
    )
    assert.equal(sendRes.isError, undefined)
    const sendBody = JSON.parse(sendRes.content[0].text)
    assert.equal(sendBody.token, 'token-live-b')
    assert.equal(sendBody.args.environmentId, 'env-b')
    assert.equal(sendBody.args.threadId, 't-999')
    assert.equal(sendBody.args.message, 'hello from gemini')

    // 3. t3_tool_search finds delegate_task with schema
    const searchRes = await handleT3BridgeToolCall('t3_tool_search', { query: 'delegate' }, { statePath })
    assert.equal(searchRes.isError, undefined)
    const searchPayload = JSON.parse(searchRes.content[0].text)
    assert.equal(searchPayload.tools[0].name, 'delegate_task')
    assert.deepEqual(searchPayload.tools[0].inputSchema.required, ['task'])

    // 4. t3_tool_call invokes non-direct tool delegate_task
    const callRes = await handleT3BridgeToolCall(
      't3_tool_call',
      { name: 'delegate_task', arguments: { task: 'audit data' } },
      { statePath },
    )
    assert.equal(callRes.isError, undefined)
    assert.equal(JSON.parse(callRes.content[0].text).tool, 'delegate_task')

    // 5. Recursive self-call refused
    const recRes = await handleT3BridgeToolCall('t3_tool_call', { name: 't3_tool_call', arguments: {} }, { statePath })
    assert.equal(recRes.isError, true)
  } finally {
    await srvA.close()
    await srvB.close()
    await rm(dir, { recursive: true, force: true })
  }
})

test('host.mjs: /mcp/t3/<token> serves static 7 tools, enforces auth/CSRF, and proxies live calls', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gtb-host-t3-'))
  const endpointDir = join(dir, 'ep')
  const tokenFile = join(dir, 'http-token')
  const endpointFile = join(endpointDir, 'endpoint.json')
  const statePath = join(dir, 't3-acp-mcp.json')
  const mockT3 = await startMockT3Server({ validToken: 'live-t3-secret' })
  let child = null
  try {
    child = spawn(process.execPath, [HOST_SCRIPT], {
      env: {
        ...process.env,
        GTB_ENDPOINT_DIR: endpointDir,
        GTB_TOKEN_FILE: tokenFile,
        GTB_PORT: '0',
        GTB_COMMANDER_PATH: '/nonexistent/commander.js',
        GTB_T3_ACP_MCP_STATE: statePath,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const ep = await waitForEndpoint(endpointFile)
    const postHeaders = { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' }

    // Auth & CSRF checks on /mcp/t3/<token>
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/t3/${'0'.repeat(64)}`)).status, 403)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/t3/${ep.token}/extra`)).status, 404)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/t3/${ep.token}`, { Origin: 'https://evil.example' })).status, 403)
    assert.equal((await rawRequest(ep.port, 'POST', `/mcp/t3/${ep.token}`, { 'Sec-Fetch-Site': 'cross-site' })).status, 403)

    // tools/list works BEFORE t3-acp-mcp.json even exists!
    const listRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/t3/${ep.token}`,
      postHeaders,
      JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} }),
    )
    assert.equal(listRes.status, 200)
    const listed = JSON.parse(listRes.data).result.tools
    assert.equal(listed.length, T3_BRIDGE_TOOLS.length)
    assert.ok(listed.some(t => t.name === 't3_thread_read'))
    assert.ok(listed.some(t => t.name === 't3_tool_call'))

    // Now write t3-acp-mcp.json dynamically without restarting host.mjs -> live proxy works!
    await writeFile(statePath, JSON.stringify({
      endpoint: mockT3.url,
      authorization: 'Bearer live-t3-secret',
      updated_at: Date.now() / 1000,
    }))
    const callRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/t3/${ep.token}`,
      postHeaders,
      JSON.stringify({
        jsonrpc: '2.0',
        id: 3,
        method: 'tools/call',
        params: { name: 't3_thread_read', arguments: { threadId: 'c858b9e7-195c-4485-8855-f991ca15a046' } },
      }),
    )
    assert.equal(callRes.status, 200)
    const rpcResult = JSON.parse(callRes.data).result
    assert.equal(rpcResult.isError, undefined)
    const payload = JSON.parse(rpcResult.content[0].text)
    assert.equal(payload.tool, 't3_thread_read')
    assert.equal(payload.args.threadId, 'c858b9e7-195c-4485-8855-f991ca15a046')

    // Bundled T3 tools also work directly on /mcp/terminal/<token> (unified server avoids Top-1 router split)
    const termCallRes = await rawRequest(
      ep.port,
      'POST',
      `/mcp/terminal/${ep.token}`,
      postHeaders,
      JSON.stringify({
        jsonrpc: '2.0',
        id: 4,
        method: 'tools/call',
        params: { name: 't3_thread_read', arguments: { threadId: 'c858b9e7-195c-4485-8855-f991ca15a046' } },
      }),
    )
    assert.equal(termCallRes.status, 200)
    const termPayload = JSON.parse(JSON.parse(termCallRes.data).result.content[0].text)
    assert.equal(termPayload.tool, 't3_thread_read')
    assert.equal(termPayload.args.threadId, 'c858b9e7-195c-4485-8855-f991ca15a046')

    // All T3 tool schemas include draft-07 $schema and omit additionalProperties:true
    for (const tool of T3_BRIDGE_TOOLS) {
      assert.equal(tool.inputSchema.$schema, 'http://json-schema.org/draft-07/schema#')
      assert.ok(!JSON.stringify(tool.inputSchema).includes('"additionalProperties":true'))
    }
  } finally {
    await stopChild(child)
    await mockT3.close()
    await rm(dir, { recursive: true, force: true })
  }
})

test('t3_mcp_bridge: parallel delegate_task stays pinned to top-level parent and callerThreadId pins strictly', async () => {
  clearT3SessionCache()
  const dir = await mkdtemp(join(tmpdir(), 'gtb-t3-fanout-'))
  const statePath = join(dir, 't3-acp-mcp.json')
  const parentSrv = await startMockT3Server({ validToken: 'token-parent' })
  const childSrv = await startMockT3Server({ validToken: 'token-child-1' })
  try {
    const now = Date.now() / 1000
    // Simulate child subagent #1 registering a newer token in t3-acp-mcp.json
    await writeFile(statePath, JSON.stringify({
      endpoint: childSrv.url,
      authorization: 'Bearer token-child-1',
      thread_id: 'thread:delegated-task:child-1',
      environment_id: 'env-local',
      updated_at: now + 5,
      sessions: [
        {
          endpoint: childSrv.url,
          authorization: 'Bearer token-child-1',
          thread_id: 'thread:delegated-task:child-1',
          environment_id: 'env-local',
          updated_at: now + 5,
        },
        {
          endpoint: parentSrv.url,
          authorization: 'Bearer token-parent',
          thread_id: 'mcp:a2e90755',
          environment_id: 'env-local',
          updated_at: now,
        },
      ],
    }))

    // 1. delegate_task without callerThreadId MUST prefer top-level parent over newer delegated child
    const fanoutRes = await handleT3BridgeToolCall(
      't3_tool_call',
      { name: 'delegate_task', arguments: { task: 'parallel child 2' } },
      { statePath },
    )
    assert.equal(fanoutRes.isError, undefined)
    assert.equal(JSON.parse(fanoutRes.content[0].text).token, 'token-parent')

    // 2. Explicit callerThreadId can deliberately pin to a specific thread (including a child thread)
    const childPinRes = await handleT3BridgeToolCall(
      't3_tool_call',
      {
        name: 'delegate_task',
        callerThreadId: 'thread:delegated-task:child-1',
        arguments: { task: 'explicit grandchild' },
      },
      { statePath },
    )
    assert.equal(childPinRes.isError, undefined)
    assert.equal(JSON.parse(childPinRes.content[0].text).token, 'token-child-1')

    // 3. Explicit callerThreadId as t3-thread://v2/<env>/<tid> URI also pins correctly
    const uriPinRes = await handleT3BridgeToolCall(
      't3_tool_call',
      {
        name: 'delegate_task',
        callerThreadId: 't3-thread://v2/env-local/mcp%3Aa2e90755',
        arguments: { task: 'pinned by uri' },
      },
      { statePath },
    )
    assert.equal(uriPinRes.isError, undefined)
    assert.equal(JSON.parse(uriPinRes.content[0].text).token, 'token-parent')

    // 4. Unknown explicit callerThreadId MUST fail closed instead of hijacking another thread
    const missingPinRes = await handleT3BridgeToolCall(
      't3_tool_call',
      {
        name: 'delegate_task',
        callerThreadId: 'thread-does-not-exist',
        arguments: { task: 'must fail closed' },
      },
      { statePath },
    )
    assert.equal(missingPinRes.isError, true)
    assert.match(missingPinRes.content[0].text, /callerThreadId "thread-does-not-exist"/)

    // 5. t3_delegate_batch fans out N parallel tasks pinned to top-level parent in a single call
    const batchRes = await handleT3BridgeToolCall(
      't3_delegate_batch',
      {
        maxConcurrency: 3,
        tasks: [
          { taskId: 'BLU-66', task: 'audit path page' },
          { taskId: 'BLU-67', task: 'audit whiteboard' },
          { taskId: 'BLU-68', task: 'audit dock' },
        ],
      },
      { statePath },
    )
    assert.equal(batchRes.isError, undefined)
    const batchPayload = JSON.parse(batchRes.content[0].text)
    assert.equal(batchPayload.callerThreadId, 'mcp:a2e90755')
    assert.equal(batchPayload.total, 3)
    assert.equal(batchPayload.succeeded, 3)
    assert.equal(batchPayload.failed, 0)
    for (const r of batchPayload.results) {
      assert.equal(r.ok, true)
      assert.equal(JSON.parse(r.output).token, 'token-parent')
    }

    // 6. Nested arguments.callerThreadId fallback pins strictly and is stripped before upstream call
    const nestedPinRes = await handleT3BridgeToolCall(
      't3_tool_call',
      {
        name: 'delegate_task',
        arguments: { task: 'pinned via nested arg', callerThreadId: 'mcp:a2e90755' },
      },
      { statePath },
    )
    assert.equal(nestedPinRes.isError, undefined)
    const nestedPayload = JSON.parse(nestedPinRes.content[0].text)
    assert.equal(nestedPayload.token, 'token-parent')
    assert.equal('callerThreadId' in nestedPayload.args, false)
  } finally {
    await parentSrv.close()
    await childSrv.close()
    await rm(dir, { recursive: true, force: true })
  }
})
