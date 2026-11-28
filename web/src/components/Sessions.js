'use client'
// ABOUTME: The Sessions tab: every agent's chat session (chief included, idle ones too) tiled like
// ABOUTME: Herdr panes, or one agent full size. Transcripts load once, then follow the live stream.

import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../lib/api.mjs'
import { agentRole, agentStatus, mergeTranscript, programName, sessionColumns, shortAgent, toolSummary, transcriptItems } from '../lib/agents.mjs'
import { clockTime, duration, money } from '../lib/format.mjs'
import { href, projectHref } from '../lib/route.mjs'
import { HarnessIcon, Icon, Prose, StatusMark } from './ui'
import { useResource } from './useSwarm'

const PROMPT_LINES = 8

function Prompt({ text }) {
  const [open, setOpen] = useState(false)
  const lines = String(text || '').split('\n')
  const long = lines.length > PROMPT_LINES
  return (
    <div className="t-prompt">
      {open || !long ? text : lines.slice(0, PROMPT_LINES).join('\n')}
      {long && <button type="button" className="more" onClick={() => setOpen(!open)}>{open ? 'show less' : `show all ${lines.length} lines`}</button>}
    </div>
  )
}

function Item({ item }) {
  const p = item.payload || {}
  switch (item.kind) {
    case 'text': return <p className="t-text"><Prose text={p.text} /></p>
    case 'thinking': return <p className="t-think">{String(p.text || '').slice(0, 280)}{String(p.text || '').length > 280 ? '…' : ''}</p>
    case 'tool_call':
      return (
        <div className="t-tool">
          <span className="name">{item.name || 'tool'}</span> <span className="arg">{toolSummary(item.input)}</span>
          {item.output != null && <span className={`t-out ${item.isError ? 'err' : ''}`}>{String(item.output).slice(0, 600)}</span>}
        </div>
      )
    case 'tool_result': return <span className={`t-out ${item.isError ? 'err' : ''}`}>{String(item.output || '').slice(0, 600)}</span>
    case 'error': return <p className="t-error">✗ {p.message}</p>
    case 'rate_limited': return <p className="t-error">⚠ rate limited: {p.message}</p>
    case 'checkpoint': return <p className="t-note">◆ checkpoint: {p.summary}</p>
    case 'result': return null
    case 'run_finished': return null
    default: return null
  }
}

function RunBlock({ run, tasks }) {
  const items = useMemo(() => transcriptItems(run.events), [run.events])
  const task = run.task_id ? tasks[run.task_id] : null
  const running = run.status === 'running' && !run.ended_at
  const finished = run.events.find((e) => e.kind === 'run_finished')
  const ok = (finished?.payload?.status || run.status) === 'succeeded'
  return (
    <>
      <div className="t-run">
        <span>{clockTime(run.started_at)} · {run.kind === 'chief' ? 'chief turn' : run.kind === 'verify' ? 'review' : 'work'}{task ? <> · <a className="link" href={href('task', task.id)}>{task.title.slice(0, 60)}</a></> : null} · {run.harness}:{run.model || 'default'}</span>
      </div>
      <Prompt text={run.prompt} />
      {items.map((item) => <Item key={item.id} item={item} />)}
      {running
        ? <p className="t-live"><Icon name="spinner" size={11} spin /> working… {duration(run.started_at)}</p>
        : <p className={`t-end ${ok ? 'ok' : 'bad'}`}>{ok ? 'Done' : (finished?.payload?.status || run.status)} in {duration(run.started_at, run.ended_at)}{run.cost_usd ? ` · ${money(run.cost_usd)}` : ''}{!ok && (finished?.payload?.reason || run.exit_reason) ? ` · ${finished?.payload?.reason || run.exit_reason}` : ''} · <a className="link" href={href('run', run.id)}>{run.id}</a></p>}
    </>
  )
}

