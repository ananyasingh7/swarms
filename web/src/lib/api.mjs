// ABOUTME: Thin fetch wrapper for the control plane. Same origin when served by it; set
// ABOUTME: NEXT_PUBLIC_SWARM_API for `next dev` on :3010.

export const API_BASE = process.env.NEXT_PUBLIC_SWARM_API || ''

export async function api(path, { method = 'GET', body, signal } = {}) {
  const response = await fetch(`${API_BASE}/api${path}`, {
    method,
    signal,
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  const text = await response.text()
  const data = text ? JSON.parse(text) : null
  if (!response.ok) {
    const detail = data && data.detail ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : response.statusText
    throw new Error(detail)
  }
  return data
}
