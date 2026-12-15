// Stateless multi-host Ego Lite (ego-browser) MCP bridge.
// Exposes 3 compact tools (ego_status, ego_run, ego_guide) that target any of the
// three endpoints (deemac, lamac, win-mac) transparently:
//   - Local endpoint runs `ego-browser` directly via child_process.spawn (stdin-piped, no shell).
//   - Remote endpoints run `ego-browser` over non-interactive SSH (`ssh -T -o BatchMode=yes`)
//     with the JS script streamed over stdin so arbitrary quotes, Unicode, and regexes pass
//     through verbatim without shell escaping.
//   - Optional `push_files` / `pull_files` on `ego_run` transfer local/remote files (uploads,
//     screenshots, downloads) safely across endpoints.
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { spawn } from 'node:child_process'
import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs'
import { mkdir, readFile, stat, writeFile } from 'node:fs/promises'
import { homedir, hostname, networkInterfaces, tmpdir, userInfo } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'

const IS_WIN = process.platform === 'win32'
const MAX_OUTPUT_CHARS = 200_000
const DEFAULT_RUN_TIMEOUT_MS = 120_000
const MIN_TIMEOUT_MS = 1_000
const MAX_TIMEOUT_MS = 600_000
const STATUS_TIMEOUT_MS = 20_000
const GUIDE_TIMEOUT_MS = 30_000
const MAX_TRANSFER_FILES = 4
const MAX_TRANSFER_BYTES = 16 * 1024 * 1024

const SERVER_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/
const SAFE_BASENAME_RE = /^[A-Za-z0-9._-]+$/
const PROBE_MARKER = '__EGO_PROBE_JSON__'
const NOTICE_RE = /^\[ego-browser:notice\]\s*(.+)$/m

export const DEFAULT_EGO_HOSTS = Object.freeze({
  deemac: Object.freeze({
    id: 'deemac',
    label: 'Dee MacBook Air (deemac)',
    sshHost: 'deemac',
    user: 'dee',
    tailscaleIp: '100.68.170.121',
    hostPatterns: ['deedemacbook', 'deemac'],
    aliases: ['deemac', 'dee', 'deemacbook-air-2', 'deemacbook-air-2.taildba415.ts.net', 'ts-dee'],
    egoBin: '~/.local/bin/ego-browser',
  }),
  lamac: Object.freeze({
    id: 'lamac',
    label: 'La MacBook Air (lamac)',
    sshHost: 'lamac',
    user: 'layuncheng',
    tailscaleIp: '100.84.205.23',
    hostPatterns: ['lademacbook', 'lamac'],
    aliases: ['lamac', 'la', 'mac', 'macair1', 'lamacbook-air', 'lamacbook-air.taildba415.ts.net', 'ts-la'],
    egoBin: '~/.local/bin/ego-browser',
  }),
  'win-mac': Object.freeze({
    id: 'win-mac',
    label: 'win-mac (Hackintosh)',
    sshHost: 'win-mac',
    user: 'layuncheng',
    tailscaleIp: '100.126.35.46',
    hostPatterns: ['win-mac', 'winmac'],
    aliases: ['win-mac', 'winmac', 'hackintosh', 'win-mac.taildba415.ts.net', 'ts-win'],
    egoBin: '~/.local/bin/ego-browser',
  }),
})

export const CANONICAL_EGO_HOST_IDS = Object.freeze(['deemac', 'lamac', 'win-mac'])

const EGO_MCP_INSTRUCTIONS =
  'Multi-host Ego Lite (ego-browser) MCP bridge spanning deemac, lamac, and win-mac. '
  + 'Call ego_status first to inspect which machines have Ego Lite running, their logged-in profiles, '
  + 'and open TaskSpaces/tabs. Call ego_guide once to read the exact ego-browser API guide or look up a topic. '
  + 'Call ego_run with host ("local", "deemac", "lamac", or "win-mac") to execute Node.js ESM automation '
  + 'scripts directly against that machine\'s live logged-in Ego Lite browser; use pull_files / push_files '
  + 'to transfer screenshots, downloads, or upload files across machines.'

