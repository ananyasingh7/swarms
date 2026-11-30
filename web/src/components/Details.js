'use client'
// ABOUTME: Detail tabs: an agent (instructions, harness/model swap from the catalog, runs), a run
// ABOUTME: (exact command, prompt, instructions, every event), and a task (routing, merge actions).

import { useCallback, useEffect, useState } from 'react'
import { api } from '../lib/api.mjs'
import { programName, shortAgent } from '../lib/agents.mjs'
import { duration, money, relativeTime, targetLabel } from '../lib/format.mjs'
import { href, projectHref } from '../lib/route.mjs'
import { taskRouting } from '../lib/spec.mjs'
import { RouteOptions, routeBody } from './ProjectView'
import { HarnessIcon, LogLines, Pane, Status } from './ui'
import { useAction, useLiveEvents, useResource } from './useSwarm'

// Every event kind the control plane emits (the server's list, plus kinds it does not yet list).
const ALL_EVENT_KINDS = [
  'project_created', 'project_started', 'project_paused', 'project_stopped', 'project_done',
  'spec_updated', 'goal_changed', 'merge_mode', 'agent_added', 'task_created', 'task_assigned',
  'task_review', 'task_done', 'task_failed', 'task_requeued', 'task_cancelled', 'verdict',
  'merged', 'merge_failed', 'merge_deferred', 'needs_approval', 'reverted', 'handoff',
  'run_started', 'run_finished', 'waiting', 'all_exhausted', 'account_held', 'message',
  'human_request', 'checkpoint', 'text', 'thinking', 'tool_call', 'tool_result', 'error',
  'rate_limited', 'result', 'session', 'usage', 'quota', 'raw', 'stderr', 'run_failed',
  'quota_paused', 'quota_resumed', 'quota_probe', 'still_working', 'processes_stopped',
]
// The agent view's lifecycle hides these bulky kinds; the Sessions view shows them.
const AGENT_HIDDEN_KINDS = new Set(['raw', 'usage', 'session', 'text', 'thinking', 'tool_call', 'tool_result'])
const AGENT_LOG_KINDS = ALL_EVENT_KINDS.filter((kind) => !AGENT_HIDDEN_KINDS.has(kind)).join(',')

function Head({ icon, title, sub, actions }) {
  return (
    <div className="page-head">
      {icon}
      <h1>{title}</h1>
      {sub && <span className="sub">{sub}</span>}
      {actions && <span className="actions">{actions}</span>}
    </div>
  )
}

function SwapForm({ agent, reload }) {
  const harnesses = useResource('/harnesses')
  const catalog = (harnesses.data?.catalog || []).filter((entry) => entry.installed)
  const [choice, setChoice] = useState('')
  const [run, busy, error] = useAction(reload)
  const entry = catalog.find((item) => item.label === choice)
  return (
    <form className="row" onSubmit={(event) => {
      event.preventDefault()
      if (!entry) return
      run(() => api('/agents/swap', { method: 'POST', body: { agent_id: agent.id, harness: entry.harness, model: entry.model, provider: entry.provider, reason: 'swapped from dashboard' } }))
    }}>
      <select className="select grow" value={choice} onChange={(event) => setChoice(event.target.value)} aria-label="new harness and model">
        <option value="">Choose a model…</option>
        {[...new Set(catalog.map((item) => item.family))].map((family) => (
          <optgroup key={family} label={family}>
            {catalog.filter((item) => item.family === family).map((item) => <option key={item.label} value={item.label}>{item.note} · {item.tier}</option>)}
          </optgroup>
        ))}
      </select>
      <button type="submit" className="button" disabled={busy || !entry}>Swap</button>
      {error && <p className="error">{error}</p>}
    </form>
  )
}

