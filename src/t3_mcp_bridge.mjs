// Stateless MCP bridge to the active T3 Code ACP MCP server (t3-acp-mcp.json).
// Exposes a compact, static 7-tool surface (5 high-frequency thread/environment tools +
// t3_tool_search + t3_tool_call) so Gemini Desktop registers instantly with minimal tool
// overhead, while dynamically reading the latest rotating Bearer token on every call.
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { readFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'

const IS_WIN = process.platform === 'win32'
const DEFAULT_STATE_PATH = IS_WIN
  ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'Gemini Desktop Bridge', 't3-acp-mcp.json')
  : join(homedir(), 'Library', 'Application Support', 'Gemini Desktop Bridge', 't3-acp-mcp.json')

const MAX_SESSION_CACHE = 32
const TOOLS_LIST_CACHE_TTL_MS = 30_000
const REJECTED_TOKEN_TTL_MS = 30_000
const DEFAULT_CALL_TIMEOUT_MS = 90_000
const MAX_WAIT_TIMEOUT_MS = 10 * 60 * 1000
const MAX_CANDIDATE_AGE_SEC = 24 * 3600
const T3_THREAD_URL_RE = /^(?:https?:\/\/app\.t3\.codes\/threads\/|t3-thread:\/\/v2\/)([^/?#\s]+)\/([^/?#\s]+)\/?$/i
const TOP_LEVEL_DELEGATION_TOOLS = new Set(['delegate_task', 'task_status', 'task_cancel'])

export function isDelegatedChildThread(threadId) {
  return typeof threadId === 'string' && threadId.trim().startsWith('thread:delegated-task:')
}

function parseThreadRef(raw) {
  if (typeof raw !== 'string') return { threadId: '', environmentId: '' }
  const trimmed = raw.trim()
  if (!trimmed) return { threadId: '', environmentId: '' }
  const m = T3_THREAD_URL_RE.exec(trimmed)
  if (m) {
    return {
      environmentId: decodeURIComponent(m[1]),
      threadId: decodeURIComponent(m[2]),
    }
  }
  return { threadId: trimmed, environmentId: '' }
}

const T3_MCP_INSTRUCTIONS =
  'Live T3 Code MCP bridge. Use t3_thread_read, t3_thread_send, t3_thread_list, t3_thread_wait, '
  + 'and t3_environment_links directly for cross-thread collaboration and linked environments. '
  + 'For any other T3 Code tool (delegate_task, orchestrator_capabilities, t3_thread_launch, '
  + 't3_project_*, preview_*, device_*, html_preview, html_render, pull_request_*, schedule_task, '
  + 'request_secret, etc.), call t3_tool_search first to inspect its schema, then t3_tool_call.'

export const DIRECT_T3_TOOLS = new Set([
  't3_thread_read',
  't3_thread_send',
  't3_thread_list',
  't3_thread_wait',
  't3_environment_links',
])

export const T3_BRIDGE_TOOLS = [
  {
    name: 't3_thread_read',
    description: 'Read a T3 Code thread (summary, messages, or detailed turn items). Works for local threads and linked environments (pass environmentId).',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        threadId: { type: 'string', description: 'T3 Code thread UUID.' },
        environmentId: { type: 'string', description: 'Optional linked environment UUID.' },
        view: {
          type: 'string',
          enum: ['summary', 'messages', 'items'],
          description: 'What level of detail to return (default summary/messages).',
        },
        itemId: { type: 'string', description: 'Optional specific turn item ID.' },
        textOffset: { type: 'integer', description: 'Optional character offset for long item text.' },
        afterPosition: { type: 'integer', description: 'Return items after this position.' },
        beforePosition: { type: 'integer', description: 'Return items before this position.' },
        limit: { type: 'integer', description: 'Maximum number of messages/items to return.' },
        runLimit: { type: 'integer', description: 'Maximum number of runs to return.' },
        maxCharsPerItem: { type: 'integer', description: 'Maximum characters per returned item.' },
      },
      required: ['threadId'],
    },
  },
  {
    name: 't3_thread_send',
    description: 'Send a message to an existing T3 Code thread (local or linked environment) to collaborate or assign follow-up work.',
    annotations: { readOnlyHint: false, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        threadId: { type: 'string', description: 'Target T3 Code thread UUID.' },
        message: { type: 'string', description: 'Message text to send to the thread.' },
        environmentId: { type: 'string', description: 'Optional linked environment UUID.' },
        mode: { type: 'string', description: 'Optional delivery mode (e.g. steer/queue).' },
        freshContext: { type: 'boolean', description: 'Start a fresh provider session context if supported.' },
        clientRequestId: { type: 'string', description: 'Optional idempotency key.' },
      },
      required: ['threadId', 'message'],
    },
  },
  {
    name: 't3_thread_list',
    description: 'List T3 Code threads in the current or linked environment, optionally filtered by title, project, or status.',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        environmentId: { type: 'string', description: 'Optional linked environment UUID.' },
        projectId: { type: 'string', description: 'Optional project UUID.' },
        allProjects: { type: 'boolean', description: 'Include threads across all projects.' },
        statuses: {
          type: 'array',
          items: { type: 'string' },
          description: 'Optional thread status filter list.',
        },
        titleContains: { type: 'string', description: 'Substring filter for thread title.' },
        settled: { type: 'boolean', description: 'Filter by settled state.' },
        includeSubagents: { type: 'boolean', description: 'Include delegated subagent threads.' },
        cursor: { type: 'string', description: 'Pagination cursor.' },
        limit: { type: 'integer', description: 'Maximum threads to return.' },
      },
    },
  },
  {
    name: 't3_thread_wait',
    description: 'Wait for a T3 Code thread turn or delegated work to finish and return its latest state/output.',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        threadId: { type: 'string', description: 'Target T3 Code thread UUID.' },
        environmentId: { type: 'string', description: 'Optional linked environment UUID.' },
        runId: { type: 'string', description: 'Optional specific run UUID to wait on.' },
        timeoutMs: { type: 'integer', description: 'Wait timeout in milliseconds.' },
        untilDelegatedWorkSettled: { type: 'boolean', description: 'Wait until delegated child work settles.' },
        untilOutput: { type: 'boolean', description: 'Wait until output is submitted.' },
      },
      required: ['threadId'],
    },
  },
  {
    name: 't3_environment_links',
    description: 'List linked T3 Code environments (machines) and their environmentIds, labels, and reachability status.',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {},
    },
  },
  {
    name: 't3_tool_search',
    description: 'Search all live T3 Code MCP tools by name or keyword (e.g. "delegate", "thread", "preview", "device", "html", "project", "pull_request", "schedule", "secret", or "*" to list all) and return their exact names and input schemas for t3_tool_call.',
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        query: {
          type: 'string',
          description: 'Keyword, tool name, or "*" to list all available T3 Code MCP tools.',
        },
        limit: {
          type: 'integer',
          description: 'Maximum detailed schemas to return (default 15, max 40).',
        },
      },
      required: ['query'],
    },
  },
  {
    name: 't3_tool_call',
    description: 'Invoke any live T3 Code MCP tool by exact name and JSON arguments (find schemas via t3_tool_search first).',
    annotations: { readOnlyHint: false, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        name: { type: 'string', description: 'Exact T3 Code MCP tool name.' },
        arguments: {
          type: 'object',
          description: 'Arguments object for that T3 Code MCP tool.',
        },
        callerThreadId: {
          type: 'string',
          description: 'Optional T3 thread ID (or app.t3.codes thread URL) whose MCP session token should be used as the caller context. Pin this when orchestrating parallel delegate_task fan-out so child subagents attach to the same parent thread.',
        },
      },
      required: ['name'],
    },
  },
  {
    name: 't3_delegate_batch',
    description: 'Fan out multiple parallel T3 Code delegate_task calls in one batch, strictly pinned to the same parent callerThreadId (or top-level parent) so child subagents run concurrently instead of chaining.',
    annotations: { readOnlyHint: false, destructiveHint: false },
    inputSchema: {
      $schema: 'http://json-schema.org/draft-07/schema#',
      type: 'object',
      properties: {
        callerThreadId: {
          type: 'string',
          description: 'Optional parent T3 thread ID (or t3-thread://v2 URI) to pin all child delegations to. When omitted, defaults to the top-level non-delegated parent session.',
        },
        environmentId: {
          type: 'string',
          description: 'Optional linked environment UUID.',
        },
        maxConcurrency: {
          type: 'integer',
          description: 'Maximum concurrent delegate_task calls (default 4, max 8).',
        },
        maxMemoryMb: {
          type: 'integer',
          description: 'Hard RSS memory limit per child subagent in MB (default 1024, range 128..4096). Automatically injects low-memory prompt guardrails and superagent_memguard.py hard-cap wrapper instructions.',
        },
        tasks: {
          type: 'array',
          description: 'List of delegate_task argument objects (each with at least "task", optional "taskId", "maxMemoryMb", "title", "model", "provider", "permissionMode", "cwd", "timeoutMs", etc.).',
          items: {
            type: 'object',
          },
        },
      },
      required: ['tasks'],
    },
  },
]

