// Privileged host. Runs outside Gemini's task sandbox (started by the macOS menu bar app
// or Windows system tray app) and serves the bridged Desktop Commander MCP over Streamable
// HTTP on 127.0.0.1 with a per-launch bearer token. The sandboxed stdio proxy forwards here.
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { chmod, mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { homedir, hostname } from 'node:os'
import { dirname, join } from 'node:path'
import { closeBridge, createBridgeServer, getBridgeHealth, loadShellEnv, warmBridge } from './bridge.mjs'
import { createEgoMcpServer } from './ego_mcp_bridge.mjs'
import { isAuthorizedSource, parseAllowedPeers, resolvePeerBindAddress } from './peer_net.mjs'
import { createT3McpServer } from './t3_mcp_bridge.mjs'

const IS_WIN = process.platform === 'win32'
const DEFAULT_ENDPOINT_DIR = IS_WIN
  ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'gemini-mcp', 'terminal-bridge')
  : join(homedir(), '.local', 'share', 'gemini-mcp', 'terminal-bridge')

function expandHome(value) {
  if (typeof value !== 'string') return ''
  const trimmed = value.trim()
  if (trimmed === '~') return homedir()
  if (trimmed.startsWith('~/') || trimmed.startsWith('~\\')) {
    return join(homedir(), trimmed.slice(2))
  }
  return trimmed
}

export const ENDPOINT_DIR = expandHome(process.env.GTB_ENDPOINT_DIR) || DEFAULT_ENDPOINT_DIR
const CONFIG_FILE = expandHome(process.env.GTB_HOST_CONFIG) || join(ENDPOINT_DIR, 'host-config.json')

