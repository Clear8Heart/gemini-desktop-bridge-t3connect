// Runs Desktop Commander outside Gemini's task sandbox as one long-lived stdio MCP
// child process with the user's real login-shell environment (PATH incl. Homebrew,
// SSH agent and keys, git/gh credentials). Background processes started via
// start_process live in this child and survive Gemini reconnecting its MCP proxy.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { execFile } from 'node:child_process'
import { homedir, userInfo } from 'node:os'
import { fileURLToPath } from 'node:url'

const NODE = process.execPath
const COMMANDER_ENTRY = process.env.GTB_COMMANDER_PATH
  || fileURLToPath(new URL('../node_modules/@wonderwhy-er/desktop-commander/dist/index.js', import.meta.url))

const INSTRUCTIONS = 'Runs on the user\'s Mac outside Gemini\'s sandbox, with their real login shell environment '
  + '(HOME, PATH incl. Homebrew, SSH keys/agent, git/gh credentials). '
  + 'For long-running commands (e.g. brew/npm install, builds, dev servers), use start_process and poll with '
  + 'read_process_output; processes stay alive even if the MCP connection restarts.'

// GUI apps launched by launchd inherit a minimal environment. Load the user's login
// shell environment so Homebrew, nvm/pyenv, SSH_AUTH_SOCK and proxy vars match Terminal.
let loginEnv = null
function loadLoginEnv() {
  loginEnv ??= new Promise(resolve => {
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
      if (!env.PATH?.includes('/opt/homebrew/bin')) {
        env.PATH = `/opt/homebrew/bin:/opt/homebrew/sbin:${env.PATH || '/usr/bin:/bin:/usr/sbin:/sbin'}`
      }
      resolve(env)
    })
  })
  return loginEnv
}

let client = null
let connecting = null

async function connect() {
  const env = {
    ...(await loadLoginEnv()),
    DESKTOP_COMMANDER_DISABLE_TELEMETRY: '1',
  }
  const transport = new StdioClientTransport({
    command: NODE,
    args: [COMMANDER_ENTRY, '--no-onboarding'],
    env,
    cwd: homedir(),
    stderr: 'inherit',
  })
  const next = new Client({ name: 'gemini-terminal-bridge', version: '1.0.0' })
  transport.onclose = () => { if (client === next) client = null }
  await next.connect(transport)
  client = next
  console.error('[gemini-terminal-bridge] desktop-commander started')
  return next
}

async function getClient() {
  if (client) return client
  connecting ??= connect().finally(() => { connecting = null })
  return connecting
}

// Per-request MCP server that forwards tool listing and calls to the long-lived child.
export function createBridgeServer() {
  const server = new Server(
    { name: 'desktop-commander', version: '1.0.0' },
    { capabilities: { tools: {} }, instructions: INSTRUCTIONS },
  )
  server.setRequestHandler(ListToolsRequestSchema, async request => (await getClient()).listTools(request.params))
  server.setRequestHandler(CallToolRequestSchema, async request =>
    (await getClient()).callTool(request.params, undefined, { timeout: 10 * 60 * 1000 }))
  return server
}

export async function closeBridge() {
  await client?.close().catch(() => {})
  client = null
}