export const EGO_BRIDGE_TOOLS = [
  {
    name: 'ego_status',
    description:
      'Inspect Ego Lite (ego-browser) across deemac, lamac, and win-mac in parallel: reachability, '
      + 'installed version, logged-in browser profiles, and open TaskSpaces with recent tab titles. '
      + 'Use this to choose the right host/profile or find an existing spaceId to resume.',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        host: {
          type: 'string',
          enum: ['all', 'local', 'deemac', 'lamac', 'win-mac'],
          description: 'Target endpoint to inspect (default "all" checks deemac, lamac, and win-mac in parallel).',
        },
        server_name: {
          type: 'string',
          description: 'Optional --ego-server-name value (1-64 ASCII letters, digits, ".", "_", or "-").',
        },
      },
    },
  },
  {
    name: 'ego_run',
    description:
      'Execute a Node.js ESM script (top-level await) against Ego Lite (ego-browser nodejs) on the '
      + 'local or a remote machine (deemac, lamac, or win-mac). Uses the ego API (taskSpace, listTaskSpaces, '
      + 'profiles, page.goto, page.snapshot, page.screenshot, page.click, page.fill, page.evaluate, page.cdp, '
      + 'task.finish). Keep one TaskSpace per goal and print its spaceId with console.log. '
      + 'Optional pull_files copies remote screenshots/downloads to local /tmp/ego-bridge/<host>/; '
      + 'optional push_files stages local files to remote /tmp/ego-bridge-in/<basename> before running.',
    annotations: { readOnlyHint: false, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        script: {
          type: 'string',
          description: 'JavaScript (ESM, top-level await) executed by `ego-browser nodejs` on the target host.',
        },
        host: {
          type: 'string',
          enum: ['local', 'deemac', 'lamac', 'win-mac'],
          description: 'Target machine running Ego Lite (default "local").',
        },
        timeout_ms: {
          type: 'integer',
          minimum: MIN_TIMEOUT_MS,
          maximum: MAX_TIMEOUT_MS,
          description: 'Execution timeout in milliseconds (default 120000, max 600000).',
        },
        server_name: {
          type: 'string',
          description: 'Optional --ego-server-name value to target a named Ego browser service.',
        },
        pull_files: {
          type: 'array',
          items: { type: 'string' },
          description:
            'Optional remote absolute paths (under /tmp or target $HOME, max 4 files, 16MB each) '
            + 'to pull back to local /tmp/ego-bridge/<host>/ after the script finishes.',
        },
        push_files: {
          type: 'array',
          items: { type: 'string' },
          description:
            'Optional local absolute paths (under local $HOME or /tmp, max 4 files, 16MB each) '
            + 'to upload to /tmp/ego-bridge-in/<basename> on the remote host before running the script.',
        },
      },
      required: ['script'],
    },
  },
  {
    name: 'ego_guide',
    description:
      'Print the Ego Lite (ego-browser) usage guide for the installed version on a host, or look up '
      + 'exact API signatures via help(topic) (e.g. topic="page.click", "profiles", or "*" for full API index).',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        host: {
          type: 'string',
          enum: ['local', 'deemac', 'lamac', 'win-mac'],
          description: 'Target machine whose Ego Lite guide/API help to inspect (default "local").',
        },
        topic: {
          type: 'string',
          description: 'Optional help() topic such as "page.click", "profiles", or "*" / "index". Omit for full skill guide.',
        },
        server_name: {
          type: 'string',
          description: 'Optional --ego-server-name value.',
        },
      },
    },
  },
]

export const EGO_BRIDGE_TOOL_NAMES = new Set(EGO_BRIDGE_TOOLS.map(t => t.name))

export function isEgoBridgeTool(toolName) {
  return typeof toolName === 'string' && EGO_BRIDGE_TOOL_NAMES.has(toolName)
}

export function appendEgoBridgeTools(listToolsResult) {
  if (!listToolsResult || !Array.isArray(listToolsResult.tools)) return listToolsResult
  const existing = new Set(listToolsResult.tools.map(t => t && t.name).filter(Boolean))
  const extra = EGO_BRIDGE_TOOLS.filter(t => !existing.has(t.name))
  if (!extra.length) return listToolsResult
  return {
    ...listToolsResult,
    tools: [...listToolsResult.tools, ...extra],
  }
}

export function parseStartProcessEgoCommand(command) {
  if (typeof command !== 'string') return null
  const trimmed = command.trim()
  const match = trimmed.match(/^(?:gtb-ego|gemini-ego)(?:\s+([\s\S]+))?$/)
  if (!match) return null
  const raw = (match[1] || '').trim()
  if (!raw) {
    return {
      error: 'gtb-ego 缺少 JSON 参数，示例：gtb-ego {"tool":"ego_status"} 或 gtb-ego {"tool":"ego_run","host":"lamac","script":"console.log(await listTaskSpaces())"}',
    }
  }
  let parsed = null
  try {
    parsed = JSON.parse(raw)
  } catch {
    if (
      (raw.startsWith("'") && raw.endsWith("'") && raw.length >= 2)
      || (raw.startsWith('"') && raw.endsWith('"') && raw.length >= 2)
    ) {
      try {
        parsed = JSON.parse(raw.slice(1, -1))
      } catch {
        parsed = null
      }
    }
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return {
      error: 'gtb-ego 参数必须是合法 JSON 对象，示例：gtb-ego {"tool":"ego_status"}',
    }
  }
  const tool = typeof parsed.tool === 'string' ? parsed.tool.trim() : (parsed.script ? 'ego_run' : 'ego_status')
  if (!isEgoBridgeTool(tool)) {
    return {
      error: `gtb-ego 未知工具: ${JSON.stringify(tool)}（支持 ego_status, ego_run, ego_guide）`,
    }
  }
  const args = {}
  for (const [k, v] of Object.entries(parsed)) {
    if (k !== 'tool') args[k] = v
  }
  return { tool, args }
}

function defaultHostsConfigPath() {
  return IS_WIN
    ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'gemini-mcp', 'terminal-bridge', 'ego-hosts.json')
    : join(homedir(), '.local', 'share', 'gemini-mcp', 'terminal-bridge', 'ego-hosts.json')
}