async function loadHostConfig() {
  try {
    const raw = await readFile(CONFIG_FILE, 'utf8')
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch (err) {
    if (err?.code !== 'ENOENT') {
      console.error(`[gemini-terminal-bridge] ignoring invalid ${CONFIG_FILE}: ${err.message}`)
    }
    return {}
  }
}

const fileConfig = await loadHostConfig()
const envPort = process.env.GTB_PORT
const PORT = envPort !== undefined && envPort !== ''
  ? Number(envPort)
  : Number(fileConfig.port || 0)
const TOKEN_FILE = expandHome(process.env.GTB_TOKEN_FILE) || expandHome(fileConfig.tokenFile)
const PEER_BIND_SPEC = process.env.GTB_PEER_BIND !== undefined
  ? process.env.GTB_PEER_BIND
  : (fileConfig.peerBind || '')
const ALLOWED_PEERS = parseAllowedPeers(
  process.env.GTB_ALLOWED_PEERS !== undefined
    ? process.env.GTB_ALLOWED_PEERS
    : (fileConfig.allowedPeers || [])
)
const MIRROR_ENDPOINT_DIRS = Array.from(new Set(
  (Array.isArray(fileConfig.mirrorEndpointDirs) ? fileConfig.mirrorEndpointDirs : [])
    .map(expandHome)
    .filter(dir => dir && dir !== ENDPOINT_DIR)
))
const ALL_ENDPOINT_DIRS = [ENDPOINT_DIR, ...MIRROR_ENDPOINT_DIRS]

for (const dir of ALL_ENDPOINT_DIRS) {
  await mkdir(dir, { recursive: true, mode: 0o700 })
}

async function loadOrCreateToken() {
  if (process.env.GTB_TOKEN) return process.env.GTB_TOKEN
  if (TOKEN_FILE) {
    await mkdir(dirname(TOKEN_FILE), { recursive: true, mode: 0o700 })
    try {
      const existing = (await readFile(TOKEN_FILE, 'utf8')).trim()
      if (/^[0-9a-f]{64}$/.test(existing)) return existing
    } catch {}
    const fresh = randomBytes(32).toString('hex')
    try {
      await writeFile(TOKEN_FILE, fresh + '\n', { flag: 'wx', mode: 0o600 })
      if (!IS_WIN) await chmod(TOKEN_FILE, 0o600)
      return fresh
    } catch (err) {
      if (err?.code === 'EEXIST') {
        const existing = (await readFile(TOKEN_FILE, 'utf8')).trim()
        if (/^[0-9a-f]{64}$/.test(existing)) return existing
      }
      const tmp = `${TOKEN_FILE}.${process.pid}.tmp`
      await writeFile(tmp, fresh + '\n', { mode: 0o600 })
      if (!IS_WIN) await chmod(tmp, 0o600)
      await rename(tmp, TOKEN_FILE)
      return fresh
    }
  }
  return randomBytes(32).toString('hex')
}

const token = await loadOrCreateToken()
const tokenBuf = Buffer.from(token)
const expected = Buffer.from('Bearer ' + token)

function isAllowedNoOrigin(request) {
  return isAuthorizedSource(request, ALLOWED_PEERS)
}

function constantTimeEq(a, b) {
  return a.length === b.length && timingSafeEqual(a, b)
}

function authorizedHeader(request) {
  return isAllowedNoOrigin(request) && constantTimeEq(Buffer.from(request.headers.authorization || ''), expected)
}

function authorizedPathToken(request, candidate) {
  return isAllowedNoOrigin(request) && constantTimeEq(Buffer.from(candidate || ''), tokenBuf)
}

async function readBody(request) {
  const chunks = []
  let size = 0
  for await (const chunk of request) {
    size += chunk.length
    if (size > 4_000_000) throw new Error('Request too large')
    chunks.push(chunk)
  }
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : undefined
}

const startedAtMs = Date.now()
let inflightCalls = 0
let activePeerBind = ''

function configureServerTimeouts(srv) {
  srv.requestTimeout = 16 * 60 * 1000 // allow long terminal commands and tasks (max 900s)
  srv.keepAliveTimeout = 65 * 1000 // stay above URLSession / HTTP/1.1 client idle pool reuse window
  srv.headersTimeout = 70 * 1000
  srv.on('connection', socket => {
    socket.setKeepAlive(true, 15_000)
    socket.setNoDelay(true)
  })
}

async function handleHttpRequest(request, response) {
  let pathname
  try {
    pathname = new URL(request.url || '/', 'http://127.0.0.1').pathname
  } catch {
    return void response.writeHead(400).end()
  }
  if (pathname === '/health' || pathname === '/healthz') {
    if (!isAllowedNoOrigin(request)) return void response.writeHead(403).end()
    const body = JSON.stringify({
      ok: true,
      host: hostname(),
      pid: process.pid,
      uptimeSec: Math.round((Date.now() - startedAtMs) / 1000),
      inflightCalls,
      peerBind: activePeerBind || null,
      routes: ['/mcp/terminal', '/mcp/t3', '/mcp/ego'],
      bridge: getBridgeHealth(),
    })
    response.writeHead(200, { 'Content-Type': 'application/json' }).end(body)
    return
  }
  let route = null
  let authed = false
  if (pathname === '/mcp' || pathname === '/mcp/terminal') {
    route = 'terminal'
    authed = authorizedHeader(request)
  } else if (pathname.startsWith('/mcp/terminal/')) {
    const pathToken = pathname.slice('/mcp/terminal/'.length)
    if (pathToken.includes('/')) return void response.writeHead(404).end()
    route = 'terminal'
    authed = authorizedPathToken(request, pathToken)
  } else if (pathname === '/mcp/t3') {
    route = 't3'
    authed = authorizedHeader(request)
  } else if (pathname.startsWith('/mcp/t3/')) {
    const pathToken = pathname.slice('/mcp/t3/'.length)
    if (pathToken.includes('/')) return void response.writeHead(404).end()
    route = 't3'
    authed = authorizedPathToken(request, pathToken)
  } else if (pathname === '/mcp/ego') {
    route = 'ego'
    authed = authorizedHeader(request)
  } else if (pathname.startsWith('/mcp/ego/')) {
    const pathToken = pathname.slice('/mcp/ego/'.length)
    if (pathToken.includes('/')) return void response.writeHead(404).end()
    route = 'ego'
    authed = authorizedPathToken(request, pathToken)
  } else {
    return void response.writeHead(404).end()
  }
  if (!authed) return void response.writeHead(403).end()
  if (request.method === 'DELETE') return void response.writeHead(204).end()
  if (request.method !== 'POST') {
    return void response.writeHead(405, { Allow: 'POST, DELETE' }).end()
  }

  // Stateless HTTP wrapper around the long-lived Desktop Commander child,
  // the dynamic T3 Code MCP bridge, or the multi-host Ego Lite MCP bridge.
  const abortController = new AbortController()
  const server = route === 't3'
    ? createT3McpServer()
    : route === 'ego'
      ? createEgoMcpServer({ envProvider: loadShellEnv })
      : createBridgeServer({ signal: abortController.signal })
  const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true })
  inflightCalls += 1
  let cleanedUp = false
  const cleanup = () => {
    if (cleanedUp) return
    cleanedUp = true
    inflightCalls = Math.max(0, inflightCalls - 1)
    if (!response.writableEnded) {
      abortController.abort(new Error('HTTP client disconnected'))
    }
    transport.close()
    server.close()
  }
  response.on('close', cleanup)
  response.on('finish', cleanup)
  try {
    await server.connect(transport)
    await transport.handleRequest(request, response, await readBody(request))
  } catch (error) {
    if (!response.headersSent) {
      response.writeHead(400, { 'Content-Type': 'application/json' })
      response.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32700, message: error.message }, id: null }))
    }
  } finally {
    if (response.writableEnded) cleanup()
  }
}

