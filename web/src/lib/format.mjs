// ABOUTME: Pure display helpers shared by every view: times, targets, status colours, and
// ABOUTME: one-line summaries of control-plane events. Unit-tested in scripts/format.test.mjs.

export function relativeTime(iso, now = Date.now()) {
  if (!iso) return '—'
  const seconds = Math.round((now - new Date(iso).getTime()) / 1000)
  const future = seconds < 0
  const s = Math.abs(seconds)
  const text = s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`
  return future ? `in ${text}` : `${text} ago`
}

export function clockTime(iso) {
  if (!iso) return ''
  const date = new Date(iso)
  return date.toTimeString().slice(0, 8)
}

export function duration(startIso, endIso, now = Date.now()) {
  if (!startIso) return '—'
  const end = endIso ? new Date(endIso).getTime() : now
  const seconds = Math.max(0, Math.round((end - new Date(startIso).getTime()) / 1000))
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, '0')}s`
  return `${Math.floor(seconds / 3600)}h${String(Math.floor((seconds % 3600) / 60)).padStart(2, '0')}m`
}

export function targetLabel(row) {
  if (!row) return ''
  const label = `${row.harness}:${row.model || 'default'}`
  return row.provider ? `${label} (${row.provider})` : label
}

export function money(value) {
  const amount = Number(value || 0)
  return amount < 0.01 && amount > 0 ? '<$0.01' : `$${amount.toFixed(2)}`
}

const GOOD = new Set(['succeeded', 'done', 'healthy', 'running', 'allowed', 'merged', 'approve'])
const BAD = new Set(['failed', 'exhausted', 'rate_limited', 'stalled', 'killed', 'timeout', 'blocked', 'cancelled', 'error', 'stopped'])

/** The colour class for a status word (green good, red bad, amber in between). */
export function statusClass(status) {
  if (GOOD.has(status)) return 'market-up'
  if (BAD.has(status)) return 'market-down'
  if (!status || status === 'idle' || status === 'paused') return 'market-dim'
  return 'market-neutral'
}

/** Gauge marker position: quota used, clamped to 0-100. */
export function gaugePosition(usedPct) {
  if (usedPct === null || usedPct === undefined || Number.isNaN(Number(usedPct))) return null
  return Math.min(100, Math.max(0, Number(usedPct)))
}

function clip(text, limit = 220) {
  const value = String(text ?? '').replace(/\s+/g, ' ').trim()
  return value.length > limit ? `${value.slice(0, limit)}…` : value
}

const shortId = (id) => (id && id.includes('.') ? id.split('.').slice(1).join('.') : id || 'you')

/** Where a task was routed: an agent, a tier, a role, or the chief's queue. */
function routed(p) {
  if (p.agent) return shortId(p.agent)
  if (p.tier) return `any ${p.tier}`
  return p.role || 'unassigned'
}