export function loadEgoHosts({ hostsConfigPath = null, hostsOverride = null } = {}) {
  const hosts = {}
  for (const [id, spec] of Object.entries(DEFAULT_EGO_HOSTS)) {
    hosts[id] = {
      ...spec,
      hostPatterns: [...spec.hostPatterns],
      aliases: [...spec.aliases],
    }
  }

  let extraRaw = null
  if (hostsOverride && typeof hostsOverride === 'object') {
    extraRaw = hostsOverride
  } else if (process.env.GTB_EGO_HOSTS_JSON) {
    try {
      extraRaw = JSON.parse(process.env.GTB_EGO_HOSTS_JSON)
    } catch {}
  } else {
    const filePath = hostsConfigPath || defaultHostsConfigPath()
    if (filePath && existsSync(filePath)) {
      try {
        extraRaw = JSON.parse(readFileSync(filePath, 'utf8'))
      } catch {}
    }
  }

  if (extraRaw && typeof extraRaw === 'object' && !Array.isArray(extraRaw)) {
    const entries = extraRaw.hosts && typeof extraRaw.hosts === 'object' ? extraRaw.hosts : extraRaw
    for (const [id, spec] of Object.entries(entries)) {
      if (!spec || typeof spec !== 'object') continue
      const key = String(id).trim().toLowerCase()
      if (!key) continue
      const base = hosts[key] || { id: key, label: key, sshHost: key, hostPatterns: [key], aliases: [key], egoBin: '~/.local/bin/ego-browser' }
      hosts[key] = {
        ...base,
        ...spec,
        id: key,
        hostPatterns: Array.isArray(spec.hostPatterns) ? spec.hostPatterns : base.hostPatterns,
        aliases: Array.isArray(spec.aliases) ? spec.aliases : base.aliases,
      }
    }
  }
  return hosts
}

function getLocalIpv4Set() {
  const ips = new Set()
  try {
    const ifaces = networkInterfaces()
    for (const list of Object.values(ifaces)) {
      for (const item of list || []) {
        if (item && item.family === 'IPv4' && item.address) ips.add(item.address)
      }
    }
  } catch {}
  return ips
}

export function detectLocalHost({
  hosts = loadEgoHosts(),
  env = process.env,
  currentHostname = hostname(),
  currentUser = (() => { try { return userInfo().username } catch { return '' } })(),
  localIps = null,
} = {}) {
  const explicit = String(env?.GTB_LOCAL_HOST || env?.SSH_FILES_LOCAL_HOST || '').trim().toLowerCase()
  if (explicit) {
    for (const [id, spec] of Object.entries(hosts)) {
      if (id === explicit || (spec.aliases || []).includes(explicit)) return id
    }
  }

  const hostLower = String(currentHostname || '').trim().toLowerCase()
  for (const [id, spec] of Object.entries(hosts)) {
    for (const pattern of spec.hostPatterns || []) {
      if (pattern && hostLower.includes(String(pattern).toLowerCase())) return id
    }
  }

  const ips = localIps instanceof Set ? localIps : getLocalIpv4Set()
  for (const [id, spec] of Object.entries(hosts)) {
    if (spec.tailscaleIp && ips.has(spec.tailscaleIp)) return id
  }

  const userLower = String(currentUser || '').trim().toLowerCase()
  const userMatches = Object.values(hosts).filter(h => h.user && h.user.toLowerCase() === userLower)
  if (userMatches.length === 1) return userMatches[0].id

  return null
}

export function resolveTargetHost(requestedHost, { hosts = loadEgoHosts(), localHost = detectLocalHost({ hosts }) } = {}) {
  const raw = String(requestedHost ?? 'local').trim().toLowerCase()
  if (!raw || raw === 'local' || raw === 'self' || raw === 'localhost') {
    if (localHost && hosts[localHost]) {
      return { id: localHost, isLocal: true, spec: hosts[localHost] }
    }
    return {
      id: 'local',
      isLocal: true,
      spec: {
        id: 'local',
        label: `Local (${hostname()})`,
        sshHost: null,
        egoBin: '~/.local/bin/ego-browser',
      },
    }
  }

  for (const [id, spec] of Object.entries(hosts)) {
    if (id === raw || (spec.aliases || []).includes(raw)) {
      return { id, isLocal: id === localHost, spec }
    }
  }

  const available = Object.keys(hosts).join(', ')
  throw new Error(`Unknown ego host ${JSON.stringify(requestedHost)}. Available hosts: local, ${available}`)
}

export function validateServerName(serverName) {
  if (serverName === undefined || serverName === null || serverName === '') return ''
  if (typeof serverName !== 'string') {
    throw new Error('server_name must be a string.')
  }
  const trimmed = serverName.trim()
  if (!trimmed) return ''
  if (!SERVER_NAME_RE.test(trimmed)) {
    throw new Error('Invalid server_name: must be 1-64 ASCII letters, digits, ".", "_", or "-".')
  }
  return trimmed
}

function clampTimeout(value, fallback) {
  const num = Number(value)
  if (!Number.isFinite(num) || num <= 0) return fallback
  return Math.max(MIN_TIMEOUT_MS, Math.min(MAX_TIMEOUT_MS, Math.round(num)))
}