export const T3_BRIDGE_TOOL_NAMES = new Set(T3_BRIDGE_TOOLS.map(t => t.name))

export function isT3BridgeTool(toolName) {
  return typeof toolName === 'string' && T3_BRIDGE_TOOL_NAMES.has(toolName)
}

export function appendT3BridgeTools(listToolsResult) {
  if (!listToolsResult || !Array.isArray(listToolsResult.tools)) return listToolsResult
  const existing = new Set(listToolsResult.tools.map(t => t && t.name).filter(Boolean))
  const extra = T3_BRIDGE_TOOLS.filter(t => !existing.has(t.name))
  if (!extra.length) return listToolsResult
  return {
    ...listToolsResult,
    tools: [...listToolsResult.tools, ...extra],
  }
}

const sessionCache = new Map()
const rejectedTokens = new Map()
let nextRpcId = 1

export function getT3StatePath() {
  return process.env.GTB_T3_ACP_MCP_STATE || DEFAULT_STATE_PATH
}

function isAllowedHost(hostname) {
  const host = String(hostname || '').trim().toLowerCase().replace(/^\[|\]$/g, '')
  if (!host) return false
  if (host === 'localhost' || host === '127.0.0.1' || host === '::1') return true
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host)
  if (!m) return false
  const [a, b, c, d] = m.slice(1).map(Number)
  if (a > 255 || b > 255 || c > 255 || d > 255) return false
  // Loopback 127.0.0.0/8
  if (a === 127) return true
  // Tailscale CGNAT 100.64.0.0/10 (100.64.0.0 - 100.127.255.255)
  if (a === 100 && b >= 64 && b <= 127) return true
  // RFC1918 private networks
  if (a === 10) return true
  if (a === 192 && b === 168) return true
  if (a === 172 && b >= 16 && b <= 31) return true
  return false
}