const http = createServer(handleHttpRequest)
configureServerTimeouts(http)

await new Promise((resolve, reject) => {
  http.once('error', reject)
  http.listen(PORT, '127.0.0.1', resolve)
})
async function writeEndpointFile(dir, payload) {
  const endpointFile = join(dir, 'endpoint.json')
  const temporary = join(dir, `.endpoint-${process.pid}`)
  await writeFile(temporary, payload, { mode: 0o600 })
  if (!IS_WIN) await chmod(temporary, 0o600)
  try {
    await rename(temporary, endpointFile)
  } catch {
    // On Windows, rename can fail if another process briefly holds the target file open.
    await writeFile(endpointFile, payload, { mode: 0o600 })
    await unlink(temporary).catch(() => {})
  }
}

const port = http.address().port
const payload = JSON.stringify({ port, token, pid: process.pid })
let stopping = false
let peerHttp = null
let peerRetryTimer = null

async function startPeerListener() {
  if (!PEER_BIND_SPEC || ALLOWED_PEERS.size === 0 || peerHttp || stopping) return
  let bindIp = ''
  try {
    bindIp = resolvePeerBindAddress(PEER_BIND_SPEC)
  } catch (err) {
    console.error(`[gemini-terminal-bridge] peer listener disabled: ${err.message}`)
    return
  }
  if (!bindIp) {
    console.error('[gemini-terminal-bridge] Tailscale IPv4 not detected yet; will retry peer bind in 10s')
    peerRetryTimer = setTimeout(() => {
      peerRetryTimer = null
      void startPeerListener()
    }, 10_000)
    peerRetryTimer.unref()
    return
  }
  const srv = createServer(handleHttpRequest)
  configureServerTimeouts(srv)
  try {
    await new Promise((resolve, reject) => {
      srv.once('error', reject)
      srv.listen(port, bindIp, resolve)
    })
    peerHttp = srv
    activePeerBind = `${bindIp}:${port}`
    console.error(`[gemini-terminal-bridge] Tailscale peer listener on ${activePeerBind} (allowed=${Array.from(ALLOWED_PEERS).join(',')})`)
  } catch (err) {
    console.error(`[gemini-terminal-bridge] peer bind on ${bindIp}:${port} failed: ${err.message}; retrying in 15s`)
    try { srv.close() } catch {}
    peerRetryTimer = setTimeout(() => {
      peerRetryTimer = null
      void startPeerListener()
    }, 15_000)
    peerRetryTimer.unref()
  }
}

// A client can stop the process as soon as it observes endpoint.json. Install
// signal handlers before publication and drain pending writes before cleanup.
let publishing
async function stop() {
  if (stopping) return
  stopping = true
  await publishing?.catch(() => {})
  if (peerRetryTimer) clearTimeout(peerRetryTimer)
  for (const dir of ALL_ENDPOINT_DIRS) {
    const endpointFile = join(dir, 'endpoint.json')
    try {
      const published = JSON.parse(await readFile(endpointFile, 'utf8'))
      if (published.pid === process.pid && published.token === token) await unlink(endpointFile)
    } catch {}
  }
  await closeBridge()
  if (peerHttp) {
    try { peerHttp.close() } catch {}
  }
  http.close(() => process.exit(0))
  setTimeout(() => process.exit(0), 1000).unref()
}
process.on('SIGTERM', stop)
process.on('SIGINT', stop)
if (IS_WIN) process.on('SIGBREAK', stop)

publishing = (async () => {
  for (const dir of ALL_ENDPOINT_DIRS) {
    if (stopping) break
    await writeEndpointFile(dir, payload)
  }
})()
await publishing
if (!stopping) {
  console.error(`[gemini-terminal-bridge] listening on 127.0.0.1:${port}`)
  void startPeerListener()
  warmBridge()
}
