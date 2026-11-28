// ABOUTME: Tests for the dashboard's pure helpers (formatting, routing, event summaries).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { describeEvent, duration, gaugePosition, money, relativeTime, statusClass, targetLabel } from '../src/lib/format.mjs'
import { href, parseRoute, projectHref, routeProject } from '../src/lib/route.mjs'

const NOW = Date.parse('2026-11-27T12:00:00Z')

test('relative and durations', () => {
  assert.equal(relativeTime('2026-11-27T11:59:30Z', NOW), '30s ago')
  assert.equal(relativeTime('2026-11-27T10:00:00Z', NOW), '2h ago')
  assert.equal(relativeTime('2026-11-27T12:05:00Z', NOW), 'in 5m')
  assert.equal(relativeTime(null), '—')
  assert.equal(duration('2026-11-27T11:58:55Z', '2026-11-27T12:00:00Z'), '1m05s')
  assert.equal(duration('2026-11-27T09:30:00Z', null, NOW), '2h30m')
})

test('targets, money, statuses, gauges', () => {
  assert.equal(targetLabel({ harness: 'pi', model: null, provider: 'openrouter' }), 'pi:default (openrouter)')
  assert.equal(money(0.004), '<$0.01')
  assert.equal(money(1.5), '$1.50')
  assert.equal(statusClass('succeeded'), 'market-up')
  assert.equal(statusClass('rate_limited'), 'market-down')
  assert.equal(statusClass('review'), 'market-neutral')
  assert.equal(statusClass('idle'), 'market-dim')
  assert.equal(gaugePosition(150), 100)
  assert.equal(gaugePosition(null), null)
})

test('event summaries', () => {
  const [tag, text, cls] = describeEvent({ kind: 'handoff', payload: { from: 'claude:opus', to: 'codex:default', reason: 'auto: five_hour at 95%' } })
  assert.equal(tag, 'handoff')
  assert.match(text, /claude:opus → codex:default/)
  assert.equal(cls, 'market-violet')
  assert.equal(describeEvent({ kind: 'tool_result', payload: { output: 'x', is_error: true } })[2], 'market-down')
  assert.equal(describeEvent({ kind: 'mystery_kind', payload: { a: 1 } })[0], 'mystery kind')
  assert.ok(describeEvent({ kind: 'text', payload: { text: 'a'.repeat(1000) } })[1].endsWith('…'))
})

test('task routing in event lines', () => {
  assert.match(describeEvent({ kind: 'task_created', payload: { title: 'T', agent: 'demo.claude-1', by: 'demo.chief-1' } })[1], /T → claude-1 \(by chief-1\)/)
  assert.match(describeEvent({ kind: 'task_created', payload: { title: 'T', tier: 'cheap', by: 'user' } })[1], /any cheap/)
})

test('routes', () => {
  assert.deepEqual(parseRoute('#/project/demo'), { view: 'project', id: 'demo', tab: 'board', agent: null })
  assert.deepEqual(parseRoute('#/project/demo/sessions'), { view: 'project', id: 'demo', tab: 'sessions', agent: null })
  assert.deepEqual(parseRoute('#/project/demo/sessions/demo.chief-1'), { view: 'project', id: 'demo', tab: 'sessions', agent: 'demo.chief-1' })
  assert.deepEqual(parseRoute('#/agent/demo.builder-1'), { view: 'agent', id: 'demo.builder-1' })
  assert.deepEqual(parseRoute(''), { view: 'overview', id: null })
  assert.deepEqual(parseRoute('#/bogus'), { view: 'overview', id: null })
  assert.equal(href('run', 'r_1'), '#/run/r_1')
  assert.equal(href('quota'), '#/quota')
  assert.equal(projectHref('demo'), '#/project/demo')
  assert.equal(projectHref('demo', 'sessions', 'demo.chief-1'), '#/project/demo/sessions/demo.chief-1')
  assert.equal(routeProject({ view: 'agent', id: 'demo.chief-1' }), 'demo')
})