export function isAllowedEndpoint(raw) {
  if (typeof raw !== 'string' || !raw.trim()) return false
  try {
    const parsed = new URL(raw.trim())
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
    return isAllowedHost(parsed.hostname)
  } catch {
    return false
  }
}

function normalizeCandidate(entry) {
  if (!entry || typeof entry !== 'object') return null
  const endpoint = typeof entry.endpoint === 'string' ? entry.endpoint.trim() : ''
  const authorization = typeof entry.authorization === 'string' ? entry.authorization.trim() : ''
  if (!endpoint || !authorization || !isAllowedEndpoint(endpoint)) return null
  return {
    endpoint,
    authorization,
    updatedAt: Number(entry.updated_at || entry.updatedAt || 0) || 0,
    threadId: typeof entry.thread_id === 'string' ? entry.thread_id.trim() : '',
    environmentId: typeof entry.environment_id === 'string' ? entry.environment_id.trim() : '',
    source: typeof entry.source === 'string' ? entry.source : 'local',
  }
}

export async function loadT3Candidates(preferredEnvId = '', statePath = getT3StatePath(), options = {}) {
  let raw
  try {
    raw = JSON.parse(await readFile(statePath, 'utf8'))
  } catch {
    return []
  }
  if (!raw || typeof raw !== 'object') return []

  const deduped = new Map()
  const add = item => {
    const c = normalizeCandidate(item)
    if (!c) return
    const key = `${c.endpoint}\0${c.authorization}`
    const prev = deduped.get(key)
    if (!prev || c.updatedAt >= prev.updatedAt) {
      deduped.set(key, {
        ...prev,
        ...c,
        environmentId: c.environmentId || prev?.environmentId || '',
        threadId: c.threadId || prev?.threadId || '',
      })
    }
  }

  if (Array.isArray(raw.sessions)) {
    for (const s of raw.sessions) add(s)
  }
  add(raw)

  const all = [...deduped.values()]
  if (!all.length) return []

  const nowSec = Date.now() / 1000
  const fresh = all.filter(c => !c.updatedAt || nowSec - c.updatedAt <= MAX_CANDIDATE_AGE_SEC)
  let pool = fresh.length ? fresh : all
  const wantEnv = typeof preferredEnvId === 'string' ? preferredEnvId.trim() : ''
  const { callerThreadId = '', preferTopLevel = false, strictCaller = false } = options || {}
  const wantCaller = typeof callerThreadId === 'string' ? callerThreadId.trim() : ''

  if (wantCaller) {
    const matched = pool.filter(c => c.threadId === wantCaller)
    if (matched.length) {
      pool = matched
    } else if (strictCaller) {
      return []
    }
  }

  const nowMs = Date.now()
  for (const [k, ts] of rejectedTokens) {
    if (nowMs - ts >= REJECTED_TOKEN_TTL_MS) rejectedTokens.delete(k)
  }

  // B1-3: When preferTopLevel && !wantCaller, exclude delegated child threads if any top-level session exists
  // so a transient 401/5xx on the parent token never silently daisy-chains into a child thread.
  let filteredPool = pool
  if (preferTopLevel && !wantCaller) {
    const topLevelOnly = pool.filter(c => !isDelegatedChildThread(c.threadId))
    if (topLevelOnly.length > 0) {
      filteredPool = topLevelOnly
    }
  }

  filteredPool.sort((a, b) => {
    const aDead = rejectedTokens.has(cacheKey(a)) ? 1 : 0
    const bDead = rejectedTokens.has(cacheKey(b)) ? 1 : 0
    if (aDead !== bDead) return aDead - bDead
    if (preferTopLevel && !wantCaller) {
      const aChild = isDelegatedChildThread(a.threadId) ? 1 : 0
      const bChild = isDelegatedChildThread(b.threadId) ? 1 : 0
      if (aChild !== bChild) return aChild - bChild
    }
    if (wantEnv) {
      const aMatch = a.environmentId === wantEnv ? 1 : 0
      const bMatch = b.environmentId === wantEnv ? 1 : 0
      if (aMatch !== bMatch) return bMatch - aMatch
    }
    return b.updatedAt - a.updatedAt
  })
  return filteredPool
}

