// Runs Desktop Commander outside Gemini's task sandbox as one long-lived stdio MCP
// child process with the user's real shell environment (PATH, SSH keys/agent, git/gh
// credentials). Background processes started via start_process live in this child and
// survive Gemini reconnecting its MCP proxy.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { execFile } from 'node:child_process'
import { appendFile, mkdir, stat, writeFile } from 'node:fs/promises'
import { homedir, userInfo } from 'node:os'
import { createHash } from 'node:crypto'
import { basename, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  appendTaskTool,
  handleTaskToolCall,
  interceptToolCall,
  parseStartProcessTaskCommand,
} from './task_guard.mjs'
import {
  appendT3BridgeTools,
  handleT3BridgeToolCall,
  isT3BridgeTool,
} from './t3_mcp_bridge.mjs'
import {
  appendEgoBridgeTools,
  handleEgoBridgeToolCall,
  isEgoBridgeTool,
  parseStartProcessEgoCommand,
} from './ego_mcp_bridge.mjs'

const IS_WIN = process.platform === 'win32'
const NODE = process.execPath
const COMMANDER_ENTRY = process.env.GTB_COMMANDER_PATH
  || fileURLToPath(new URL('../node_modules/@wonderwhy-er/desktop-commander/dist/index.js', import.meta.url))
const DEFAULT_TOOL_EVENTS_PATH = IS_WIN
  ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'gemini-mcp', 'terminal-bridge', 'tool-events.jsonl')
  : join(homedir(), '.local', 'share', 'gemini-mcp', 'terminal-bridge', 'tool-events.jsonl')
const MAX_TOOL_EVENTS_BYTES = 256 * 1024

function shortPathLabel(raw) {
  if (typeof raw !== 'string' || !raw.trim()) return ''
  const parts = raw.trim().replace(/\\/g, '/').split('/').filter(Boolean)
  if (!parts.length) return raw.trim().slice(0, 64)
  return parts.slice(-2).join('/').slice(0, 72)
}

function sanitizeSummaryLine(raw, maxLen = 72) {
  if (typeof raw !== 'string') return ''
  const oneLine = raw.replace(/[\r\n\t]+/g, ' ').replace(/\s+/g, ' ').trim()
  if (!oneLine) return ''
  // Mask bearer/secret-like tokens and long hex/base64 blobs.
  const masked = oneLine
    .replace(/\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}/gi, '$1<redacted>')
    .replace(/\b(token|password|passwd|secret|api_?key|authorization)\s*[:=]\s*\S+/gi, '$1=<redacted>')
    .replace(/\b[0-9a-f]{32,}\b/gi, '<hex>')
  return masked.length > maxLen ? `${masked.slice(0, maxLen - 1)}…` : masked
}

export function summarizeToolCall(name, args) {
  const input = (args && typeof args === 'object' && !Array.isArray(args)) ? args : {}
  switch (name) {
    case 'start_process':
      return sanitizeSummaryLine(input.command, 72)
    case 'interact_with_process':
      return input.pid ? `pid=${input.pid}` : ''
    case 'read_process_output':
    case 'force_terminate':
      return input.pid ? `pid=${input.pid}` : ''
    case 'read_file':
    case 'write_file':
    case 'edit_block':
    case 'get_file_info':
    case 'list_directory':
    case 'create_directory':
      return shortPathLabel(input.path || input.file_path)
    case 'move_file':
      return `${shortPathLabel(input.source)} -> ${shortPathLabel(input.destination)}`.trim()
    case 'read_multiple_files':
      return Array.isArray(input.paths) ? `${input.paths.length} files` : ''
    case 'start_search':
      return sanitizeSummaryLine(input.pattern || shortPathLabel(input.path), 64)
    case 'task': {
      const t = typeof input.task === 'string' ? input.task : ''
      const target = typeof input.target === 'string' ? ` (${input.target})` : ''
      const host = typeof input.host === 'string' ? ` (${input.host})` : ''
      return sanitizeSummaryLine(`${t}${target || host}`, 64)
    }
    case 'ego_run':
    case 'ego_status':
    case 'ego_guide': {
      const host = typeof input.host === 'string' && input.host.trim() ? input.host.trim() : (name === 'ego_status' ? 'all' : 'local')
      const topic = typeof input.topic === 'string' && input.topic.trim() ? ` ${input.topic.trim()}` : ''
      return sanitizeSummaryLine(`host=${host}${topic}`, 64)
    }
    case 't3_thread_read':
    case 't3_thread_send':
    case 't3_thread_wait':
      return typeof input.threadId === 'string' ? `thread=${basename(input.threadId).slice(0, 12)}` : ''
    case 't3_tool_call':
      return sanitizeSummaryLine(input.name, 64)
    case 't3_tool_search':
      return sanitizeSummaryLine(input.query, 64)
    default:
      return ''
  }
}