function resolveLocalEgoBin(spec, env = process.env) {
  if (env?.EGO_BROWSER_BIN) return env.EGO_BROWSER_BIN
  const home = env?.HOME || homedir()
  const candidates = []
  if (spec?.egoBin) {
    candidates.push(spec.egoBin.startsWith('~/') ? join(home, spec.egoBin.slice(2)) : spec.egoBin)
  }
  candidates.push(
    join(home, '.local', 'bin', 'ego-browser'),
    '/opt/homebrew/bin/ego-browser',
    '/usr/local/bin/ego-browser',
  )
  for (const p of candidates) {
    if (p && existsSync(p)) return p
  }
  return 'ego-browser'
}

function buildRemoteEgoCommand(subArgs, { serverName = '', remoteEgoBin = '' } = {}) {
  const allowedSubcmds = new Set(['nodejs', 'skill', '--version'])
  if (!Array.isArray(subArgs) || !subArgs.length || !subArgs.every(a => allowedSubcmds.has(a))) {
    throw new Error(`Unsupported remote ego-browser arguments: ${JSON.stringify(subArgs)}`)
  }
  const safeServer = validateServerName(serverName)
  const serverFlag = safeServer ? ` --ego-server-name=${safeServer}` : ''
  const binExpr = remoteEgoBin && /^[A-Za-z0-9_./~-]+$/.test(remoteEgoBin)
    ? (remoteEgoBin.startsWith('~/') ? `"$HOME/${remoteEgoBin.slice(2)}"` : `"${remoteEgoBin}"`)
    : '"$HOME/.local/bin/ego-browser"'
  const pathPrefix = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"'
  return `${pathPrefix} exec ${binExpr}${serverFlag} ${subArgs.join(' ')}`
}

function spawnCaptured(command, args, { input = null, timeoutMs = DEFAULT_RUN_TIMEOUT_MS, env = process.env, maxBytes = MAX_OUTPUT_CHARS * 4 } = {}) {
  return new Promise(resolvePromise => {
    const startedAt = Date.now()
    const child = spawn(command, args, { env, stdio: ['pipe', 'pipe', 'pipe'] })
    let out = ''
    let err = ''
    let outTruncated = false
    let errTruncated = false
    let timedOut = false
    let settled = false
    let killTimer = null

    const finish = (code, spawnError = null) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (killTimer) clearTimeout(killTimer)
      resolvePromise({
        code,
        out,
        err,
        outTruncated,
        errTruncated,
        timedOut,
        spawnError,
        durationMs: Date.now() - startedAt,
      })
    }

    const timer = setTimeout(() => {
      timedOut = true
      try { child.kill('SIGTERM') } catch {}
      killTimer = setTimeout(() => {
        try { child.kill('SIGKILL') } catch {}
      }, 3000)
      killTimer.unref?.()
    }, timeoutMs)
    timer.unref?.()

    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', chunk => {
      if (out.length < maxBytes) {
        out += chunk.slice(0, maxBytes - out.length)
      } else {
        outTruncated = true
      }
    })
    child.stderr.on('data', chunk => {
      if (err.length < maxBytes) {
        err += chunk.slice(0, maxBytes - err.length)
      } else {
        errTruncated = true
      }
    })
    child.on('error', e => finish(-1, String(e?.message || e)))
    child.on('close', code => finish(code ?? -1, null))

    child.stdin.on('error', () => {})
    if (input != null) {
      child.stdin.end(String(input))
    } else {
      child.stdin.end()
    }
  })
}

function spawnBinaryStdout(command, args, { inputBuffer = null, timeoutMs = 60_000, env = process.env, maxBytes = MAX_TRANSFER_BYTES } = {}) {
  return new Promise(resolvePromise => {
    const child = spawn(command, args, { env, stdio: ['pipe', 'pipe', 'pipe'] })
    const chunks = []
    let totalBytes = 0
    let overflow = false
    let err = ''
    let timedOut = false
    let settled = false
    let killTimer = null

    const finish = (code, spawnError = null) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (killTimer) clearTimeout(killTimer)
      resolvePromise({
        code,
        buffer: overflow ? null : Buffer.concat(chunks),
        totalBytes,
        overflow,
        err,
        timedOut,
        spawnError,
      })
    }

    const timer = setTimeout(() => {
      timedOut = true
      try { child.kill('SIGTERM') } catch {}
      killTimer = setTimeout(() => {
        try { child.kill('SIGKILL') } catch {}
      }, 3000)
      killTimer.unref?.()
    }, timeoutMs)
    timer.unref?.()

    child.stdout.on('data', chunk => {
      totalBytes += chunk.length
      if (totalBytes <= maxBytes) {
        chunks.push(chunk)
      } else {
        overflow = true
        try { child.kill('SIGTERM') } catch {}
      }
    })
    child.stderr.setEncoding('utf8')
    child.stderr.on('data', chunk => {
      if (err.length < 8192) err += chunk.slice(0, 8192 - err.length)
    })
    child.on('error', e => finish(-1, String(e?.message || e)))
    child.on('close', code => finish(code ?? -1, null))

    child.stdin.on('error', () => {})
    if (inputBuffer != null) {
      child.stdin.end(inputBuffer)
    } else {
      child.stdin.end()
    }
  })
}