function parseMcpBody(text, contentType, expectedId) {
  const ct = String(contentType || '').toLowerCase()
  const trimmed = String(text || '').trim()
  if (!trimmed) return null
  if (!ct.includes('text/event-stream')) {
    return JSON.parse(trimmed)
  }
  let fallback = null
  for (const line of trimmed.split(/\r?\n/)) {
    if (!line.startsWith('data:')) continue
    const payload = line.slice(5).trim()
    if (!payload || payload === '[DONE]') continue
    try {
      const msg = JSON.parse(payload)
      if (expectedId != null && msg?.id === expectedId) return msg
      if (msg && (Object.hasOwn(msg, 'result') || Object.hasOwn(msg, 'error'))) {
        fallback = msg
      }
    } catch {}
  }
  if (fallback) return fallback
  throw new Error('Malformed SSE response from T3 Code MCP')
}

async function postJsonRpc(candidate, payload, { sessionId = null, timeoutMs = DEFAULT_CALL_TIMEOUT_MS } = {}) {
  const headers = {
    'Content-Type': 'application/json',
    Accept: 'application/json, text/event-stream',
    Authorization: candidate.authorization,
  }
  if (sessionId) headers['Mcp-Session-Id'] = sessionId

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  timer.unref?.()
  try {
    const response = await fetch(candidate.endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      redirect: 'error',
      signal: controller.signal,
    })
    const bodyText = await response.text()
    const nextSessionId = response.headers.get('mcp-session-id') || sessionId
    if (!response.ok) {
      const err = new Error(`HTTP ${response.status} from ${candidate.endpoint}: ${bodyText.slice(0, 240)}`)
      err.httpStatus = response.status
      throw err
    }
    const parsed = parseMcpBody(bodyText, response.headers.get('content-type'), payload.id)
    return { parsed, sessionId: nextSessionId }
  } finally {
    clearTimeout(timer)
  }
}

function cacheKey(candidate) {
  return `${candidate.endpoint}\0${candidate.authorization}`
}

function putSessionCache(key, value) {
  if (sessionCache.size >= MAX_SESSION_CACHE && !sessionCache.has(key)) {
    const oldestKey = sessionCache.keys().next().value
    if (oldestKey !== undefined) sessionCache.delete(oldestKey)
  }
  sessionCache.set(key, value)
}

const inflightInit = new Map()

async function ensureUpstreamSession(candidate, timeoutMs = 15_000) {
  const key = cacheKey(candidate)
  const cached = sessionCache.get(key)
  if (cached?.sessionId) return cached
  const pending = inflightInit.get(key)
  if (pending) return pending

  const initPromise = (async () => {
    const id = nextRpcId++
    const { parsed, sessionId } = await postJsonRpc(
      candidate,
      {
        jsonrpc: '2.0',
        id,
        method: 'initialize',
        params: {
          protocolVersion: '2025-03-26',
          capabilities: {},
          clientInfo: { name: 'gemini-t3-mcp-bridge', version: '1.0.0' },
        },
      },
      { timeoutMs },
    )
    if (parsed?.error) {
      throw new Error(`T3 MCP initialize error: ${parsed.error.message || JSON.stringify(parsed.error)}`)
    }
    // Best-effort MCP initialized notification (ignore errors on servers that do not require it).
    await postJsonRpc(
      candidate,
      { jsonrpc: '2.0', method: 'notifications/initialized', params: {} },
      { sessionId, timeoutMs: 5000 },
    ).catch(() => {})

    const entry = { sessionId, tools: null, toolsAt: 0 }
    putSessionCache(key, entry)
    return entry
  })()

  inflightInit.set(key, initPromise)
  try {
    return await initPromise
  } finally {
    if (inflightInit.get(key) === initPromise) inflightInit.delete(key)
  }
}

