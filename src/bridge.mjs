// Runs Desktop Commander outside Gemini's task sandbox as one long-lived stdio MCP
// child process with the user's real shell environment (PATH, SSH keys/agent, git/gh
// credentials). Background processes started via start_process live in this child and
// survive Gemini reconnecting its MCP proxy.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { execFile } from 'node:child_process'
import { homedir, userInfo } from 'node:os'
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
  transport.onclose = () => { if (client === next) client = null }
  await next.connect(transport)
  if (closed) {
    await next.close().catch(() => {})
    throw new Error('bridge closed')
  }
  client = next
  console.error('[gemini-terminal-bridge] desktop-commander started')
  return next
}

async function getClient() {
  if (client) return client
  connecting ??= connect().finally(() => { connecting = null })
  return connecting
}

// Per-request MCP server that forwards tool listing and calls to the long-lived child,
// exposes the bundled `task` tool directly, and intercepts high-risk commands with a `task` template.
export function createBridgeServer() {
  const server = new Server(
    { name: 'desktop-commander', version: '1.1.0' },
    { capabilities: { tools: { listChanged: true } }, instructions: INSTRUCTIONS },
  )
  server.setRequestHandler(ListToolsRequestSchema, async request => {
    const result = await (await getClient()).listTools(request.params)
    return appendEgoBridgeTools(appendT3BridgeTools(appendTaskTool(result)))
  })
  server.setRequestHandler(CallToolRequestSchema, async request => {
    const params = request.params || {}
    if (isT3BridgeTool(params.name)) {
      return handleT3BridgeToolCall(params.name, params.arguments)
    }
    if (isEgoBridgeTool(params.name)) {
      const env = await loadShellEnv()
      return handleEgoBridgeToolCall(params.name, params.arguments, { env })
    }
    if (params.name === 'task') {
      const env = await loadShellEnv()
      return handleTaskToolCall(params.arguments, { env })
    }
    if (params.name === 'start_process') {
      const fallbackEgo = parseStartProcessEgoCommand(params.arguments?.command)
      if (fallbackEgo) {
        if (fallbackEgo.error) {
          return {
            isError: true,
            content: [{ type: 'text', text: `EgoRefused: ${fallbackEgo.error}` }],
          }
        }
        const env = await loadShellEnv()
        return handleEgoBridgeToolCall(fallbackEgo.tool, fallbackEgo.args, { env })
      }
      const fallbackTask = parseStartProcessTaskCommand(params.arguments?.command)
      if (fallbackTask) {
        if (fallbackTask.error) {
          return {
            isError: true,
            content: [{ type: 'text', text: `TaskRefused: ${fallbackTask.error}` }],
          }
        }
        const env = await loadShellEnv()
        return handleTaskToolCall(fallbackTask.args, { env })
      }
    }
    const blocked = interceptToolCall(params.name, params.arguments)
    if (blocked) {
      return blocked
    }
    return (await getClient()).callTool(params, undefined, { timeout: 10 * 60 * 1000 })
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
