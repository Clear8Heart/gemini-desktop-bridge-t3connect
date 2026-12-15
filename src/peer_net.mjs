// Tailscale-only peer binding and source-IP allowlist helpers for gemini-terminal-bridge.
import { networkInterfaces } from 'node:os'

export function normalizeIp(raw) {
  if (typeof raw !== 'string') return ''
  const trimmed = raw.trim()
  if (trimmed.startsWith('::ffff:')) return trimmed.slice('::ffff:'.length)
  return trimmed
}

export function isLoopbackIp(raw) {
  const ip = normalizeIp(raw)
  return ip === '127.0.0.1' || ip === '::1'
}

export function isTailscaleIpv4(raw) {
  const ip = normalizeIp(raw)
  const parts = ip.split('.')
  if (parts.length !== 4) return false
  const nums = parts.map(p => (/^\d+$/.test(p) ? Number(p) : -1))
  if (nums.some(n => n < 0 || n > 255)) return false
  // Tailscale CGNAT range: 100.64.0.0/10 (100.64.0.0 - 100.127.255.255)
  return nums[0] === 100 && nums[1] >= 64 && nums[1] <= 127
}

export function detectTailscaleIpv4(ifaces = networkInterfaces()) {
  for (const entries of Object.values(ifaces || {})) {
    if (!Array.isArray(entries)) continue
    for (const entry of entries) {
      if (!entry || entry.internal) continue
      const family = typeof entry.family === 'string' ? entry.family : String(entry.family)
      if ((family === 'IPv4' || family === '4') && isTailscaleIpv4(entry.address)) {
        return entry.address
      }
    }
  }
  return ''
}

export function resolvePeerBindAddress(spec, ifaces = networkInterfaces()) {
  if (!spec) return ''
  const trimmed = String(spec).trim()
  if (!trimmed || trimmed === '0' || trimmed.toLowerCase() === 'false') return ''
  if (trimmed === '1' || trimmed.toLowerCase() === 'true' || trimmed.toLowerCase() === 'auto' || trimmed.toLowerCase() === 'auto-tailscale') {
    return detectTailscaleIpv4(ifaces)
  }
  if (!isTailscaleIpv4(trimmed)) {
    throw new Error(`Refusing non-Tailscale peerBind address: ${trimmed}`)
  }
  return trimmed
}

export function parseAllowedPeers(rawList) {
  const out = new Set()
  const items = Array.isArray(rawList)
    ? rawList
    : typeof rawList === 'string'
      ? rawList.split(',')
      : []
  for (const item of items) {
    const ip = normalizeIp(String(item || ''))
    if (ip && isTailscaleIpv4(ip)) out.add(ip)
  }
  return out
}

export function isAuthorizedSource(request, allowedPeers = new Set()) {
  if (!request || !request.socket) return false
  // Browsers always send Origin or Sec-Fetch-Site; MCP & server-to-server clients never do.
  if (request.headers?.origin || request.headers?.['sec-fetch-site']) return false
  const remote = normalizeIp(request.socket.remoteAddress || '')
  if (isLoopbackIp(remote)) return true
  if (allowedPeers && allowedPeers.size > 0 && allowedPeers.has(remote) && isTailscaleIpv4(remote)) {
    return true
  }
  return false
}