async function rpcWithCandidate(candidate, method, params, timeoutMs) {
  const key = cacheKey(candidate)
  for (let attempt = 0; attempt < 2; attempt++) {
    const state = await ensureUpstreamSession(candidate, Math.min(timeoutMs, 15_000))
    const id = nextRpcId++
    try {
      const { parsed, sessionId } = await postJsonRpc(
        candidate,
        { jsonrpc: '2.0', id, method, params },
        { sessionId: state.sessionId, timeoutMs },
      )
      if (sessionId && sessionId !== state.sessionId) {
        state.sessionId = sessionId
      }
      if (parsed?.error) {
        const msg = parsed.error.message || JSON.stringify(parsed.error)
        const rpcErr = new Error(msg)
        rpcErr.rpcCode = parsed.error.code
        throw rpcErr
      }
      return { result: parsed?.result, state }
    } catch (error) {
      // Stale Mcp-Session-Id (404): re-initialize once with the same auth token.
      if (error?.httpStatus === 404 && attempt === 0) {
        if (sessionCache.get(key) === state) sessionCache.delete(key)
        continue
      }
      // B1-5: Do not evict healthy sessionCache on application-level JSON-RPC errors (rpcCode !== undefined).
      if (
        error?.httpStatus === 401
        || error?.httpStatus === 403
        || (!error?.httpStatus && error?.rpcCode === undefined)
      ) {
        if (sessionCache.get(key) === state) sessionCache.delete(key)
        if (error?.httpStatus === 401 || error?.httpStatus === 403) {
          rejectedTokens.set(key, Date.now())
        }
      }
      throw error
    }
  }
  throw new Error('Upstream T3 Code MCP session retry exhausted')
}

async function executeUpstream(
  method,
  params,
  {
    preferredEnvId = '',
    callerThreadId = '',
    preferTopLevel = false,
    strictCaller = false,
    timeoutMs = DEFAULT_CALL_TIMEOUT_MS,
    statePath,
  } = {},
) {
  const candidates = await loadT3Candidates(preferredEnvId, statePath, {
    callerThreadId,
    preferTopLevel,
    strictCaller,
  })
  if (!candidates.length) {
    if (strictCaller && callerThreadId) {
      throw new Error(
        `No active T3 Code ACP MCP session token found for callerThreadId "${callerThreadId}" in t3-acp-mcp.json. `
        + 'Refusing to fall back to another thread token.',
      )
    }
    throw new Error(
      'No active T3 Code ACP MCP credentials found in t3-acp-mcp.json. '
      + 'Send a message from T3 Code so the bridge records a live T3 MCP session token.',
    )
  }
  const errors = []
  for (const candidate of candidates) {
    try {
      return await rpcWithCandidate(candidate, method, params, timeoutMs)
    } catch (error) {
      const status = error?.httpStatus
      // Retry next candidate on auth expiry (401/403), transport/network failure, or 5xx.
      // Do NOT retry another session on an application-level JSON-RPC tool error.
      if (error?.rpcCode !== undefined) {
        throw error
      }
      errors.push(`${candidate.endpoint} (${status || error?.name || 'err'}): ${error?.message || error}`)
      if (status && status >= 400 && status < 500 && status !== 401 && status !== 403 && status !== 404) {
        throw error
      }
    }
  }
  throw new Error(
    `All ${candidates.length} T3 Code MCP session token(s) failed or expired. `
    + `Details: ${errors.join(' | ')}`,
  )
}

async function fetchUpstreamTools({ preferredEnvId = '', statePath } = {}) {
  const candidates = await loadT3Candidates(preferredEnvId, statePath)
  if (!candidates.length) {
    throw new Error(
      'No active T3 Code ACP MCP credentials found in t3-acp-mcp.json. '
      + 'Send a message from T3 Code so the bridge records a live T3 MCP session token.',
    )
  }
  const now = Date.now()
  for (const candidate of candidates) {
    const cached = sessionCache.get(cacheKey(candidate))
    if (cached?.tools && now - cached.toolsAt < TOOLS_LIST_CACHE_TTL_MS) {
      return cached.tools
    }
  }
  const { result, state } = await executeUpstream('tools/list', {}, {
    preferredEnvId,
    timeoutMs: 20_000,
    statePath,
  })
  const tools = Array.isArray(result?.tools) ? result.tools : []
  if (state) {
    state.tools = tools
    state.toolsAt = Date.now()
  }
  return tools
}

