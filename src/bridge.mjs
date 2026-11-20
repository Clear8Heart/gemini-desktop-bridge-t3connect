// Bridges stdio MCP servers that need the user's real environment (shell, SSH keys,
// Homebrew, git credentials) out of Gemini's task sandbox. Each bridged server runs as one
// long-lived child of the host, so background processes it starts (installs, dev servers)
// survive Gemini restarting its MCP connection.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { execFile } from 'node:child_process'
import { homedir, userInfo } from 'node:os'
import { join } from 'node:path'

const NODE = process.execPath

export const BRIDGED = {
  terminal: {
    name: 'desktop-commander',
    command: NODE,
    args: [join(homedir(), '.local/share/gemini-mcp/node_modules/@wonderwhy-er/desktop-commander/dist/index.js'), '--no-onboarding'],
    env: { DESKTOP_COMMANDER_DISABLE_TELEMETRY: '1' },
    instructions: 'Runs on the user\'s Mac outside any sandbox, with their login shell environment '
      + '(PATH incl. Homebrew, SSH agent and keys, git/gh credentials). Long commands: use start_process, '
      + 'then poll with read_process_output; processes keep running between calls.',
  },
}

// GUI apps get a minimal environment from launchd. Load what the user's login shell sets
// (PATH from .zprofile/.zshrc, nvm, pyenv, SSH_AUTH_SOCK overrides, proxies...).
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
      if (!env.PATH?.includes('/opt/homebrew/bin')) env.PATH = `/opt/homebrew/bin:/opt/homebrew/sbin:${env.PATH || '/usr/bin:/bin:/usr/sbin:/sbin'}`
      resolve(env)
    })
  })
  return loginEnv
}

const clients = {}
const connecting = {}

async function connect(key) {
  const spec = BRIDGED[key]
  const env = { ...(await loadLoginEnv()), ...spec.env }
  const transport = new StdioClientTransport({ command: spec.command, args: spec.args, env, cwd: homedir(), stderr: 'inherit' })
  const client = new Client({ name: 'gemini-computer-use-bridge', version: '2.0.0' })
  transport.onclose = () => { if (clients[key] === client) delete clients[key] }
  await client.connect(transport)
  clients[key] = client
  console.error(`[gemini-computer-use] bridged ${spec.name} started`)
  return client
}

async function bridgedClient(key) {
  if (clients[key]) return clients[key]
  connecting[key] ??= connect(key).finally(() => { delete connecting[key] })
  return connecting[key]
}

// A per-request MCP server that forwards tool listing and calls to the long-lived child.
export function bridgeServer(key) {
  const spec = BRIDGED[key]
  const server = new Server({ name: spec.name, version: '2.0.0' }, { capabilities: { tools: {} }, instructions: spec.instructions })
  server.setRequestHandler(ListToolsRequestSchema, async request => (await bridgedClient(key)).listTools(request.params))
  server.setRequestHandler(CallToolRequestSchema, async request =>
    (await bridgedClient(key)).callTool(request.params, undefined, { timeout: 10 * 60 * 1000 }))
  return server
}

export async function closeBridges() {
  for (const client of Object.values(clients)) await client.close().catch(() => {})
}
