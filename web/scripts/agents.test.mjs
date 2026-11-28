// ABOUTME: Tests for the shell's agent helpers: status, avatars, grid sizing, transcript merging.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { agentStatus, avatarColor, avatarLetter, harnessIcon, leftClass, mergeTranscript, programName, sessionColumns, toolSummary, transcriptItems } from '../src/lib/agents.mjs'

test('names, icons and avatars', () => {
  assert.equal(programName('claude'), 'Claude Code')
  assert.equal(programName('grok'), 'Grok')
  assert.equal(harnessIcon('codex'), '/icons/codex.svg')
  assert.equal(harnessIcon('fake'), '/icons/agent.svg')
  assert.equal(avatarColor('wc-lite'), avatarColor('wc-lite'))
  assert.equal(avatarLetter('maze'), 'M')
})

test('agent status and grid', () => {
  assert.equal(agentStatus({ id: 'a', status: 'idle' }, [{ agent_id: 'a' }]), 'working')
  assert.equal(agentStatus({ id: 'a', status: 'idle' }, []), 'idle')
  assert.equal(agentStatus({ id: 'a', status: 'stopped' }, []), 'stopped')
  assert.deepEqual([1, 2, 4, 5, 9, 10].map(sessionColumns), [1, 2, 2, 3, 3, 4])
})

test('live events merge into the loaded transcript', () => {
  const runs = [{ id: 'r1', status: 'running', events: [{ id: 1, kind: 'text', agent_id: 'x', run_id: 'r1' }] }]
  const live = [
    { id: 1, kind: 'text', agent_id: 'x', run_id: 'r1' },
    { id: 2, kind: 'text', agent_id: 'x', run_id: 'r1' },
    { id: 3, kind: 'run_finished', agent_id: 'x', run_id: 'r1', payload: { status: 'succeeded' } },
    { id: 4, kind: 'text', agent_id: 'other', run_id: 'r9' },
    { id: 5, kind: 'quota', agent_id: 'x', run_id: 'r1' },
    { id: 6, kind: 'run_started', agent_id: 'x', run_id: 'r2' },
  ]
  const { runs: merged, unknownRuns } = mergeTranscript(runs, live, 'x')
  assert.deepEqual(merged[0].events.map((e) => e.id), [1, 2, 3])
  assert.equal(merged[0].status, 'succeeded')
  assert.deepEqual(unknownRuns, ['r2'])
  // history older than the transcript load never triggers a refetch
  const old = mergeTranscript(runs, [{ id: 0, kind: 'text', agent_id: 'x', run_id: 'r0' }], 'x', 1)
  assert.deepEqual(old.unknownRuns, [])
})

test('tool calls pair with their results', () => {
  const items = transcriptItems([
    { id: 1, kind: 'run_started', payload: {} },
    { id: 2, kind: 'tool_call', payload: { id: 'c1', name: 'Bash', input: '{"command":"ls -la"}' } },
    { id: 3, kind: 'tool_result', payload: { id: 'c1', output: 'a\nb' } },
    { id: 4, kind: 'text', payload: { text: 'done' } },
  ])
  assert.deepEqual(items.map((i) => i.kind), ['tool_call', 'text'])
  assert.equal(items[0].output, 'a\nb')
  assert.equal(toolSummary(items[0].input), 'ls -la')
  assert.equal(toolSummary({ file_path: '/x/y.py' }), '/x/y.py')
})

test('quota bar colours by what is left', () => {
  assert.equal(leftClass(85), '')
  assert.equal(leftClass(30), 'mid')
  assert.equal(leftClass(5), 'low')
})

test('roles show what an agent is doing, did, or is fixed to', async () => {
  const { agentRole, roleTally } = await import('../src/lib/agents.mjs')
  assert.equal(agentRole({ kind: 'chief' }).label, 'chief')
  assert.deepEqual(agentRole({ kind: 'member', roles: { now: 'reviewer', counts: {} } }), { label: 'reviewer', active: true })
  assert.equal(agentRole({ kind: 'worker', fixed_role: 'engineer', roles: { counts: {} } }).label, 'engineer')
  assert.deepEqual(agentRole({ kind: 'member', roles: { last: 'engineer', counts: {} } }), { label: 'engineer', active: false, last: true })
  assert.equal(agentRole({ kind: 'member', roles: { counts: {} } }).label, 'unassigned')
  assert.equal(roleTally({ roles: { counts: { engineer: 3, reviewer: 2, chief: 9 } } }), 'built 3 · reviewed 2')
})