/** One terminal line for an event: [kind tag, text, colour class]. */
export function describeEvent(event) {
  const p = event.payload || {}
  switch (event.kind) {
    case 'text': return ['say', clip(p.text, 400), '']
    case 'thinking': return ['think', clip(p.text), 'market-dim']
    case 'tool_call': return ['tool', `${p.name || 'tool'} ${clip(p.input, 300)}`, 'market-neutral']
    case 'tool_result': return ['out', clip(p.output), p.is_error ? 'market-down' : 'market-dim']
    case 'quota': return ['quota', p.quota ? `${p.quota.account} ${p.quota.window} ${p.quota.used_pct ?? '?'}%` : '', 'market-dim']
    case 'rate_limited': return ['limit', clip(p.message), 'market-down']
    case 'error': return ['error', clip(p.message, 400), 'market-down']
    case 'stderr': return ['stderr', clip(p.line), 'market-dim']
    case 'raw': return ['raw', clip(p.line), 'market-dim']
    case 'session': return ['session', p.session_id || '', 'market-dim']
    case 'usage': return ['usage', p.cost_usd != null ? money(p.cost_usd) : '', 'market-dim']
    case 'result': return ['result', p.success ? 'success' : 'failed', p.success ? 'market-up' : 'market-down']
    case 'run_started': return ['start', `${p.harness}:${p.model || 'default'} on ${p.account}${p.resumed ? ' (resumed)' : ''}`, 'market-up']
    case 'run_finished': return ['end', `${p.status}: ${p.reason || ''}`, statusClass(p.status)]
    case 'handoff': return ['handoff', `${p.from} → ${p.to} · ${clip(p.reason, 160)}`, 'market-violet']
    case 'task_created': return ['task', `${p.title} → ${routed(p)} (by ${shortId(p.by)})`, '']
    case 'task_assigned': return ['assign', `→ ${routed(p)}${p.why ? ` · ${clip(p.why, 120)}` : ''} (by ${shortId(p.by)})`, '']
    case 'task_review': return ['review', clip(p.summary), 'market-neutral']
    case 'task_done': return ['done', clip(p.summary), 'market-up']
    case 'task_failed': return ['failed', clip(p.reason), 'market-down']
    case 'task_requeued': return ['requeue', clip(p.reason), 'market-neutral']
    case 'verdict': return ['verdict', `${p.approve ? 'approve' : 'reject'} · ${clip(p.notes)}`, p.approve ? 'market-up' : 'market-down']
    case 'merged': return ['merged', `${(p.sha || '').slice(0, 10)} ${clip(p.notes, 80)}`, 'market-up']
    case 'merge_failed': return ['merge', clip(p.reason), 'market-down']
    case 'checkpoint': return ['ckpt', clip(p.summary), 'market-violet']
    case 'message': return ['msg', `${p.from || 'you'}: ${clip(p.body)}`, 'market-violet']
    case 'waiting': return ['wait', clip(p.reason), 'market-neutral']
    case 'all_exhausted': return ['empty', clip(p.reason), 'market-down']
    case 'needs_approval': return ['gate', clip(p.reason || p.summary), 'market-neutral']
    case 'human_request': return ['human', clip(p.body), 'market-violet']
    case 'account_held': return ['hold', `${p.account}: ${clip(p.reason)}`, 'market-down']
    case 'still_working': return ['busy', clip(p.reason), 'market-dim']
    case 'processes_stopped': return ['cleanup', `stopped ${p.count} leftover process${p.count === 1 ? '' : 'es'} (${p.reason})`, 'market-neutral']
    case 'quota_paused': return ['paused', 'Claude, Codex and Antigravity are all at their 5-hour limits: no new work until all three reset', 'market-down']
    case 'quota_resumed': return ['resumed', `all three are back after ${p.paused_minutes} min; work resumes`, 'market-up']
    case 'quota_probe': return ['probe', `${p.account}: ${p.detail}`, p.ok ? 'market-up' : 'market-dim']
    default: return [event.kind.replace(/_/g, ' '), clip(JSON.stringify(p), 200), 'market-dim']
  }
}

/** Events that change what the board shows (so the board should refetch). */
export const BOARD_KINDS = new Set([
  'run_started', 'run_finished', 'handoff', 'task_created', 'task_review', 'task_done',
  'task_failed', 'task_requeued', 'verdict', 'merged', 'merge_failed', 'project_started',
  'project_paused', 'project_stopped', 'project_done', 'agent_added', 'spec_updated',
  'needs_approval', 'task_cancelled', 'reverted', 'merge_mode', 'message', 'quota',
  'account_held', 'waiting', 'all_exhausted',
])

export const TASK_COLUMNS = [
  ['ready', 'ready'],
  ['running', 'running'],
  ['review', 'in review'],
  ['approved', 'needs merge'],
  ['merging', 'merging'],
  ['done', 'done'],
  ['failed', 'failed'],
]
