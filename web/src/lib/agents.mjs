// ABOUTME: Pure helpers for the Herdr-style shell: harness program names, space avatar colours,
// ABOUTME: agent status, session grid sizing, and turning runs + live events into a transcript.

const PROGRAMS = { claude: 'Claude Code', codex: 'Codex', grok: 'Grok', agy: 'Antigravity', hermes: 'Hermes', opencode: 'OpenCode', pi: 'pi', fake: 'Fake' }

export function programName(harness) {
  return PROGRAMS[harness] || harness || 'agent'
}

export function harnessIcon(harness) {
  return PROGRAMS[harness] && harness !== 'fake' ? `/icons/${harness}.svg` : '/icons/agent.svg'
}

// Herdr's space avatar colours (spaces/main.js MARK), picked stably from the name.
const MARKS = ['#22a99a', '#e3814f', '#5b8def', '#8b7cf6', '#3fae6a', '#d9649a']

export function avatarColor(name) {
  let hash = 0
  for (const character of String(name || '')) hash = (hash * 31 + character.codePointAt(0)) >>> 0
  return MARKS[hash % MARKS.length]
}

export function avatarLetter(name) {
  return ([...String(name || '?')][0] || '?').toUpperCase()
}

export function shortAgent(agentId) {
  return agentId ? agentId.split('.').slice(1).join('.') : ''
}

/** working (a run is live), idle, or stopped (removed from the team). */
export function agentStatus(agent, activeRuns = []) {
  if (agent.status === 'stopped') return 'stopped'
  if (activeRuns.some((run) => run.agent_id === agent.id) || agent.status === 'running') return 'working'
  return 'idle'
}

/** Columns for N session panes: 1, 2, 2x2, 3x2, 3x3, then 4 wide. */
export function sessionColumns(count) {
  if (count <= 1) return 1
  if (count <= 4) return 2
  if (count <= 9) return 3
  return 4
}

export const TRANSCRIPT_KINDS = new Set(['run_started', 'text', 'thinking', 'tool_call', 'tool_result', 'error', 'rate_limited', 'checkpoint', 'result', 'run_finished'])

/**
 * Merge a loaded transcript with live events (same shape, from SSE). Live events for runs not
 * loaded yet are reported in `unknownRuns` so the caller can refetch to get their prompts.
 */
export function mergeTranscript(runs, liveEvents, agentId, sinceId = 0) {
  const byRun = new Map(runs.map((run) => [run.id, { ...run, events: [...run.events] }]))
  const seen = new Set(runs.flatMap((run) => run.events.map((event) => event.id)))
  const unknownRuns = new Set()
  for (const event of liveEvents) {
    // Events up to sinceId were already in the database when the transcript loaded: either
    // included above or from older runs outside the window. Only newer ones are live news.
    if (event.id <= sinceId || event.agent_id !== agentId || !TRANSCRIPT_KINDS.has(event.kind) || seen.has(event.id)) continue
    const run = byRun.get(event.run_id)
    if (!run) { unknownRuns.add(event.run_id); continue }
    run.events.push(event)
    seen.add(event.id)
    if (event.kind === 'run_finished') {
      run.status = event.payload?.status || run.status
      run.ended_at = run.ended_at || event.ts
    }
    if (event.kind === 'result' && event.payload?.cost_usd != null) run.cost_usd = event.payload.cost_usd
  }
  return { runs: [...byRun.values()], unknownRuns: [...unknownRuns].filter(Boolean) }
}

/** Pair each tool call with its result so a transcript reads like Claude Code's. */
export function transcriptItems(events) {
  const items = []
  const callIndex = new Map()
  for (const event of events) {
    const p = event.payload || {}
    if (event.kind === 'tool_result') {
      const at = callIndex.get(p.id)
      if (at !== undefined) { items[at] = { ...items[at], output: p.output, isError: p.is_error }; continue }
      items.push({ kind: 'tool_result', id: event.id, output: p.output, isError: p.is_error })
      continue
    }
    if (event.kind === 'tool_call') {
      callIndex.set(p.id, items.length)
      items.push({ kind: 'tool_call', id: event.id, name: p.name, input: p.input })
      continue
    }
    if (event.kind === 'run_started') continue
    items.push({ kind: event.kind, id: event.id, payload: p, ts: event.ts })
  }
  return items
}

export function toolSummary(input) {
  if (input == null) return ''
  let value = input
  if (typeof value === 'string') {
    try { value = JSON.parse(value) } catch { return value.replace(/\s+/g, ' ').slice(0, 160) }
  }
  if (typeof value === 'object') {
    const first = value.command || value.cmd || value.file_path || value.path || value.pattern || value.query || value.url || Object.values(value)[0]
    return String(Array.isArray(first) ? first.join(' ') : first ?? '').replace(/\s+/g, ' ').slice(0, 160)
  }
  return String(value).slice(0, 160)
}

/** Window bar colour by what is left: plenty, getting low, nearly out. */
export function leftClass(leftPct) {
  if (leftPct == null) return ''
  if (leftPct <= 10) return 'low'
  if (leftPct <= 35) return 'mid'
  return ''
}

const ROLE_VERBS = { engineer: 'built', reviewer: 'reviewed', researcher: 'researched', chief: 'planned' }

/**
 * The role to show for an agent: what it is doing now, else its fixed role (role-based
 * projects), else what it did last. Team members switch roles per task.
 */
export function agentRole(agent) {
  const roles = agent.roles || {}
  if (agent.kind === 'chief') return { label: 'chief', active: true }
  if (roles.now) return { label: roles.now, active: true }
  if (agent.fixed_role) return { label: agent.fixed_role, active: false }
  if (roles.last) return { label: roles.last, active: false, last: true }
  return { label: 'unassigned', active: false }
}

/** "built 3 · reviewed 2" from the role tally. */
export function roleTally(agent) {
  const counts = agent.roles?.counts || {}
  return Object.entries(counts)
    .filter(([role]) => role !== 'chief')
    .map(([role, n]) => `${ROLE_VERBS[role] || role} ${n}`)
    .join(' · ')
}