let toolEventDirReady = false
let toolEventWrites = 0

export async function recordToolEvent(event, { eventsPath = process.env.GTB_TOOL_EVENTS_PATH || DEFAULT_TOOL_EVENTS_PATH } = {}) {
  if (!eventsPath || process.env.GTB_DISABLE_TOOL_EVENTS === '1') return
  try {
    if (!toolEventDirReady || eventsPath !== DEFAULT_TOOL_EVENTS_PATH) {
      await mkdir(dirname(eventsPath), { recursive: true, mode: 0o700 })
      if (eventsPath === DEFAULT_TOOL_EVENTS_PATH) toolEventDirReady = true
    }
    toolEventWrites += 1
    if (toolEventWrites % 50 === 0) {
      const st = await stat(eventsPath).catch(() => null)
      if (st && st.size > MAX_TOOL_EVENTS_BYTES) {
        await writeFile(eventsPath, '', { mode: 0o600 })
      }
    }
    const line = JSON.stringify({ ts: Date.now() / 1000, ...event }) + '\n'
    await appendFile(eventsPath, line, { mode: 0o600 })
  } catch {
    // Best-effort telemetry only; never impact MCP tool calls.
  }
}

const TASK_GUARD_INSTRUCTIONS =
  ' High-risk, network, or remote commands (e.g. curl, wget, ssh, scp, nc, sudo, URLs, loopback probes) '
  + 'are intercepted on start_process/interact_with_process/read_file(isUrl) and return a ready-to-use '
  + 'template for the bundled `task` tool in this same terminal MCP (e.g. task(task="sh.exec", body="<UTF-8 base64>") '
  + 'or registered task IDs).'
  + ' Also bundles live T3 Code thread & environment tools (t3_thread_read, t3_thread_send, t3_thread_list, '
  + 't3_thread_wait, t3_environment_links, t3_tool_search, t3_tool_call) and multi-host Ego Lite browser '
  + 'tools (ego_status, ego_run, ego_guide across deemac, lamac, and win-mac) directly in this same MCP server.'

const INSTRUCTIONS = (IS_WIN
  ? 'Runs on the user\'s Windows PC outside Gemini\'s sandbox, with their real user environment '
    + '(USERPROFILE/HOME, PATH, SSH keys/agent, git/gh credentials). '
    + 'For long-running commands (e.g. npm/winget/choco install, builds, dev servers), use start_process and poll with '
    + 'read_process_output; processes stay alive even if the MCP connection restarts.'
  : 'Runs on the user\'s Mac outside Gemini\'s sandbox, with their real login shell environment '
    + '(HOME, PATH incl. Homebrew, SSH keys/agent, git/gh credentials). '
    + 'For long-running commands (e.g. brew/npm install, builds, dev servers), use start_process and poll with '
    + 'read_process_output; processes stay alive even if the MCP connection restarts.')
  + TASK_GUARD_INSTRUCTIONS

// GUI apps on macOS inherit a minimal environment from launchd; load the user's login shell env.
// On Windows, refresh Machine + User environment variables from the registry so newly installed
// CLI tools (git, gh, nvm, winget, etc.) are visible after restarting the service.
let cachedEnv = null