export async function defaultExecuteEgo(target, subArgs, { input = null, timeoutMs = DEFAULT_RUN_TIMEOUT_MS, serverName = '', env = process.env } = {}) {
  const safeServer = validateServerName(serverName)
  if (target.isLocal) {
    const bin = resolveLocalEgoBin(target.spec, env)
    const args = safeServer ? [`--ego-server-name=${safeServer}`, ...subArgs] : [...subArgs]
    return spawnCaptured(bin, args, { input, timeoutMs, env })
  }

  const sshHost = target.spec?.sshHost
  if (!sshHost || !/^[A-Za-z0-9._-]+$/.test(sshHost)) {
    throw new Error(`Invalid sshHost configuration for ${target.id}`)
  }
  const remoteCmd = buildRemoteEgoCommand(subArgs, {
    serverName: safeServer,
    remoteEgoBin: target.spec?.egoBin || '',
  })
  const sshArgs = [
    '-T',
    '-o', 'BatchMode=yes',
    '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=15',
    '-o', 'ServerAliveCountMax=3',
    sshHost,
    remoteCmd,
  ]
  return spawnCaptured('ssh', sshArgs, { input, timeoutMs, env })
}

function buildRemoteProbeCommand({ serverName = '', remoteEgoBin = '' } = {}) {
  const safeServer = validateServerName(serverName)
  const serverFlag = safeServer ? ` --ego-server-name=${safeServer}` : ''
  const binExpr = remoteEgoBin && /^[A-Za-z0-9_./~-]+$/.test(remoteEgoBin)
    ? (remoteEgoBin.startsWith('~/') ? `"$HOME/${remoteEgoBin.slice(2)}"` : `"${remoteEgoBin}"`)
    : '"$HOME/.local/bin/ego-browser"'
  // Run --version first (best-effort) then nodejs reading stdin in a single SSH round-trip.
  return `PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; `
    + `B=${binExpr}; `
    + `echo "__EGO_VER_START__"; "$B" --version 2>&1 || true; echo "__EGO_VER_END__"; `
    + `exec "$B"${serverFlag} nodejs`
}

const PROBE_SCRIPT = [
  'const [prof, sp] = await Promise.all([',
  '  profiles().catch(e => ({ __error: String(e?.message || e) })),',
  '  listTaskSpaces().catch(e => ({ __error: String(e?.message || e) })),',
  ']);',
  `console.log(${JSON.stringify(PROBE_MARKER)} + JSON.stringify({ profiles: prof, spaces: sp }));`,
].join('\n')

function parseVersionText(raw) {
  const text = String(raw || '')
  const verMatch = text.match(/ego-browser\s+([^\s\r\n]+)/)
  const chromeMatch = text.match(/chromium\s+([^\s\r\n]+)/)
  const nodeMatch = text.match(/node\s+([^\s\r\n]+)/)
  if (!verMatch) return null
  return {
    ego: verMatch[1],
    chromium: chromeMatch ? chromeMatch[1] : null,
    node: nodeMatch ? nodeMatch[1] : null,
  }
}

export function parseProbeCombinedOutput(combinedText) {
  const text = String(combinedText || '')
  const noticeMatch = text.match(NOTICE_RE)
  const updateNotice = noticeMatch ? noticeMatch[1].trim() : null

  let version = null
  const verBlock = text.match(/__EGO_VER_START__([\s\S]*?)__EGO_VER_END__/)
  if (verBlock) {
    version = parseVersionText(verBlock[1])
  } else {
    version = parseVersionText(text)
  }

  let data = null
  const idx = text.lastIndexOf(PROBE_MARKER)
  if (idx >= 0) {
    const rest = text.slice(idx + PROBE_MARKER.length)
    const firstLine = rest.split(/\r?\n/, 1)[0].trim()
    try {
      data = JSON.parse(firstLine)
    } catch {}
  }

  return { version, updateNotice, data }
}

