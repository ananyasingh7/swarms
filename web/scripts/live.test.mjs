// ABOUTME: Tests for the shared live socket: scope in the URL, quiet swaps when a view changes project.
import assert from 'node:assert/strict'
import { test } from 'node:test'

// live.mjs reads window, document and WebSocket when it runs, so stub them before importing it.
const sockets = []
class FakeSocket {
  constructor(url) { this.url = url; this.closed = false; sockets.push(this) }
  close() { this.closed = true; this.onclose?.() }
}
globalThis.WebSocket = FakeSocket
globalThis.window = { location: { origin: 'http://swarm.test' } }
globalThis.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
const { subscribe, onStatus } = await import('../src/lib/live.mjs')
const tick = () => new Promise((resolve) => setTimeout(resolve, 5))

test('a lone listener switching projects keeps the live indicator on', async () => {
  const statuses = []
  onStatus((value) => statuses.push(value))
  const unsubscribeA = subscribe(() => {}, 'X')
  const first = sockets.at(-1)
  assert.equal(first.url, 'ws://swarm.test/api/ws?project_id=X')
  first.onopen()
  assert.deepEqual(statuses, [false, true])

  // The view switches projects: unsubscribe, then subscribe, in the same tick.
  unsubscribeA()
  const unsubscribeB = subscribe(() => {}, 'Y')
  await tick()
  const second = sockets.at(-1)
  assert.equal(second.url, 'ws://swarm.test/api/ws?project_id=Y')
  assert.equal(first.closed, true)
  assert.deepEqual(statuses, [false, true], 'no false blip during the switch')

  // Nothing left listening: the socket closes and the indicator goes off.
  unsubscribeB()
  await tick()
  assert.equal(second.closed, true)
  assert.equal(statuses.at(-1), false)
})
