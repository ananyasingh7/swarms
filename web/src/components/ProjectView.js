'use client'
// ABOUTME: A project's Board tab: tasks, team, activity on the left; a roomy goal editor and a chat
// ABOUTME: with the chief on the right, then quota and handoffs. Also the tab bar's project controls.

import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/api.mjs'
import { agentRole, agentStatus, roleTally, shortAgent } from '../lib/agents.mjs'
import { duration, relativeTime } from '../lib/format.mjs'
import { href, projectHref } from '../lib/route.mjs'
import { isUnassigned, taskRouting } from '../lib/spec.mjs'
import { HarnessIcon, Icon, LogLines, Pane, Prose, StatusMark } from './ui'
import { useAction } from './useSwarm'

export function ProjectControls({ project, reload }) {
  const [run, busy, error] = useAction(reload)
  const [armed, setArmed] = useState(false)
  const act = (action) => run(() => api(`/projects/${project.id}/${action}`, { method: 'POST' }))
  const gate = project.merge_mode === 'human_gate'
  const remove = () => run(async () => {
    await api(`/projects/${project.id}`, { method: 'DELETE' })
    window.location.hash = '#/'
  })
  if (armed) {
    return (
      <>
        <span className="down" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>stops every agent; your repo stays</span>
        <button type="button" className="chip danger" disabled={busy} onClick={remove}>Delete project</button>
        <button type="button" className="chip" disabled={busy} onClick={() => setArmed(false)}>Keep</button>
      </>
    )
  }
  return (
    <>
      {error && <span className="error">{error}</span>}
      <span className="chip" title="project status"><StatusMark status={project.status === 'running' ? 'working' : project.status === 'done' ? 'done' : 'idle'} />{project.status}</span>
      {project.status !== 'running'
        ? <button type="button" className="chip" disabled={busy} onClick={() => act('start')}>Start</button>
        : <button type="button" className="chip" disabled={busy} onClick={() => act('pause')}>Pause</button>}
      <button type="button" className="chip" disabled={busy || project.status === 'stopped'} onClick={() => act('stop')}>Stop</button>
      <button type="button" className="chip" aria-pressed={!gate} disabled={busy} title="Kill switch: off means a human approves every merge"
        onClick={() => run(() => api(`/projects/${project.id}/merge-mode`, { method: 'PUT', body: { mode: gate ? 'auto' : 'human_gate' } }))}>
        {gate ? 'Merge: ask me' : 'Merge: auto'}
      </button>
      <a className="chip" href={href('new', project.id)}>Config</a>
      <button type="button" className="chip danger" disabled={busy} onClick={() => setArmed(true)}>Delete</button>
    </>
  )
}

// Six columns fit the pane: review, approval and merging are one "In review" stage.
const COLUMNS = [['unassigned', 'Unassigned'], ['ready', 'Ready'], ['running', 'Running'], ['review', 'In review'], ['done', 'Done'], ['failed', 'Failed']]
const STAGE = { review: 'review', approved: 'review', merging: 'review', cancelled: 'failed' }

function inColumn(task, column) {
  if (column === 'unassigned') return isUnassigned(task)
  if (column === 'ready') return task.status === 'ready' && !isUnassigned(task)
  return (STAGE[task.status] || task.status) === column
}

function Tasks({ board, reload }) {
  return (
    <Pane title="Tasks" sub={`${board.tasks.length} total`} className="tasks-pane">
      <div className="kanban">
        {COLUMNS.map(([status, label]) => {
          const items = board.tasks.filter((task) => inColumn(task, status))
          return (
            <div key={status} className="column">
              <h4>{label}{items.length > 0 && <span>{items.length}</span>}</h4>
              {items.slice(-40).map((task) => (
                <a key={task.id} href={href('task', task.id)} className={`card ${task.review_of ? 'review' : ''}`} title={task.why || ''}>
                  <span>{task.title}</span>
                  <small>{task.status === 'approved' ? 'needs your merge · ' : task.status === 'merging' ? 'merging · ' : task.status === 'cancelled' ? 'cancelled · ' : ''}{taskRouting(task)}{task.mode === 'research' ? ' · research' : ''}{task.turns ? ` · turn ${task.turns}` : ''}</small>
                </a>
              ))}
            </div>
          )
        })}
      </div>
      <NewTask board={board} reload={reload} />
    </Pane>
  )
}

const TIERS = ['frontier', 'strong', 'standard', 'cheap']