async function probeOneHost(target, { serverName = '', env = process.env, executeEgo = null } = {}) {
  const startedAt = Date.now()
  let version = null
  let res

  if (executeEgo) {
    // Custom executor (used in tests): run --version and nodejs probe sequentially via injected executor.
    const verRes = await executeEgo(target, ['--version'], { input: null, timeoutMs: 8000, serverName, env })
    version = parseVersionText(`${verRes.out}\n${verRes.err}`)
    res = await executeEgo(target, ['nodejs'], { input: PROBE_SCRIPT, timeoutMs: STATUS_TIMEOUT_MS, serverName, env })
  } else if (target.isLocal) {
    const [verRes, probeRes] = await Promise.all([
      defaultExecuteEgo(target, ['--version'], { input: null, timeoutMs: 8000, serverName, env }),
      defaultExecuteEgo(target, ['nodejs'], { input: PROBE_SCRIPT, timeoutMs: STATUS_TIMEOUT_MS, serverName, env }),
    ])
    version = parseVersionText(`${verRes.out}\n${verRes.err}`)
    res = probeRes
  } else {
    // Single SSH round-trip for remote hosts: runs --version + nodejs probe together.
    const sshHost = target.spec?.sshHost
    const remoteCmd = buildRemoteProbeCommand({ serverName, remoteEgoBin: target.spec?.egoBin || '' })
    res = await spawnCaptured(
      'ssh',
      [
        '-T',
        '-o', 'BatchMode=yes',
        '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=15',
        '-o', 'ServerAliveCountMax=3',
        sshHost,
        remoteCmd,
      ],
      { input: PROBE_SCRIPT, timeoutMs: STATUS_TIMEOUT_MS, env },
    )
  }

  const combined = `${res.out || ''}\n${res.err || ''}`
  const parsed = parseProbeCombinedOutput(combined)
  const finalVersion = version || parsed.version
  const latencyMs = Date.now() - startedAt

  if (res.timedOut) {
    return {
      host: target.id,
      label: target.spec?.label || target.id,
      isLocal: target.isLocal,
      reachable: false,
      version: finalVersion,
      updateNotice: parsed.updateNotice,
      latencyMs,
      error: `Timed out after ${STATUS_TIMEOUT_MS}ms`,
    }
  }
  if (res.spawnError || res.code !== 0 || !parsed.data) {
    const rawErr = (res.spawnError || res.err || res.out || `exit code ${res.code}`).trim()
    return {
      host: target.id,
      label: target.spec?.label || target.id,
      isLocal: target.isLocal,
      reachable: false,
      version: finalVersion,
      updateNotice: parsed.updateNotice,
      latencyMs,
      error: rawErr.slice(0, 600),
    }
  }

  const profilesData = parsed.data.profiles
  const spacesData = parsed.data.spaces
  return {
    host: target.id,
    label: target.spec?.label || target.id,
    isLocal: target.isLocal,
    reachable: true,
    version: finalVersion,
    updateNotice: parsed.updateNotice,
    profiles: Array.isArray(profilesData) ? profilesData : [],
    spaces: Array.isArray(spacesData) ? spacesData : [],
    profileError: profilesData && !Array.isArray(profilesData) ? profilesData.__error : undefined,
    spacesError: spacesData && !Array.isArray(spacesData) ? spacesData.__error : undefined,
    latencyMs,
  }
}

function resolvePathSafeLocal(targetPath) {
  const raw = String(targetPath || '')
  const expanded = raw === '~'
    ? homedir()
    : raw.startsWith('~/')
      ? join(homedir(), raw.slice(2))
      : raw
  const abs = resolve(expanded)
  try {
    return realpathSync(abs)
  } catch {
    let cur = abs
    const parts = []
    while (true) {
      const parent = dirname(cur)
      if (parent === cur) return abs
      parts.unshift(cur.slice(parent.length).replace(/^[/\\]+/, ''))
      cur = parent
      try {
        return join(realpathSync(cur), ...parts)
      } catch {}
    }
  }
}

function assertLocalAllowedFilePath(targetPath) {
  if (typeof targetPath !== 'string' || !targetPath.trim()) {
    throw new Error('File path must be a non-empty string.')
  }
  const resolved = resolvePathSafeLocal(targetPath.trim())
  const allowedRoots = IS_WIN
    ? [resolvePathSafeLocal(homedir()), resolvePathSafeLocal(tmpdir())]
    : [
        resolvePathSafeLocal(homedir()),
        resolvePathSafeLocal('/tmp'),
        resolvePathSafeLocal('/private/tmp'),
        resolvePathSafeLocal(tmpdir()),
      ]
  const ok = allowedRoots.some(root => resolved === root || resolved.startsWith(root.endsWith('/') ? root : `${root}/`))
  if (!ok) {
    throw new Error(`Local file path outside allowed roots ($HOME, /tmp, $TMPDIR): ${resolved}`)
  }
  return resolved
}

function assertRemoteAllowedPath(remotePath) {
  if (typeof remotePath !== 'string' || !remotePath.trim()) {
    throw new Error('Remote file path must be a non-empty string.')
  }
  const trimmed = remotePath.trim()
  if (!trimmed.startsWith('/') || trimmed.includes('\0') || trimmed.includes('..')) {
    throw new Error(`Invalid remote path (must be clean absolute path without ".."): ${remotePath}`)
  }
  const allowedPrefixes = ['/tmp/', '/private/tmp/', '/var/folders/', '/private/var/folders/', '/Users/', '/home/']
  if (!allowedPrefixes.some(prefix => trimmed.startsWith(prefix))) {
    throw new Error(`Remote pull_files path must be under /tmp, $TMPDIR, or user home: ${remotePath}`)
  }
  return trimmed
}

function safeFileName(rawName) {
  const base = basename(String(rawName || 'file')).replace(/[^A-Za-z0-9._-]/g, '_')
  return base && SAFE_BASENAME_RE.test(base) && base !== '.' && base !== '..' ? base : 'file.bin'
}

