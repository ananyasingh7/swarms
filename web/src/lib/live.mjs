// ABOUTME: One live WebSocket per browser tab, shared by every view. Browsers allow only 6 plain
// ABOUTME: HTTP connections per server, so per-view EventSources starved page loads across tabs.

import { API_BASE } from './api.mjs'

const listeners = new Map() // listener -> projectId, or null for every project
const statusListeners = new Set()
let socket = null
let socketScope = null
let connected = false
let retry = 0
let timer = null
let idleTimer = null // a pending disconnect, cancelled if a listener arrives first

/** One project when every listener asks for the same one; otherwise every project. */
function scope() {
  const ids = new Set(listeners.values())
  return ids.size === 1 && [...ids][0] ? [...ids][0] : null
}

function socketUrl(project) {
  const base = API_BASE || (typeof window !== 'undefined' ? window.location.origin : '')
  const query = project ? `?project_id=${encodeURIComponent(project)}` : ''
  return `${base.replace(/^http/, 'ws')}/api/ws${query}`
}

function setConnected(value) {
  connected = value
  statusListeners.forEach((listener) => listener(value))
}

function connect() {
  if (socket || typeof window === 'undefined' || document.hidden || !listeners.size) return
  socketScope = scope()
  socket = new WebSocket(socketUrl(socketScope))
  socket.onopen = () => { retry = 0; setConnected(true) }
  socket.onmessage = (message) => {
    const event = JSON.parse(message.data)
    if (event.kind === 'keepalive') return
    listeners.forEach((_, listener) => listener(event))
  }
  socket.onclose = () => {
    socket = null
    setConnected(false)
    clearTimeout(timer)
    // Back off 0.5s, 1s, 2s … up to 10s; reconnect at once when the tab is shown again.
    timer = setTimeout(connect, Math.min(10000, 500 * 2 ** retry++))
  }
}

/** Replace the socket when the scope changed. Quiet: the status stays put until the new one opens. */
function rescope() {
  if (!socket || socketScope === scope()) return
  clearTimeout(timer)
  socket.onclose = null
  socket.close()
  socket = null
  connect()
}

function disconnect() {
  clearTimeout(timer)
  clearTimeout(idleTimer)
  idleTimer = null
  if (socket) { socket.onclose = null; socket.close(); socket = null }
  setConnected(false)
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => (document.hidden ? disconnect() : connect()))
}

/**
 * Receive live events; returns an unsubscribe function. Pass a projectId to have the server send
 * only that project's events. The socket is swapped quietly when the scope changes.
 */
export function subscribe(listener, projectId = null) {
  listeners.set(listener, projectId)
  clearTimeout(idleTimer)
  idleTimer = null
  rescope()
  connect()
  return () => {
    listeners.delete(listener)
    // Defer the empty check: a view switching projects unsubscribes, then subscribes in the same
    // tick, and that must not drop the live indicator.
    if (!listeners.size) idleTimer = setTimeout(() => { idleTimer = null; if (!listeners.size) disconnect() }, 0)
    else rescope()
  }
}

export function onStatus(listener) {
  statusListeners.add(listener)
  listener(connected)
  return () => statusListeners.delete(listener)
}

/** Collects events and hands them over in one batch, so a burst renders once. */
export function batcher(flush, waitMs = 200) {
  let pending = []
  let handle = null
  return {
    push(event) {
      pending.push(event)
      if (!handle) handle = setTimeout(() => { const batch = pending; pending = []; handle = null; flush(batch) }, waitMs)
    },
    cancel() { clearTimeout(handle); handle = null; pending = [] },
  }
}