function loadWindowsEnv() {
  return new Promise(resolve => {
    const script = [
      '$m = [Environment]::GetEnvironmentVariables("Machine")',
      '$u = [Environment]::GetEnvironmentVariables("User")',
      '$out = @{}',
      'foreach ($k in $m.Keys) { $out[$k] = $m[$k] }',
      'foreach ($k in $u.Keys) { if ($k -ine "Path") { $out[$k] = $u[$k] } }',
      '$mp = [Environment]::GetEnvironmentVariable("Path", "Machine")',
      '$up = [Environment]::GetEnvironmentVariable("Path", "User")',
      '$out["Path"] = (@($mp, $up) | Where-Object { $_ }) -join ";"',
      '$out | ConvertTo-Json -Compress',
    ].join('; ')
    execFile(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-Command', script],
      { timeout: 8000, maxBuffer: 4 * 1024 * 1024, windowsHide: true },
      (error, stdout) => {
        const env = { ...process.env }
        if (!error && stdout?.trim()) {
          try {
            const parsed = JSON.parse(stdout)
            // Windows env var keys are case-insensitive; normalize Path into existing key.
            const pathKey = Object.keys(env).find(k => k.toLowerCase() === 'path') || 'Path'
            for (const [key, value] of Object.entries(parsed)) {
              if (typeof value !== 'string') continue
              if (key.toLowerCase() === 'path') {
                env[pathKey] = value
              } else {
                const existing = Object.keys(env).find(k => k.toLowerCase() === key.toLowerCase())
                env[existing || key] = value
              }
            }
          } catch {}
        }
        env.USERPROFILE = env.USERPROFILE || homedir()
        env.HOME = env.HOME || env.USERPROFILE
        resolve(env)
      },
    )
  })
}

function loadUnixEnv() {
  return new Promise(resolve => {
    const shell = userInfo().shell || '/bin/zsh'
    execFile(shell, ['-l', '-i', '-c', 'env -0'], { timeout: 8000, maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
      const env = { ...process.env }
      if (!error || stdout) {
        for (const entry of stdout.split('\0')) {
          const index = entry.indexOf('=')
          if (index > 0) env[entry.slice(0, index)] = entry.slice(index + 1)
        }
      }
      env.HOME = homedir()
      if (process.platform === 'darwin' && !env.PATH?.includes('/opt/homebrew/bin')) {
        env.PATH = `/opt/homebrew/bin:/opt/homebrew/sbin:${env.PATH || '/usr/bin:/bin:/usr/sbin:/sbin'}`
      }
      resolve(env)
    })
  })
}

export function loadShellEnv() {
  cachedEnv ??= IS_WIN ? loadWindowsEnv() : loadUnixEnv()
  return cachedEnv
}

let client = null
let connecting = null
let closed = false
let reconnectCount = 0
let lastConnectedAt = null
let lastBridgeError = null

const IDEMPOTENT_COMMANDER_TOOLS = new Set([
  'read_file',
  'read_multiple_files',
  'list_directory',
  'get_file_info',
  'start_search',
  'get_more_search_results',
  'get_config',
  'list_sessions',
  'list_processes',
  'read_process_output',
  'get_usage_stats',
  'get_recent_tool_calls',
])

function isTransportBrokenError(error) {
  const code = String(error?.code || '')
  const msg = String(error?.message || error || '')
  if (code === 'EPIPE' || code === 'ECONNRESET' || code === 'ERR_STREAM_DESTROYED' || code === -32000) {
    return true
  }
  return /\b(?:not connected|connection closed|transport(?:\s+is)?\s+closed|broken pipe|epipe|econnreset|eof)\b/i.test(msg)
}

async function resetClient(target = null) {
  const current = target || client
  if (!current) return
  if (client === current) client = null
  await current.close().catch(() => {})
}