// Who a task goes to, as one select value: '', agent:<id>, tier:<t>, role:<r>.
export function RouteOptions({ agents, allowChief }) {
  const team = agents.filter((agent) => agent.kind !== 'chief' && agent.status !== 'stopped')
  const isTeam = team.some((agent) => agent.kind === 'member')
  const roles = [...new Set(team.map((agent) => agent.role))]
  return (
    <>
      {allowChief && isTeam && <option value="">Let the chief decide</option>}
      {isTeam && TIERS.map((tier) => <option key={tier} value={`tier:${tier}`}>Any {tier}</option>)}
      {!isTeam && roles.map((role) => <option key={role} value={`role:${role}`}>{role}</option>)}
      {team.map((agent) => <option key={agent.id} value={`agent:${agent.id}`}>{shortAgent(agent.id)}{agent.tier ? ` · ${agent.tier}` : ''}</option>)}
    </>
  )
}

export function routeBody(value) {
  const [kind, ...rest] = value.split(':')
  const target = rest.join(':')
  return kind === 'agent' ? { agent: target } : kind === 'tier' ? { tier: target } : kind === 'role' ? { role: target } : {}
}

function NewTask({ board, reload }) {
  const [title, setTitle] = useState('')
  const isTeam = board.agents.some((agent) => agent.kind === 'member')
  const firstRole = board.agents.find((agent) => agent.kind !== 'chief')?.role
  const [who, setWho] = useState(isTeam ? '' : `role:${firstRole}`)
  const [run, busy, error] = useAction(reload)
  return (
    <form className="row" style={{ marginTop: 10 }} onSubmit={(event) => {
      event.preventDefault()
      if (!title.trim()) return
      run(async () => { await api(`/projects/${board.id}/tasks`, { method: 'POST', body: { title, ...routeBody(who) } }); setTitle('') })
    }}>
      <input className="input grow" value={title} onChange={(event) => setTitle(event.target.value)} placeholder="Add a task yourself" aria-label="task title" />
      <select className="select" value={who} onChange={(event) => setWho(event.target.value)} aria-label="who does it">
        <RouteOptions agents={board.agents} allowChief />
      </select>
      <button type="submit" className="button" disabled={busy}>Add</button>
      {error && <p className="error">{error}</p>}
    </form>
  )
}