async function pushFilesToRemote(target, localPaths, { env = process.env } = {}) {
  if (!Array.isArray(localPaths) || !localPaths.length) return []
  if (localPaths.length > MAX_TRANSFER_FILES) {
    throw new Error(`push_files supports at most ${MAX_TRANSFER_FILES} files per call.`)
  }
  const staged = []
  for (const rawPath of localPaths) {
    const localPath = assertLocalAllowedFilePath(rawPath)
    const info = await stat(localPath)
    if (!info.isFile()) throw new Error(`push_files path is not a regular file: ${localPath}`)
    if (info.size > MAX_TRANSFER_BYTES) {
      throw new Error(`push_files exceeds ${MAX_TRANSFER_BYTES} bytes: ${localPath} (${info.size} bytes)`)
    }
    const name = safeFileName(localPath)
    const remotePath = `/tmp/ego-bridge-in/${name}`
    if (target.isLocal) {
      await mkdir('/tmp/ego-bridge-in', { recursive: true, mode: 0o700 })
      const resolvedDest = resolvePathSafeLocal(remotePath)
      if (localPath !== resolvedDest) {
        await writeFile(remotePath, await readFile(localPath))
      }
      staged.push({ localPath, remotePath, bytes: info.size })
      continue
    }
    const buf = await readFile(localPath)
    const pyCode = [
      'import os, sys, base64',
      `p = base64.b64decode(${JSON.stringify(Buffer.from(remotePath, 'utf8').toString('base64'))}).decode("utf-8")`,
      'os.makedirs(os.path.dirname(p), exist_ok=True)',
      'with open(p, "wb") as f:',
      '    f.write(sys.stdin.buffer.read())',
    ].join('\n')
    const pyB64 = Buffer.from(pyCode, 'utf8').toString('base64')
    const remoteCmd = `/usr/bin/python3 -c 'import base64;exec(base64.b64decode("${pyB64}"))'`
    const res = await spawnBinaryStdout(
      'ssh',
      ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', target.spec.sshHost, remoteCmd],
      { inputBuffer: buf, timeoutMs: 60_000, env, maxBytes: 4096 },
    )
    if (res.code !== 0 || res.spawnError || res.timedOut) {
      throw new Error(`Failed to push ${localPath} to ${target.id}:${remotePath}: ${res.spawnError || res.err || `exit ${res.code}`}`)
    }
    staged.push({ localPath, remotePath, bytes: info.size })
  }
  return staged
}

async function pullFilesFromRemote(target, remotePaths, { env = process.env } = {}) {
  if (!Array.isArray(remotePaths) || !remotePaths.length) return []
  if (remotePaths.length > MAX_TRANSFER_FILES) {
    throw new Error(`pull_files supports at most ${MAX_TRANSFER_FILES} files per call.`)
  }
  const pulled = []
  const localDir = join('/tmp/ego-bridge', target.id)
  if (!target.isLocal) {
    await mkdir(localDir, { recursive: true, mode: 0o700 })
  }
  for (const rawPath of remotePaths) {
    if (target.isLocal) {
      const localPath = assertLocalAllowedFilePath(rawPath)
      if (!existsSync(localPath)) {
        pulled.push({ remotePath: rawPath, localPath, ok: false, error: 'File does not exist' })
        continue
      }
      const st = statSync(localPath)
      pulled.push({ remotePath: rawPath, localPath, ok: true, bytes: st.size })
      continue
    }
    const remotePath = assertRemoteAllowedPath(rawPath)
    const b64Path = Buffer.from(remotePath, 'utf8').toString('base64')
    const pyCode = [
      'import os, sys, base64, tempfile',
      `p = os.path.realpath(base64.b64decode(${JSON.stringify(b64Path)}).decode("utf-8"))`,
      'home = os.path.realpath(os.path.expanduser("~"))',
      'roots = (home, os.path.realpath("/tmp"), "/private/tmp", os.path.realpath(tempfile.gettempdir()), "/private/var/folders")',
      'assert any(p == r or p.startswith(r + "/") for r in roots), f"disallowed path: {p}"',
      `st = os.stat(p); assert st.st_size <= ${MAX_TRANSFER_BYTES}, f"file too large: {st.st_size}"`,
      'with open(p, "rb") as f:',
      '    sys.stdout.buffer.write(f.read())',
    ].join('\n')
    const pyB64 = Buffer.from(pyCode, 'utf8').toString('base64')
    const remoteCmd = `/usr/bin/python3 -c 'import base64;exec(base64.b64decode("${pyB64}"))'`
    const res = await spawnBinaryStdout(
      'ssh',
      ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', target.spec.sshHost, remoteCmd],
      { timeoutMs: 60_000, env, maxBytes: MAX_TRANSFER_BYTES },
    )
    if (res.code !== 0 || res.overflow || res.spawnError || res.timedOut || !res.buffer) {
      pulled.push({
        remotePath,
        ok: false,
        error: res.overflow
          ? `File exceeds ${MAX_TRANSFER_BYTES} bytes`
          : (res.spawnError || res.err || (res.timedOut ? 'Timed out' : `exit ${res.code}`)).trim(),
      })
      continue
    }
    const destName = `${Date.now()}-${safeFileName(remotePath)}`
    const localPath = join(localDir, destName)
    await writeFile(localPath, res.buffer)
    pulled.push({ remotePath, localPath, ok: true, bytes: res.buffer.length })
  }
  return pulled
}