// Only receipt an actual image block from a local read of a private, per-turn copy.
// The submitting process checks the returned bytes against the original digest.
export async function recordImageRead(params, response, home = homedir()) {
  const path = params?.arguments?.path
  if (params?.name !== 'read_file' || params.arguments?.isUrl || typeof path !== 'string' || response?.isError) return
  const root = join(home, 'Library/Application Support/Gemini Desktop Bridge/image-inputs')
  if (dirname(dirname(path)) !== root || !/^[0-9a-f]{32}$/.test(basename(dirname(path))) ||
      !/^(0[1-9]|10)\.(png|jpe?g|webp|gif)$/.test(basename(path))) return
  const block = response?.content?.find(x => x.type === 'image' && x.mimeType?.startsWith('image/') && x.data)
  if (!block || typeof block.data !== 'string') return
  const digest = createHash('sha256').update(Buffer.from(block.data, 'base64')).digest('hex')
  await writeFile(`${path}.read`, digest, { flag: 'wx', mode: 0o600 }).catch(() => {})
}

export function getBridgeHealth() {
  return {
    imageReceipts: 1,
    commanderConnected: Boolean(client),
    connecting: Boolean(connecting),
    closed,
    reconnectCount,
    lastConnectedAt,
    lastError: lastBridgeError,
  }
}

async function connect() {
  if (closed) throw new Error('bridge closed')
  const env = {
    ...(await loadShellEnv()),
    DESKTOP_COMMANDER_DISABLE_TELEMETRY: '1',
  }
  if (closed) throw new Error('bridge closed')
  const transport = new StdioClientTransport({
    command: NODE,
    args: [COMMANDER_ENTRY, '--no-onboarding'],
    env,
    cwd: homedir(),
    stderr: 'inherit',
  })
  const next = new Client({ name: 'gemini-terminal-bridge', version: '1.1.0' })
  const dropIfCurrent = reason => {
    if (reason) lastBridgeError = String(reason?.message || reason).slice(0, 200)
    if (client === next) client = null
  }
  transport.onclose = () => dropIfCurrent(null)
  transport.onerror = err => {
    console.error(`[gemini-terminal-bridge] desktop-commander transport error: ${err?.message || err}`)
    dropIfCurrent(err)
  }
  next.onclose = () => dropIfCurrent(null)
  next.onerror = err => {
    console.error(`[gemini-terminal-bridge] desktop-commander client error: ${err?.message || err}`)
    dropIfCurrent(err)
  }
  await next.connect(transport)
  if (closed) {
    await next.close().catch(() => {})
    throw new Error('bridge closed')
  }
  if (lastConnectedAt !== null) reconnectCount += 1
  lastConnectedAt = Date.now()
  lastBridgeError = null
  client = next
  console.error('[gemini-terminal-bridge] desktop-commander started')
  return next
}

async function getClient() {
  if (client) return client
  connecting ??= connect().finally(() => { connecting = null })
  return connecting
}

async function listToolsWithRecovery(params) {
  const first = await getClient()
  try {
    return await first.listTools(params)
  } catch (error) {
    if (!isTransportBrokenError(error) || closed) throw error
    lastBridgeError = String(error?.message || error).slice(0, 200)
    console.error(`[gemini-terminal-bridge] listTools transport broken (${lastBridgeError}); reconnecting`)
    await resetClient(first)
    return await (await getClient()).listTools(params)
  }
}

async function callCommanderWithRecovery(params) {
  const toolName = String(params?.name || '')
  const first = await getClient()
  try {
    return await first.callTool(params, undefined, { timeout: 10 * 60 * 1000 })
  } catch (error) {
    if (!isTransportBrokenError(error) || closed) throw error
    lastBridgeError = String(error?.message || error).slice(0, 200)
    console.error(`[gemini-terminal-bridge] callTool(${toolName}) transport broken (${lastBridgeError}); resetting child`)
    await resetClient(first)
    if (IDEMPOTENT_COMMANDER_TOOLS.has(toolName)) {
      return await (await getClient()).callTool(params, undefined, { timeout: 10 * 60 * 1000 })
    }
    throw error
  }
}

