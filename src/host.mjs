// Privileged host. Runs outside Gemini's task sandbox (started by the macOS menu bar app
// or Windows system tray app) and serves the bridged Desktop Commander MCP over Streamable
// HTTP on 127.0.0.1 with a per-launch bearer token. The sandboxed stdio proxy forwards here.
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { chmod, mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { closeBridge, createBridgeServer } from './bridge.mjs'

const IS_WIN = process.platform === 'win32'
const DEFAULT_ENDPOINT_DIR = IS_WIN
  ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'gemini-mcp', 'terminal-bridge')
  : join(homedir(), '.local', 'share', 'gemini-mcp', 'terminal-bridge')

export const ENDPOINT_DIR = process.env.GTB_ENDPOINT_DIR || DEFAULT_ENDPOINT_DIR
const ENDPOINT_FILE = join(ENDPOINT_DIR, 'endpoint.json')
const PORT = Number(process.env.GTB_PORT || 0)
const token = process.env.GTB_TOKEN || randomBytes(32).toString('hex')
const expected = Buffer.from('Bearer ' + token)

function authorized(request) {
  const given = Buffer.from(request.headers.authorization || '')
  const remote = request.socket.remoteAddress
  return (remote === '127.0.0.1' || remote === '::ffff:127.0.0.1')
    && !request.headers.origin // browsers always send Origin; the stdio proxy never does
    && given.length === expected.length
    && timingSafeEqual(given, expected)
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

const http = createServer(async (request, response) => {
  if (request.url === '/health') {
    response.writeHead(200, { 'Content-Type': 'application/json' }).end('{"ok":true}')
    return
  }
  if (request.url !== '/mcp' && request.url !== '/mcp/terminal') {
    return void response.writeHead(404).end()
  }
  if (!authorized(request)) return void response.writeHead(403).end()
  if (request.method !== 'POST') return void response.writeHead(405).end()

  // Stateless HTTP wrapper around the single long-lived Desktop Commander child.
  const server = createBridgeServer()
  const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true })
  response.on('close', () => { transport.close(); server.close() })
  try {
    await server.connect(transport)
    await transport.handleRequest(request, response, await readBody(request))
  } catch (error) {
    if (!response.headersSent) {
      response.writeHead(400, { 'Content-Type': 'application/json' })
      response.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32700, message: error.message }, id: null }))
    }
  }
})
http.requestTimeout = 16 * 60 * 1000 // allow long terminal commands and tasks (max 900s)

await mkdir(ENDPOINT_DIR, { recursive: true, mode: 0o700 })
await new Promise((resolve, reject) => {
  http.once('error', reject)
  http.listen(PORT, '127.0.0.1', resolve)
})
const port = http.address().port
const payload = JSON.stringify({ port, token, pid: process.pid })
const temporary = join(ENDPOINT_DIR, `.endpoint-${process.pid}`)
await writeFile(temporary, payload, { mode: 0o600 })
if (!IS_WIN) await chmod(temporary, 0o600)
try {
  await rename(temporary, ENDPOINT_FILE)
} catch {
  // On Windows, rename can fail if another process briefly holds the target file open.
  await writeFile(ENDPOINT_FILE, payload, { mode: 0o600 })
  await unlink(temporary).catch(() => {})
}
console.error(`[gemini-terminal-bridge] listening on 127.0.0.1:${port}`)

async function stop() {
  try {
    const published = JSON.parse(await readFile(ENDPOINT_FILE, 'utf8'))
    if (published.token === token) await unlink(ENDPOINT_FILE)
  } catch {}
  await closeBridge()
  http.close(() => process.exit(0))
  setTimeout(() => process.exit(0), 1000).unref()
}
process.on('SIGTERM', stop)
process.on('SIGINT', stop)
if (IS_WIN) process.on('SIGBREAK', stop)