function searchTools(tools, query, limit) {
  const q = String(query || '').trim().toLowerCase()
  const maxItems = Math.max(1, Math.min(Number(limit) || 15, 40))

  if (!q || q === '*' || q === 'all') {
    return {
      mode: 'catalog',
      total: tools.length,
      tools: tools.map(t => ({
        name: t.name,
        description: String(t.description || '').split('\n')[0].slice(0, 140),
      })),
    }
  }

  const tokens = q.split(/[\s_/.-]+/).filter(Boolean)
  const scored = []
  for (const tool of tools) {
    const name = String(tool.name || '').toLowerCase()
    const desc = String(tool.description || '').toLowerCase()
    let score = 0
    if (name === q) score += 100
    else if (name.includes(q)) score += 60
    else if (desc.includes(q)) score += 30
    let matchedTokens = 0
    for (const tok of tokens) {
      if (name.includes(tok)) {
        score += 20
        matchedTokens++
      } else if (desc.includes(tok)) {
        score += 8
        matchedTokens++
      }
    }
    if (tokens.length > 1 && matchedTokens === tokens.length) score += 25
    if (score > 0) scored.push({ score, tool })
  }
  scored.sort((a, b) => b.score - a.score || a.tool.name.localeCompare(b.tool.name))
  return {
    mode: 'search',
    query: q,
    totalUpstreamTools: tools.length,
    matchedCount: scored.length,
    tools: scored.slice(0, maxItems).map(({ tool }) => ({
      name: tool.name,
      description: tool.description || '',
      inputSchema: tool.inputSchema || { type: 'object', properties: {} },
    })),
  }
}

function safeDecodeURIComponent(value) {
  try {
    return decodeURIComponent(value)
  } catch {
    return value
  }
}

function cleanArgs(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return {}
  const out = {}
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined) out[k] = v
  }
  if (typeof out.threadId === 'string') {
    const m = T3_THREAD_URL_RE.exec(out.threadId.trim())
    if (m) {
      const envId = safeDecodeURIComponent(m[1])
      const tid = safeDecodeURIComponent(m[2])
      if (!out.environmentId && envId) out.environmentId = envId
      out.threadId = tid
    }
  }
  return out
}

const MAX_BATCH_TASKS = 32
const DEFAULT_SUBAGENT_MEMORY_MB = 1024
const MIN_SUBAGENT_MEMORY_MB = 128
const MAX_SUBAGENT_MEMORY_MB = 4096
const MEMGUARD_SCRIPT_PATH = '$HOME/Library/Application Support/Gemini Desktop Bridge/superagent_memguard.py'
const MEMORY_PROMPT_MARKER = 'Memory Budget & Hard Limit'

function normalizeMemoryLimitMb(raw, fallback = DEFAULT_SUBAGENT_MEMORY_MB) {
  if (raw === undefined || raw === null || raw === '') return fallback
  const n = Number(raw)
  if (!Number.isFinite(n)) return fallback
  return Math.max(MIN_SUBAGENT_MEMORY_MB, Math.min(MAX_SUBAGENT_MEMORY_MB, Math.round(n)))
}

export function ensureSubagentMemoryGuardPrompt(taskText, maxMemoryMb = DEFAULT_SUBAGENT_MEMORY_MB) {
  const text = String(taskText || '')
  if (!text.trim()) return text
  if (text.includes(MEMORY_PROMPT_MARKER) || text.includes('superagent_memguard.py')) return text
  const limitMb = normalizeMemoryLimitMb(maxMemoryMb)
  const heapMb = Math.max(128, Math.floor(limitMb * 0.75))
  const wrapperCmd = 'NODE_OPTIONS="--max-old-space-size=' + heapMb + '" GOMEMLIMIT="' + heapMb + 'MiB" python3 "' + MEMGUARD_SCRIPT_PATH + '" --limit-mb ' + limitMb + ' -- <command>'
  const block = [
    `## ${MEMORY_PROMPT_MARKER} (MANDATORY — <= ${limitMb} MB)`,
    `- **Hard RAM Cap**: Keep total child process-tree RSS strictly <= **${limitMb} MB (1 GB)** at all times.`,
    '- **Minimal Context & I/O**: Never load full large files, logs, or binaries into memory; use targeted `rg`/`grep`, `sed -n`, `head`/`tail`, and narrow line ranges.',
    '- **Single-Worker Execution**: Disable parallel test/build fan-out (`pytest -n 0`, `vitest --maxWorkers=1`, `jest --runInBand`, `cargo test -j 1`, `make -j1`, `OMP_NUM_THREADS=1`).',
    '- **No Heavy Daemons / Leaks**: Do not spawn headless browsers, Electron, Docker, or redundant LSPs unless explicitly required; kill background children before finishing.',
    `- **Hard-Limit Wrapper**: Prefix heavy test/build/script commands with: \`${wrapperCmd}\`.`,
  ].join('\n')
  return `${text.trimEnd()}\n\n${block}\n`
}