function formatEgoOutput(res, { host, timeoutMs, pulled = [], pushed = [] } = {}) {
  // Note: ego-browser nodejs writes console.log and notices to stderr on current versions,
  // while `skill` writes to stdout. Avoid labeling normal exit-0 stderr output as an error block.
  const out = String(res.out || '')
  const err = String(res.err || '')
  let body = ''
  if (out && err) {
    body = `${out.trimEnd()}\n${res.code === 0 ? '' : '[stderr]\n'}${err}`
  } else {
    body = out || err
  }
  if (res.timedOut) {
    body += `\n[ego-bridge] timed out on host=${host} after ${timeoutMs}ms`
  }
  if (res.spawnError) {
    body += `\n[ego-bridge] spawn error on host=${host}: ${res.spawnError}`
  }
  if (res.outTruncated || res.errTruncated || body.length > MAX_OUTPUT_CHARS) {
    body = `${body.slice(0, MAX_OUTPUT_CHARS)}\n...[truncated at ${MAX_OUTPUT_CHARS} chars]`
  }
  const footer = []
  if (pushed.length) {
    footer.push(`[ego-bridge] pushed_files: ${JSON.stringify(pushed)}`)
  }
  if (pulled.length) {
    footer.push(`[ego-bridge] pulled_files: ${JSON.stringify(pulled)}`)
  }
  const text = [body.trimEnd() || '(no output)', ...footer].join('\n')
  return text
}

export async function handleEgoBridgeToolCall(toolName, rawArgs, options = {}) {
  const args = (rawArgs && typeof rawArgs === 'object' && !Array.isArray(rawArgs)) ? rawArgs : {}
  const env = options.env || process.env
  const hosts = options.hosts || loadEgoHosts({ hostsConfigPath: options.hostsConfigPath })
  const localHost = options.localHost !== undefined
    ? options.localHost
    : detectLocalHost({ hosts, env })
  const executeEgo = options.executeEgo || defaultExecuteEgo

  try {
    const serverName = validateServerName(args.server_name)

    if (toolName === 'ego_status') {
      const requested = String(args.host ?? 'all').trim().toLowerCase()
      let targets
      if (!requested || requested === 'all') {
        targets = Object.keys(hosts).map(id => resolveTargetHost(id, { hosts, localHost }))
      } else {
        targets = [resolveTargetHost(requested, { hosts, localHost })]
      }
      const results = await Promise.all(
        targets.map(t => probeOneHost(t, { serverName, env, executeEgo: options.executeEgo || null })),
      )
      return {
        content: [{
          type: 'text',
          text: JSON.stringify({ localHost: localHost || 'local', hosts: results }, null, 2),
        }],
      }
    }

    if (toolName === 'ego_guide') {
      const target = resolveTargetHost(args.host ?? 'local', { hosts, localHost })
      const topic = typeof args.topic === 'string' ? args.topic.trim() : ''
      let res
      if (!topic) {
        res = await executeEgo(target, ['skill'], { input: null, timeoutMs: GUIDE_TIMEOUT_MS, serverName, env })
      } else {
        const script = (topic === '*' || topic.toLowerCase() === 'index')
          ? 'help();'
          : `help(${JSON.stringify(topic)});`
        res = await executeEgo(target, ['nodejs'], { input: script, timeoutMs: GUIDE_TIMEOUT_MS, serverName, env })
      }
      const text = formatEgoOutput(res, { host: target.id, timeoutMs: GUIDE_TIMEOUT_MS })
      return {
        isError: res.code !== 0 || res.timedOut || Boolean(res.spawnError),
        content: [{ type: 'text', text }],
      }
    }

    if (toolName === 'ego_run') {
      if (typeof args.script !== 'string' || !args.script.trim()) {
        return {
          isError: true,
          content: [{ type: 'text', text: 'ego_run requires a non-empty string "script".' }],
        }
      }
      const target = resolveTargetHost(args.host ?? 'local', { hosts, localHost })
      const timeoutMs = clampTimeout(args.timeout_ms, DEFAULT_RUN_TIMEOUT_MS)

      let pushed = []
      if (Array.isArray(args.push_files) && args.push_files.length) {
        pushed = await pushFilesToRemote(target, args.push_files, { env })
      }

      const res = await executeEgo(target, ['nodejs'], {
        input: args.script,
        timeoutMs,
        serverName,
        env,
      })

      let pulled = []
      if (Array.isArray(args.pull_files) && args.pull_files.length && !res.timedOut && !res.spawnError) {
        pulled = await pullFilesFromRemote(target, args.pull_files, { env })
      }

      const text = formatEgoOutput(res, { host: target.id, timeoutMs, pushed, pulled })
      return {
        isError: res.code !== 0 || res.timedOut || Boolean(res.spawnError),
        content: [{ type: 'text', text }],
      }
    }

    return {
      isError: true,
      content: [{ type: 'text', text: `Unknown Ego bridge tool: ${toolName}` }],
    }
  } catch (error) {
    return {
      isError: true,
      content: [{ type: 'text', text: `Ego MCP bridge error: ${error?.message || error}` }],
    }
  }
}

export function createEgoMcpServer(options = {}) {
  const server = new Server(
    { name: 'ego-lite-bridge', version: '1.0.0' },
    { capabilities: { tools: {} }, instructions: EGO_MCP_INSTRUCTIONS },
  )
  server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools: EGO_BRIDGE_TOOLS,
  }))
  server.setRequestHandler(CallToolRequestSchema, async request => {
    const params = request.params || {}
    const resolvedEnv = typeof options.envProvider === 'function'
      ? await options.envProvider()
      : options.env
    return handleEgoBridgeToolCall(params.name, params.arguments, { ...options, env: resolvedEnv })
  })
  return server
}