export function AgentView({ agentId }) {
  const resource = useResource(`/agents/${encodeURIComponent(agentId)}`)
  const reload = resource.reload
  const onBoardChange = useCallback(() => reload(), [reload])
  const projectId = agentId.split('.')[0]
  const { events } = useLiveEvents({
    projectId,
    seedPath: `/events?agent_id=${encodeURIComponent(agentId)}&kinds=${AGENT_LOG_KINDS}&limit=200`,
    filter: (event) => event.agent_id === agentId && !AGENT_HIDDEN_KINDS.has(event.kind),
    onBoardChange,
  })
  const data = resource.data
  if (!data) return <p className="empty">{resource.error || 'loading…'}</p>
  const { agent, runs, latest_run: latest, handoffs } = data
  return (
    <div className="page">
      <Head icon={<HarnessIcon harness={agent.harness} size={18} />} title={shortAgent(agent.id)}
        sub={`${programName(agent.harness)} · ${targetLabel(agent)} · ${agent.account}${agent.swap_reason ? ` · swapped: ${agent.swap_reason}` : ''}`}
        actions={<a className="chip" href={projectHref(agent.project_id, 'sessions', agent.id)}>Open session</a>} />
      <div className="grid-board">
        <div className="stack">
          <Pane title="Instructions it runs with" sub="system prompt"><pre className="pre">{latest?.instructions || 'not run yet'}</pre></Pane>
          <Pane title="Lifecycle" style={{ maxHeight: 420 }}><LogLines events={events} /></Pane>
        </div>
        <div className="stack">
          <Pane title="Harness and model" sub={`now ${targetLabel(agent)}`}>
            <p className="hint" style={{ marginBottom: 8 }}>Takes effect on its next run. Session {agent.session_id ? `${agent.session_id.slice(0, 18)}… (${agent.session_target})` : 'none yet'}.</p>
            <SwapForm agent={agent} reload={reload} />
          </Pane>
          <Pane title="Handoffs">
            {handoffs.length === 0 && <p className="empty">none</p>}
            {handoffs.map((event) => (
              <p key={event.id} style={{ fontSize: 12.5 }}>{event.payload.from} → <span className="violet">{event.payload.to}</span> <span className="dim">{relativeTime(event.ts)} · {event.payload.reason}</span></p>
            ))}
          </Pane>
          <Pane title="Runs" bodyClass="flush">
            <table className="table">
              <tbody>
                {runs.map((run) => (
                  <tr key={run.id}>
                    <td><a className="link" href={href('run', run.id)}>{run.id}</a></td>
                    <td className="muted">{run.harness}:{run.model || 'default'}</td>
                    <td><Status value={run.status} /></td>
                    <td className="num">{duration(run.started_at, run.ended_at)}</td>
                    <td className="num">{money(run.cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Pane>
        </div>
      </div>
    </div>
  )
}

export function RunView({ runId, onProject }) {
  const resource = useResource(`/runs/${encodeURIComponent(runId)}`)
  const run = resource.data
  const reload = resource.reload
  const onBoardChange = useCallback(() => reload(), [reload])
  useEffect(() => { if (run && onProject) onProject(run.project_id) }, [run, onProject])
  const { events } = useLiveEvents({
    projectId: run?.project_id || null,
    enabled: Boolean(run),
    seedPath: `/events?run_id=${encodeURIComponent(runId)}&limit=2000`,
    limit: 2000,
    filter: (event) => event.run_id === runId,
    onBoardChange,
  })
  const [kill, busy, error] = useAction(reload)
  if (!run) return <p className="empty">{resource.error || 'loading…'}</p>
  return (
    <div className="page">
      <Head icon={<HarnessIcon harness={run.harness} size={18} />} title={run.id}
        sub={`${run.kind} · ${run.harness}:${run.model || 'default'} · ${run.account} · ${run.status}${run.exit_reason ? ` (${run.exit_reason})` : ''} · ${duration(run.started_at, run.ended_at)} · ${money(run.cost_usd)}`}
        actions={<>
          {run.status === 'running' && <button type="button" className="chip danger" disabled={busy} onClick={() => kill(() => api(`/runs/${run.id}/kill`, { method: 'POST' }))}>Kill</button>}
          <a className="chip" href={projectHref(run.project_id, 'sessions', run.agent_id)}>{shortAgent(run.agent_id)}</a>
          {run.task_id && <a className="chip" href={href('task', run.task_id)}>Task</a>}
        </>} />
      {error && <p className="error">{error}</p>}
      <div className="grid-board">
        <Pane title="Behind the scenes" sub={`${events.length} events`}><LogLines events={events} /></Pane>
        <div className="stack">
          <Pane title="Command"><pre className="pre">{(run.argv || []).join(' ')}</pre></Pane>
          <Pane title="Prompt"><pre className="pre">{run.prompt}</pre></Pane>
          <Pane title="Instructions"><pre className="pre">{run.instructions}</pre></Pane>
        </div>
      </div>
    </div>
  )
}

function AssignTask({ task, reload }) {
  const board = useResource(`/projects/${encodeURIComponent(task.project_id)}`)
  const [who, setWho] = useState('')
  const [run, busy, error] = useAction(reload)
  const agents = board.data?.agents || []
  return (
    <form className="row" onSubmit={(event) => {
      event.preventDefault()
      if (!who) return
      run(() => api(`/tasks/${task.id}/assign`, { method: 'POST', body: { ...routeBody(who), why: 'routed by you' } }))
    }}>
      <span className="dim">Route to</span>
      <select className="select" value={who} onChange={(event) => setWho(event.target.value)} aria-label="route task to">
        <option value="">Choose…</option>
        <RouteOptions agents={agents} allowChief={false} />
      </select>
      <button type="submit" className="button" disabled={busy || !who}>Assign</button>
      {error && <p className="error">{error}</p>}
    </form>
  )
}

export function TaskView({ taskId, onProject }) {
  const resource = useResource(`/tasks/${encodeURIComponent(taskId)}`, { refreshMs: 5000 })
  const [act, busy, error] = useAction(resource.reload)
  const task = resource.data
  useEffect(() => { if (task && onProject) onProject(task.project_id) }, [task, onProject])
  if (!task) return <p className="empty">{resource.error || 'loading…'}</p>
  const action = (name) => act(() => api(`/tasks/${task.id}/${name}`, { method: 'POST' }))
  return (
    <div className="page">
      <Head title={task.title} sub={`${task.id} · ${taskRouting(task)}${task.mode === 'research' ? ' · research' : ''} · ${task.status} · turn ${task.turns} · by ${task.created_by}`}
        actions={<>
          <button type="button" className="chip" disabled={busy || !['approved', 'review'].includes(task.status)} onClick={() => action('approve')}>Approve &amp; merge</button>
          <button type="button" className="chip" disabled={busy || !['failed', 'cancelled', 'approved'].includes(task.status)} onClick={() => action('retry')}>Retry</button>
          <button type="button" className="chip" disabled={busy || ['done', 'cancelled'].includes(task.status)} onClick={() => action('cancel')}>Cancel</button>
          <button type="button" className="chip" disabled={busy || !task.merge_sha} onClick={() => action('revert')}>Revert merge</button>
        </>} />
      {error && <p className="error">{error}</p>}
      <div className="grid-board">
        <div className="stack">
          {task.why && <Pane title={`Why this ${task.assignee ? 'agent' : 'tier'}`}><p>{task.why}</p></Pane>}
          {task.status === 'ready' && <Pane title="Routing"><AssignTask task={task} reload={resource.reload} /></Pane>}
          <Pane title="Description"><pre className="pre">{task.description || '—'}</pre></Pane>
          {task.summary && <Pane title="Summary"><pre className="pre">{task.summary}</pre></Pane>}
          {task.review_notes && <Pane title="Review notes"><pre className="pre">{task.review_notes}</pre></Pane>}
          <Pane title="Checkpoints" sub={`${task.checkpoints.length}`}>
            {task.checkpoints.length === 0 && <p className="empty">none</p>}
            {task.checkpoints.slice().reverse().map((checkpoint) => (
              <div key={checkpoint.id} style={{ marginBottom: 12 }}>
                <p className="violet" style={{ fontSize: 12 }}>{checkpoint.source} · {relativeTime(checkpoint.created_at)} {checkpoint.git_sha && `· ${checkpoint.git_sha.slice(0, 8)}`}</p>
                <pre className="pre">{checkpoint.summary_md}</pre>
              </div>
            ))}
          </Pane>
        </div>
        <div className="stack">
          <Pane title="Git" sub={task.branch || 'no branch yet'}>
            {task.merge_sha ? <p className="up">merged {task.merge_sha.slice(0, 10)}</p> : <p className="dim">not merged</p>}
            {task.review_of && <p>reviews <a className="link" href={href('task', task.review_of)}>{task.review_of}</a></p>}
            {task.assignee && <p>agent <a className="link" href={projectHref(task.project_id, 'sessions', task.assignee)}>{shortAgent(task.assignee)}</a></p>}
          </Pane>
          <Pane title="Runs" bodyClass="flush">
            <table className="table">
              <tbody>
                {task.runs.map((run) => (
                  <tr key={run.id}>
                    <td><a className="link" href={href('run', run.id)}>{shortAgent(run.agent_id)}</a></td>
                    <td className="muted">{run.harness}</td>
                    <td><Status value={run.status} /></td>
                    <td className="num">{duration(run.started_at, run.ended_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Pane>
        </div>
      </div>
    </div>
  )
}