// Per-request MCP server that forwards tool listing and calls to the long-lived child,
// exposes the bundled `task` tool directly, and intercepts high-risk commands with a `task` template.
export function createBridgeServer({ signal = null } = {}) {
  const server = new Server(
    { name: 'desktop-commander', version: '1.1.0' },
    { capabilities: { tools: { listChanged: true } }, instructions: INSTRUCTIONS },
  )
  server.setRequestHandler(ListToolsRequestSchema, async request => {
    const result = await listToolsWithRecovery(request.params)
    return appendEgoBridgeTools(appendT3BridgeTools(appendTaskTool(result)))
  })
  server.setRequestHandler(CallToolRequestSchema, async request => {
    const params = request.params || {}
    const rawName = String(params.name || '')
    const startedAt = Date.now()
    let effectiveTool = rawName
    let effectiveSummary = summarizeToolCall(rawName, params.arguments)
    if (rawName === 'start_process') {
      const fbEgo = parseStartProcessEgoCommand(params.arguments?.command)
      if (fbEgo && !fbEgo.error) {
        effectiveTool = fbEgo.tool
        effectiveSummary = summarizeToolCall(fbEgo.tool, fbEgo.args)
      } else {
        const fbTask = parseStartProcessTaskCommand(params.arguments?.command)
        if (fbTask && !fbTask.error) {
          effectiveTool = 'task'
          effectiveSummary = summarizeToolCall('task', fbTask.args)
        }
      }
    }
    void recordToolEvent({ phase: 'start', tool: effectiveTool, summary: effectiveSummary })
    let response
    try {
      if (isT3BridgeTool(params.name)) {
        response = await handleT3BridgeToolCall(params.name, params.arguments)
      } else if (isEgoBridgeTool(params.name)) {
        const env = await loadShellEnv()
        response = await handleEgoBridgeToolCall(params.name, params.arguments, { env })
      } else if (params.name === 'task') {
        const env = await loadShellEnv()
        response = await handleTaskToolCall(params.arguments, { env, signal })
      } else if (params.name === 'start_process') {
        const fallbackEgo = parseStartProcessEgoCommand(params.arguments?.command)
        if (fallbackEgo) {
          if (fallbackEgo.error) {
            response = {
              isError: true,
              content: [{ type: 'text', text: `EgoRefused: ${fallbackEgo.error}` }],
            }
          } else {
            const env = await loadShellEnv()
            response = await handleEgoBridgeToolCall(fallbackEgo.tool, fallbackEgo.args, { env })
          }
        } else {
          const fallbackTask = parseStartProcessTaskCommand(params.arguments?.command)
          if (fallbackTask) {
            if (fallbackTask.error) {
              response = {
                isError: true,
                content: [{ type: 'text', text: `TaskRefused: ${fallbackTask.error}` }],
              }
            } else {
              const env = await loadShellEnv()
              response = await handleTaskToolCall(fallbackTask.args, { env, signal })
            }
          }
        }
      }
      if (!response) {
        const blocked = interceptToolCall(params.name, params.arguments)
        response = blocked || await callCommanderWithRecovery(params)
        if (!blocked && params.name === 'read_file') await recordImageRead(params, response)
      }
      void recordToolEvent({
        phase: 'end',
        tool: effectiveTool,
        summary: effectiveSummary,
        ms: Date.now() - startedAt,
        ok: !response?.isError,
      })
      return response
    } catch (error) {
      void recordToolEvent({
        phase: 'end',
        tool: effectiveTool,
        summary: effectiveSummary,
        ms: Date.now() - startedAt,
        ok: false,
      })
      throw error
    }
  })
  return server
}

export function warmBridge() {
  return getClient().catch(error => {
    console.error(`[gemini-terminal-bridge] warmup deferred: ${error?.message || error}`)
  })
}

export async function closeBridge() {
  closed = true
  const inflight = connecting
  if (inflight) {
    await inflight.catch(() => {})
  }
  await client?.close().catch(() => {})
  client = null
}
