#!/usr/bin/env node
// Sandbox-side stdio MCP proxy (macOS & Windows). Gemini's task mode launches this file;
// it has zero npm dependencies and only forwards JSON-RPC lines to the unsandboxed host
// on 127.0.0.1.
import { execFile, spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { request } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'

const IS_WIN = process.platform === 'win32'
const DEFAULT_DIR = IS_WIN
  ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'gemini-mcp', 'terminal-bridge')
  : join(homedir(), '.local', 'share', 'gemini-mcp', 'terminal-bridge')
const ENDPOINT_FILE = process.env.GTB_ENDPOINT || join(DEFAULT_DIR, 'endpoint.json')
const APP_NAME = 'Gemini Terminal Bridge'
const WIN_TRAY_EXE = join(DEFAULT_DIR, 'GeminiTerminalBridge.exe')
let protocolVersion = null
let triedLaunch = false
let initialized = false
let lastEndpointKey = null

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const write = message => process.stdout.write(JSON.stringify(message) + '\n')

function endpointKey(config) {
  return `${config.pid || ''}:${config.port}:${config.token}`
}

function notifyIfEndpointChanged(config) {
  const key = endpointKey(config)
  if (!lastEndpointKey) {
    lastEndpointKey = key
    return
  }
  if (key !== lastEndpointKey) {
    lastEndpointKey = key
    if (initialized) {
      write({ jsonrpc: '2.0', method: 'notifications/tools/list_changed' })
    }
  }
}

async function endpoint() {
  const config = JSON.parse(await readFile(ENDPOINT_FILE, 'utf8'))
  if (!Number.isInteger(config.port) || !/^[0-9a-f]{64}$/.test(config.token)) {
    throw new Error('bad endpoint file')
  }
  return config
}

function post({ port, token }, body) {
  return new Promise((resolve, reject) => {
    const headers = {
      Authorization: 'Bearer ' + token,
      'Content-Type': 'application/json',
      Accept: 'application/json, text/event-stream',
      'Content-Length': Buffer.byteLength(body),
    }
    if (protocolVersion) headers['MCP-Protocol-Version'] = protocolVersion
    const req = request({ host: '127.0.0.1', port, path: '/mcp', method: 'POST', headers }, res => {
      let data = ''
      res.setEncoding('utf8')
      res.on('data', chunk => { data += chunk })
      res.on('end', () => resolve({ status: res.statusCode, type: res.headers['content-type'] || '', data }))
      res.on('error', reject)
    })
    req.on('error', reject)
    req.setTimeout(16 * 60 * 1000, () => req.destroy(new Error('host timed out')))
    req.end(body)
  })
}

function tryLaunchHostApp() {
  try {
    if (IS_WIN) {
      if (!existsSync(WIN_TRAY_EXE)) return
      const child = spawn(WIN_TRAY_EXE, [], { detached: true, stdio: 'ignore', windowsHide: true })
      child.unref()
    } else {
      execFile('/usr/bin/open', ['-g', '-a', APP_NAME], () => {})
    }
  } catch {}
}

async function postWithLaunch(body) {
  try {
    const cfg = await endpoint()
    const res = await post(cfg, body)
    triedLaunch = false
    notifyIfEndpointChanged(cfg)
    return res
  } catch (error) {
    if (triedLaunch) throw error
    triedLaunch = true
    tryLaunchHostApp()
    for (let attempt = 0; attempt < 20; attempt++) {
      await sleep(500)
      try {
        const cfg = await endpoint()
        const res = await post(cfg, body)
        triedLaunch = false
        notifyIfEndpointChanged(cfg)
        return res
      } catch {}
    }
    throw error
  }
}

function parseMessages({ type, data }) {
  if (!data.trim()) return []
  if (type.includes('text/event-stream')) {
    return data.split('\n').filter(line => line.startsWith('data:')).map(line => JSON.parse(line.slice(5)))
  }
  const parsed = JSON.parse(data)
  return Array.isArray(parsed) ? parsed : [parsed]
}

async function handle(line) {
  let message
  try { message = JSON.parse(line) } catch { return }
  try {
    const response = await postWithLaunch(line)
    if (response.status === 403) throw new Error('host rejected the token (restart Gemini Terminal Bridge)')
    for (const reply of parseMessages(response)) {
      if (message.method === 'initialize' && reply.result?.protocolVersion) {
        protocolVersion = reply.result.protocolVersion
        initialized = true
      }
      write(reply)
    }
    if (message.method === 'notifications/initialized') {
      initialized = true
    }
  } catch (error) {
    if (message.id === undefined) return
    const hint = IS_WIN
      ? `Launch "${APP_NAME}" from the Start Menu or run ${WIN_TRAY_EXE}.`
      : `Open "${APP_NAME}" from ~/Applications.`
    write({
      jsonrpc: '2.0',
      id: message.id,
      error: {
        code: -32000,
        message: `Gemini Terminal Bridge host unavailable: ${error.message}. ${hint}`,
      },
    })
  }
}

setInterval(async () => {
  if (!initialized) return
  try {
    notifyIfEndpointChanged(await endpoint())
  } catch {}
}, 3000).unref()

createInterface({ input: process.stdin }).on('line', line => { if (line.trim()) handle(line) })
