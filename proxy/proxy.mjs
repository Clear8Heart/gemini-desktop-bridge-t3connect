#!/usr/bin/env node
// Sandbox-side stdio MCP proxy. Gemini's task mode launches this file; it has no
// dependencies and only forwards JSON-RPC lines to the privileged host on 127.0.0.1.
// Tools are defined by the host, so new tools never require re-adding the MCP in Gemini.
import { execFile } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { request } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'

const ENDPOINT_FILE = process.env.GCU_ENDPOINT
  || join(homedir(), '.local', 'share', 'gemini-mcp', 'computer-use', 'endpoint.json')
const APP_NAME = 'Gemini Computer Use'
// Optional first argument selects a bridged server on the host, e.g. `proxy.mjs terminal`.
const ROUTE = process.argv[2] ? `/mcp/${process.argv[2]}` : '/mcp'
let protocolVersion = null
let triedLaunch = false

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const write = message => process.stdout.write(JSON.stringify(message) + '\n')

async function endpoint() {
  const config = JSON.parse(await readFile(ENDPOINT_FILE, 'utf8'))
  if (!Number.isInteger(config.port) || !/^[0-9a-f]{64}$/.test(config.token)) throw new Error('bad endpoint file')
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
    const req = request({ host: '127.0.0.1', port, path: ROUTE, method: 'POST', headers }, res => {
      let data = ''
      res.setEncoding('utf8')
      res.on('data', chunk => { data += chunk })
      res.on('end', () => resolve({ status: res.statusCode, type: res.headers['content-type'] || '', data }))
      res.on('error', reject)
    })
    req.on('error', reject)
    req.setTimeout(11 * 60 * 1000, () => req.destroy(new Error('host timed out')))
    req.end(body)
  })
}

async function postWithLaunch(body) {
  try {
    return await post(await endpoint(), body)
  } catch (error) {
    if (triedLaunch) throw error
    triedLaunch = true
    execFile('/usr/bin/open', ['-g', '-a', APP_NAME], () => {})
    for (let attempt = 0; attempt < 20; attempt++) {
      await sleep(500)
      try { return await post(await endpoint(), body) } catch {}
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
    if (response.status === 403) throw new Error('host rejected the token (restart Gemini Computer Use)')
    for (const reply of parseMessages(response)) {
      if (message.method === 'initialize' && reply.result?.protocolVersion) protocolVersion = reply.result.protocolVersion
      write(reply)
    }
  } catch (error) {
    if (message.id === undefined) return
    write({
      jsonrpc: '2.0',
      id: message.id,
      error: { code: -32000, message: `Gemini Computer Use host unavailable: ${error.message}. Open "${APP_NAME}" from ~/Applications.` },
    })
  }
}

createInterface({ input: process.stdin }).on('line', line => { if (line.trim()) handle(line) })