function Team({ board }) {
  const taskById = Object.fromEntries(board.tasks.map((task) => [task.id, task]))
  return (
    <Pane title="Team" sub="the chief gives each teammate a role per task: engineer, reviewer, or researcher" bodyClass="flush">
      <table className="table">
        <thead><tr><th>agent</th><th>role</th><th>model</th><th>tier</th><th>doing</th><th>track record</th><th /></tr></thead>
        <tbody>
          {board.agents.filter((agent) => agent.status !== 'stopped').map((agent) => {
            const run = board.active_runs.find((r) => r.agent_id === agent.id)
            const task = run?.task_id ? taskById[run.task_id] : null
            const role = agentRole(agent)
            return (
              <tr key={agent.id}>
                <td><a className="row" style={{ gap: 7, flexWrap: 'nowrap' }} href={projectHref(board.id, 'sessions', agent.id)}><HarnessIcon harness={agent.harness} /><span>{shortAgent(agent.id)}</span></a></td>
                <td><span className={`role role-${role.label}`}>{role.label}</span>{role.last && <span className="dim"> (last)</span>}</td>
                <td className="muted" title={agent.swap_reason || ''}>{agent.harness}:{agent.model || 'default'}{agent.swap_reason && <span className="violet"> ⇄</span>}</td>
                <td className="dim">{agent.kind === 'chief' ? '—' : agent.tier}</td>
                <td className="ellipsis">{run ? <a className="link" href={href('run', run.id)}>{task ? task.title.slice(0, 48) : run.kind} · {duration(run.started_at)}</a> : <span className="dim">—</span>}</td>
                <td className="dim">{roleTally(agent) || '—'}</td>
                <td><StatusMark status={agentStatus(agent, board.active_runs)} /></td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </Pane>
  )
}

function Goal({ board, reload }) {
  const [editing, setEditing] = useState(false)
  const [goal, setGoal] = useState(board.goal || '')
  const [run, busy, error] = useAction(reload)
  return (
    <Pane title="Goal" sub="what done looks like" actions={!editing && <button type="button" className="chip" onClick={() => { setGoal(board.goal || ''); setEditing(true) }}><Icon name="square-pen" size={12} />Change</button>}>
      {!editing && <p className="goal-text">{board.goal}</p>}
      {editing && (
        <form onSubmit={(event) => {
          event.preventDefault()
          run(async () => { await api(`/projects/${board.id}/goal`, { method: 'PUT', body: { goal } }); setEditing(false) })
        }}>
          <textarea className="textarea" style={{ minHeight: 200, fontSize: 14 }} value={goal} onChange={(event) => setGoal(event.target.value)} aria-label="project goal" autoFocus />
          <div className="row" style={{ marginTop: 8 }}>
            <button type="submit" className="button primary" disabled={busy || !goal.trim()}>Save and tell the chief</button>
            <button type="button" className="button" disabled={busy} onClick={() => setEditing(false)}>Cancel</button>
          </div>
          <p className="hint" style={{ marginTop: 6 }}>The chief is woken to re-plan: it cancels tasks that no longer fit and adds new ones.</p>
        </form>
      )}
      {error && <p className="error">{error}</p>}
    </Pane>
  )
}

function ChiefChat({ board, events, reload }) {
  const [to, setTo] = useState('chief')
  const [body, setBody] = useState('')
  const [run, busy, error] = useAction(reload)
  const logRef = useRef(null)
  const chiefId = `${board.id}.chief-1`
  // The thread: your messages, messages agents send each other, and what the chief says back.
  const said = events.filter((e) => e.agent_id === chiefId && e.kind === 'text').slice(-12)
  const thread = [
    ...board.messages.map((m) => ({ key: `m${m.id}`, at: m.created_at, who: m.from_agent ? shortAgent(m.from_agent) : 'you', to: m.to_agent === 'user' ? 'you' : shortAgent(m.to_agent), body: m.body, mine: !m.from_agent })),
    ...said.map((e) => ({ key: `e${e.id}`, at: e.ts, who: 'chief-1', to: null, body: e.payload.text, mine: false })),
  ].sort((a, b) => new Date(a.at) - new Date(b.at)).slice(-40)
  useEffect(() => { if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight }, [thread.length])
  const send = () => {
    if (!body.trim()) return
    run(async () => { await api(`/projects/${board.id}/messages`, { method: 'POST', body: { to, body } }); setBody('') })
  }
  return (
    <section className="pane chat">
      <header className="pane-head"><HarnessIcon harness={board.agents.find((a) => a.kind === 'chief')?.harness} /><span className="title">Chief of staff</span><span className="sub">messages wake it right away</span>
        <span className="actions"><a className="chip" href={projectHref(board.id, 'sessions', chiefId)}>Open session</a></span></header>
      <div className="chat-log" ref={logRef}>
        {thread.length === 0 && <p className="empty">Tell the chief what you want: new work, priorities, a change of plan.</p>}
        {thread.map((item) => (
          <div key={item.key} className={`bubble ${item.mine ? 'mine' : ''}`}>
            <span className="who">{item.who}{item.to ? ` → ${item.to}` : ''} · {relativeTime(item.at)}</span>
            <Prose text={item.body} />
          </div>
        ))}
      </div>
      <form className="composer" onSubmit={(event) => { event.preventDefault(); send() }}>
        <textarea className="textarea" value={body} onChange={(event) => setBody(event.target.value)}
          onKeyDown={(event) => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); send() } }}
          placeholder="Message the chief… (⌘↵ to send)" aria-label="message" />
        <div className="row">
          <select className="select" value={to} onChange={(event) => setTo(event.target.value)} aria-label="recipient">
            <option value="chief">To: chief</option>
            {board.agents.filter((a) => a.kind !== 'chief' && a.status !== 'stopped').map((a) => <option key={a.id} value={a.id}>To: {shortAgent(a.id)}</option>)}
          </select>
          <span className="hint">workers read it on their next turn</span>
          <button type="submit" className="button primary" style={{ marginLeft: 'auto' }} disabled={busy || !body.trim()}>Send</button>
        </div>
        {error && <p className="error">{error}</p>}
      </form>
    </section>
  )
}

export default function ProjectBoard({ board, events, reload }) {
  const handoffs = events.filter((event) => event.kind === 'handoff').slice(-8).reverse()
  const activity = events.filter((event) => !['quota', 'text', 'thinking', 'tool_result', 'tool_call'].includes(event.kind)).slice(-200)
  return (
    <div className="grid-board">
      <div className="stack">
        <Tasks board={board} reload={reload} />
        <Team board={board} />
        <Pane title="Activity" sub="lifecycle events · full agent output lives in Sessions" style={{ maxHeight: 420 }}><LogLines events={activity} showAgent /></Pane>
      </div>
      <div className="stack">
        <Goal key={board.goal} board={board} reload={reload} />
        <ChiefChat board={board} events={events} reload={reload} />
        <Pane title="Handoffs">
          {handoffs.length === 0 && <p className="empty">none yet</p>}
          {handoffs.map((event) => (
            <p key={event.id} style={{ fontSize: 12.5, marginBottom: 4 }}><span>{shortAgent(event.agent_id)}</span> {event.payload.from} → <span className="violet">{event.payload.to}</span> <span className="dim">{relativeTime(event.ts)} · {event.payload.reason}</span></p>
          ))}
        </Pane>
      </div>
    </div>
  )
}
