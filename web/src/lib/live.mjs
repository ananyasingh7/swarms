// ABOUTME: One live WebSocket per browser tab, shared by every view. Browsers allow only 6 plain
// ABOUTME: HTTP connections per server, so per-view EventSources starved page loads across tabs.

import { API_BASE } from './api.mjs'

const listeners = new Set()
const statusListeners = new Set()
let socket = null
let connected = false
let retry = 0
let timer = null

function socketUrl() {
  const base = API_BASE || (typeof window !== 'undefined' ? window.location.origin : '')
  return `${base.replace(/^http/, 'ws')}/api/ws`
}

function setConnected(value) {
  connected = value
  statusListeners.forEach((listener) => listener(value))
}

function connect() {
  if (socket || typeof window === 'undefined' || document.hidden || !listeners.size) return
  socket = new WebSocket(socketUrl())
  socket.onopen = () => { retry = 0; setConnected(true) }
  socket.onmessage = (message) => {
    const event = JSON.parse(message.data)
    if (event.kind === 'keepalive') return
    listeners.forEach((listener) => listener(event))
  }
  socket.onclose = () => {
    socket = null
    setConnected(false)
    clearTimeout(timer)
    // Back off 0.5s, 1s, 2s … up to 10s; reconnect at once when the tab is shown again.
    timer = setTimeout(connect, Math.min(10000, 500 * 2 ** retry++))
  }
}

function disconnect() {
  clearTimeout(timer)
  if (socket) { socket.onclose = null; socket.close(); socket = null }
  setConnected(false)
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => (document.hidden ? disconnect() : connect()))
}

/** Receive every live event; returns an unsubscribe function. */
export function subscribe(listener) {
  listeners.add(listener)
  connect()
  return () => {
    listeners.delete(listener)
    if (!listeners.size) disconnect()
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
