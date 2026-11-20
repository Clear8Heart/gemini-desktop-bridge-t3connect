// Privileged host. Runs OUTSIDE Gemini's task sandbox (started by the menu bar app,
// which holds the Accessibility and Screen Recording permissions) and serves MCP over
// Streamable HTTP on 127.0.0.1 with a bearer token. The sandboxed proxy forwards to it.
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { chmod, mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { closeDesktop, desktop } from './desktop.mjs'
import { INSTRUCTIONS, registerTools } from './tools.mjs'
import { BRIDGED, bridgeServer, closeBridges } from './bridge.mjs'

export const ENDPOINT_DIR = join(homedir(), '.local', 'share', 'gemini-mcp', 'computer-use')
const ENDPOINT_FILE = join(ENDPOINT_DIR, 'endpoint.json')
const PORT = Number(process.env.GCU_PORT || 0)
const token = process.env.GCU_TOKEN || randomBytes(32).toString('hex')
const expected = Buffer.from('Bearer ' + token)

function authorized(request) {
  const given = Buffer.from(request.headers.authorization || '')
  return request.socket.remoteAddress === '127.0.0.1'
    && !request.headers.origin // browsers always send Origin; the proxy never does
    && given.length === expected.length
    && timingSafeEqual(given, expected)
}

async function readBody(request) {
  const chunks = []
  let size = 0
  for await (const chunk of request) {
    size += chunk.length
    if (size > 1_000_000) throw new Error('Request too large')
    chunks.push(chunk)
  }
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : undefined
}

const http = createServer(async (request, response) => {
  if (request.url === '/health') {
    response.writeHead(200, { 'Content-Type': 'application/json' }).end('{"ok":true}')
    return
  }
  // /mcp = computer use; /mcp/<name> = a bridged stdio server (e.g. /mcp/terminal).
  const route = request.url === '/mcp' ? 'computer-use' : request.url.match(/^\/mcp\/([a-z-]+)$/)?.[1]
  if (!route || (route !== 'computer-use' && !BRIDGED[route])) return void response.writeHead(404).end()
  if (!authorized(request)) return void response.writeHead(403).end()
  if (request.method !== 'POST') return void response.writeHead(405).end()

  // Stateless mode: a fresh MCP server per request. Screen state lives in module scope.
  let server
  if (route === 'computer-use') {
    server = new McpServer({ name: 'gemini-computer-use', version: '2.0.0' }, { instructions: INSTRUCTIONS })
    registerTools(server)
  } else {
    server = bridgeServer(route)
  }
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
http.requestTimeout = 11 * 60 * 1000 // long terminal commands

await mkdir(ENDPOINT_DIR, { recursive: true, mode: 0o700 })
await new Promise((resolve, reject) => {
  http.once('error', reject)
  http.listen(PORT, '127.0.0.1', resolve)
})
const port = http.address().port
const temporary = join(ENDPOINT_DIR, `.endpoint-${process.pid}`)
await writeFile(temporary, JSON.stringify({ port, token, pid: process.pid }), { mode: 0o600 })
await chmod(temporary, 0o600)
await rename(temporary, ENDPOINT_FILE)
console.error(`[gemini-computer-use] listening on 127.0.0.1:${port}`)

// Warm up agent-desktop and report permission state in the log.
desktop('permissions').then(
  state => console.error('[gemini-computer-use] permissions', JSON.stringify(state)),
  error => console.error('[gemini-computer-use] agent-desktop not ready:', error.message),
)

async function stop() {
  try {
    const published = JSON.parse(await readFile(ENDPOINT_FILE, 'utf8'))
    if (published.token === token) await unlink(ENDPOINT_FILE)
  } catch {}
  await closeDesktop()
  await closeBridges()
  http.close(() => process.exit(0))
  setTimeout(() => process.exit(0), 1000).unref()
}
process.on('SIGTERM', stop)
process.on('SIGINT', stop)