function SessionPane({ agent, board, events, focused }) {
  const transcript = useResource(`/agents/${encodeURIComponent(agent.id)}/transcript?runs=${focused ? 15 : 6}`)
  const [draft, setDraft] = useState('')
  const [sendError, setSendError] = useState(null)
  const bodyRef = useRef(null)
  const stick = useRef(true)
  const status = agentStatus(agent, board.active_runs)
  const tasks = useMemo(() => Object.fromEntries(board.tasks.map((task) => [task.id, task])), [board.tasks])
  const { runs, unknownRuns } = useMemo(
    () => mergeTranscript(transcript.data?.runs || [], events, agent.id, transcript.data?.last_event_id || 0),
    [transcript.data, events, agent.id],
  )
  const reload = transcript.reload
  const unknownKey = unknownRuns.join(',')
  // Only once the transcript is in: before that, every history event looks like an unknown run.
  const loaded = Boolean(transcript.data)
  useEffect(() => { if (loaded && unknownKey) reload() }, [loaded, unknownKey, reload])
  const pending = (transcript.data?.messages || []).filter((m) => !m.delivered_at)
  const lastCount = runs.reduce((n, run) => n + run.events.length, runs.length)
  useEffect(() => {
    const body = bodyRef.current
    if (body && stick.current) body.scrollTop = body.scrollHeight
  }, [lastCount, transcript.data])
  const chief = agent.kind === 'chief'

  async function send(event) {
    event.preventDefault()
    if (!draft.trim()) return
    setSendError(null)
    try {
      await api(`/projects/${board.id}/messages`, { method: 'POST', body: { to: agent.id, body: draft } })
      setDraft('')
      reload()
    } catch (error) {
      setSendError(error.message)
    }
  }

  return (
    <section className={`pane session ${focused ? 'focus' : ''}`}>
      <header className="pane-head">
        <HarnessIcon harness={agent.harness} />
        <span className="title">{programName(agent.harness)}</span>
        <span className={`role role-${agentRole(agent).label}`}>{agentRole(agent).label}</span>
        <span className="sub">{shortAgent(agent.id)} · {agent.model || 'default'}{agent.swap_reason ? ' · swapped' : ''}</span>
        <span className="actions">
          <StatusMark status={status} />
          <a className="icon-button" href={href('agent', agent.id)} title="Agent details and swap"><Icon name="settings" size={13} /></a>
          {focused
            ? <a className="icon-button" href={projectHref(board.id, 'sessions')} title="Back to all sessions"><Icon name="x" size={13} /></a>
            : <a className="icon-button" href={projectHref(board.id, 'sessions', agent.id)} title="Open this session"><Icon name="panel-left" size={13} /></a>}
        </span>
      </header>
      <div className="pane-body flush" ref={bodyRef} onScroll={(event) => {
        const el = event.currentTarget
        stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60
      }}>
        <div className="transcript">
          <div className="t-banner">
            <div><span className="dim">&gt;_ </span><span className="prog">{programName(agent.harness)}</span> <span className="dim">({agent.harness}:{agent.model || 'default'})</span></div>
            <div className="path">{chief ? 'chief of staff' : `${agent.tier || agent.role} teammate · ${agentRole(agent).last ? 'last worked as' : 'role:'} ${agentRole(agent).label}`} · {board.repo}</div>
          </div>
          {transcript.error && <p className="t-error">{transcript.error}</p>}
          {!transcript.data && !transcript.error && <p className="dim">loading…</p>}
          {transcript.data && runs.length === 0 && <p className="dim">{chief ? 'The chief has not run yet.' : 'Idle: the chief has not given this agent any work yet.'}</p>}
          {runs.map((run) => <RunBlock key={run.id} run={run} tasks={tasks} />)}
          {pending.map((m) => <p key={m.id} className="t-msg">✉ queued for {chief ? 'its next tick' : 'its next turn'} · from {m.from_agent ? shortAgent(m.from_agent) : 'you'}: {m.body}</p>)}
        </div>
      </div>
      <form className="pane-foot" onSubmit={send}>
        <label className="t-input"><span>›</span>
          <input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder={`Message ${shortAgent(agent.id)}${chief ? ' (wakes it now)' : ' (read on its next turn)'}`} aria-label={`message ${agent.id}`} />
        </label>
        <div className="t-hint"><span className="perm">▸▸ bypass permissions on</span><span>· {agent.account}</span></div>
        {sendError && <p className="error">{sendError}</p>}
      </form>
    </section>
  )
}

export default function Sessions({ board, events, focus }) {
  const agents = board.agents.filter((agent) => agent.status !== 'stopped')
  const shown = focus ? agents.filter((agent) => agent.id === focus) : agents
  if (focus && !shown.length) return <p className="empty">No agent {focus} in {board.id}.</p>
  const columns = sessionColumns(shown.length)
  const rows = Math.ceil(shown.length / columns)
  return (
    <div className={`sessions ${rows > 2 ? 'scroll' : ''}`}
      style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))`, gridAutoRows: rows > 2 ? '460px' : `minmax(320px, 1fr)` }}>
      {shown.map((agent) => <SessionPane key={agent.id} agent={agent} board={board} events={events} focused={Boolean(focus)} />)}
    </div>
  )
}