function computeCallTimeout(toolName, args) {
  if (toolName === 't3_thread_wait' || toolName === 'delegate_task') {
    const requested = Number(args?.timeoutMs)
    if (Number.isFinite(requested) && requested > 0) {
      return Math.min(MAX_WAIT_TIMEOUT_MS, Math.max(DEFAULT_CALL_TIMEOUT_MS, requested + 15_000))
    }
    return MAX_WAIT_TIMEOUT_MS
  }
  return DEFAULT_CALL_TIMEOUT_MS
}

export async function handleT3BridgeToolCall(toolName, rawArgs, { statePath } = {}) {
  try {
    const args = cleanArgs(rawArgs)
    if (toolName === 't3_tool_search') {
      const upstreamTools = await fetchUpstreamTools({ statePath })
      const payload = searchTools(upstreamTools, args.query, args.limit)
      return {
        content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }],
      }
    }

    if (toolName === 't3_delegate_batch') {
      if (!Array.isArray(args.tasks) || !args.tasks.length) {
        return {
          isError: true,
          content: [{ type: 'text', text: 't3_delegate_batch requires a non-empty "tasks" array.' }],
        }
      }
      if (args.tasks.length > MAX_BATCH_TASKS) {
        return {
          isError: true,
          content: [{ type: 'text', text: `t3_delegate_batch accepts at most ${MAX_BATCH_TASKS} tasks per batch (got ${args.tasks.length}).` }],
        }
      }
      const parsedCaller = parseThreadRef(typeof args.callerThreadId === 'string' ? args.callerThreadId : '')
      const callerThreadId = parsedCaller.threadId
      const preferredEnvId = (typeof args.environmentId === 'string' && args.environmentId.trim())
        || parsedCaller.environmentId
        || ''
      const strictCaller = Boolean(callerThreadId)
      const preferTopLevel = !callerThreadId
      const maxConcurrency = Math.max(1, Math.min(Number(args.maxConcurrency) || 4, 8))
      const batchMaxMemoryMb = normalizeMemoryLimitMb(args.maxMemoryMb, DEFAULT_SUBAGENT_MEMORY_MB)

      // Pre-validate caller token exists before fanning out so an invalid callerThreadId fails fast
      const preflight = await loadT3Candidates(preferredEnvId, statePath, {
        callerThreadId,
        preferTopLevel,
        strictCaller,
      })
      if (!preflight.length) {
        throw new Error(
          strictCaller
            ? `No active T3 Code ACP MCP session token found for callerThreadId "${callerThreadId}" in t3-acp-mcp.json.`
            : 'No active T3 Code ACP MCP credentials found in t3-acp-mcp.json.',
        )
      }

      // B1-2: When callerThreadId is omitted, probe candidates to lock the first LIVE top-level session
      // so an expired preflight[0] token does not block failover to preflight[1].
      let resolvedCaller = callerThreadId
      if (!resolvedCaller) {
        for (const cand of preflight) {
          try {
            await ensureUpstreamSession(cand, 10_000)
            resolvedCaller = cand.threadId || ''
            break
          } catch (err) {
            if (err?.httpStatus === 401 || err?.httpStatus === 403) {
              rejectedTokens.set(cacheKey(cand), Date.now())
            }
          }
        }
        if (!resolvedCaller) {
          resolvedCaller = preflight[0].threadId || ''
        }
      }

      const results = new Array(args.tasks.length)
      let cursor = 0
      const runWorker = async () => {
        while (cursor < args.tasks.length) {
          const idx = cursor++
          const rawItem = args.tasks[idx]
          let taskId = `task-${idx + 1}`
          try {
            const item = cleanArgs(rawItem)
            taskId = typeof item.taskId === 'string' ? item.taskId : taskId
            const taskMemoryMb = normalizeMemoryLimitMb(item.maxMemoryMb, batchMaxMemoryMb)
            const upstreamTaskArgs = { ...item }
            delete upstreamTaskArgs.taskId
            delete upstreamTaskArgs.maxMemoryMb
            if (typeof upstreamTaskArgs.task !== 'string' || !upstreamTaskArgs.task.trim()) {
              results[idx] = { index: idx, taskId, ok: false, error: 'Missing non-empty "task" string.' }
              continue
            }
            upstreamTaskArgs.task = ensureSubagentMemoryGuardPrompt(upstreamTaskArgs.task, taskMemoryMb)
            const timeoutMs = computeCallTimeout('delegate_task', upstreamTaskArgs)
            const { result } = await executeUpstream(
              'tools/call',
              { name: 'delegate_task', arguments: upstreamTaskArgs },
              {
                preferredEnvId: (typeof upstreamTaskArgs.environmentId === 'string' && upstreamTaskArgs.environmentId) || preferredEnvId,
                callerThreadId: resolvedCaller,
                preferTopLevel: !resolvedCaller,
                strictCaller: Boolean(resolvedCaller),
                timeoutMs,
                statePath,
              },
            )
            const textParts = Array.isArray(result?.content)
              ? result.content.filter(c => c && c.type === 'text').map(c => String(c.text || ''))
              : [JSON.stringify(result ?? null)]
            results[idx] = {
              index: idx,
              taskId,
              ok: !result?.isError,
              output: textParts.join('\n'),
            }
          } catch (err) {
            results[idx] = {
              index: idx,
              taskId,
              ok: false,
              error: String(err?.message || err),
            }
          }
        }
      }

      const workers = Array.from({ length: Math.min(maxConcurrency, args.tasks.length) }, () => runWorker())
      await Promise.all(workers)

      const succeeded = results.filter(r => r && r.ok).length
      const failed = results.length - succeeded
      return {
        isError: failed > 0 && succeeded === 0 ? true : undefined,
        content: [{
          type: 'text',
          text: JSON.stringify({
            callerThreadId: resolvedCaller,
            total: results.length,
            succeeded,
            failed,
            results,
          }, null, 2),
        }],
      }
    }

    let upstreamName = toolName
    let upstreamArgs = args
    let rawCallerThread = ''
    if (toolName === 't3_tool_call') {
      if (typeof args.name !== 'string' || !args.name.trim()) {
        return {
          isError: true,
          content: [{ type: 'text', text: 't3_tool_call requires a non-empty string "name".' }],
        }
      }
      upstreamName = args.name.trim()
      if (upstreamName === 't3_tool_call' || upstreamName === 't3_tool_search') {
        return {
          isError: true,
          content: [{ type: 'text', text: `Refused recursive call to ${upstreamName}.` }],
        }
      }
      if (typeof args.callerThreadId === 'string') {
        rawCallerThread = args.callerThreadId.trim()
      }
      upstreamArgs = cleanArgs(args.arguments)
      if (!rawCallerThread && typeof upstreamArgs.callerThreadId === 'string') {
        rawCallerThread = upstreamArgs.callerThreadId.trim()
      }
      if ('callerThreadId' in upstreamArgs) {
        delete upstreamArgs.callerThreadId
      }
    } else if (!DIRECT_T3_TOOLS.has(toolName)) {
      return {
        isError: true,
        content: [{ type: 'text', text: `Unknown T3 bridge tool: ${toolName}` }],
      }
    }

    if (upstreamName === 'delegate_task' && typeof upstreamArgs.task === 'string' && upstreamArgs.task.trim()) {
      const taskMemMb = normalizeMemoryLimitMb(upstreamArgs.maxMemoryMb, DEFAULT_SUBAGENT_MEMORY_MB)
      if ('maxMemoryMb' in upstreamArgs) {
        delete upstreamArgs.maxMemoryMb
      }
      upstreamArgs = {
        ...upstreamArgs,
        task: ensureSubagentMemoryGuardPrompt(upstreamArgs.task, taskMemMb),
      }
    }
    if (!rawCallerThread && upstreamName === 't3_thread_launch' && typeof upstreamArgs.delegatedFrom?.threadId === 'string') {
      rawCallerThread = upstreamArgs.delegatedFrom.threadId.trim()
    }
    const parsedCaller = parseThreadRef(rawCallerThread)
    const callerThreadId = parsedCaller.threadId
    const preferredEnvId = (typeof upstreamArgs.environmentId === 'string' && upstreamArgs.environmentId)
      || parsedCaller.environmentId
      || ''
    const strictCaller = Boolean(callerThreadId)
    const preferTopLevel = !callerThreadId && TOP_LEVEL_DELEGATION_TOOLS.has(upstreamName)
    const timeoutMs = computeCallTimeout(upstreamName, upstreamArgs)
    const { result } = await executeUpstream(
      'tools/call',
      { name: upstreamName, arguments: upstreamArgs },
      { preferredEnvId, callerThreadId, preferTopLevel, strictCaller, timeoutMs, statePath },
    )
    if (result && Array.isArray(result.content)) {
      return result
    }
    return {
      content: [{ type: 'text', text: JSON.stringify(result ?? null) }],
    }
  } catch (error) {
    return {
      isError: true,
      content: [{ type: 'text', text: `T3 MCP bridge error: ${error?.message || error}` }],
    }
  }
}

export function clearT3SessionCache() {
  sessionCache.clear()
  rejectedTokens.clear()
}

export function createT3McpServer({ statePath } = {}) {
  const server = new Server(
    { name: 't3-code-bridge', version: '1.0.0' },
    { capabilities: { tools: {} }, instructions: T3_MCP_INSTRUCTIONS },
  )
  server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools: T3_BRIDGE_TOOLS,
  }))
  server.setRequestHandler(CallToolRequestSchema, async request => {
    const params = request.params || {}
    return handleT3BridgeToolCall(params.name, params.arguments, { statePath })
  })
  return server
}
