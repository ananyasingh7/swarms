'use client'
// ABOUTME: Top-level pages: Overview (the spaces at a glance), Quota (what is left per provider,
// ABOUTME: raw windows, holds), Logs (every project's event stream), and the raw swarm.yaml editor.

import { useEffect, useState } from 'react'
import { api } from '../lib/api.mjs'
import { relativeTime } from '../lib/format.mjs'
import { href, projectHref } from '../lib/route.mjs'
import { Avatar, Icon, LogLines, Pane, QuotaSummary, StatusMark } from './ui'
import { useAction, useLiveEvents, useResource } from './useSwarm'

export function Overview({ projects, quota }) {
  const working = projects.reduce((sum, project) => sum + project.active_runs, 0)
  return (
    <div className="welcome">
      <h1>{working ? 'The swarm is working.' : 'The swarm is resting.'}</h1>
      <p className="lede">{projects.length} space{projects.length === 1 ? '' : 's'} · {working} agent{working === 1 ? '' : 's'} working right now</p>
      {projects.map((project) => {
        const counts = project.task_counts || {}
        return (
          <a key={project.id} href={projectHref(project.id)} className="pane space-card">
            <Avatar name={project.id} />
            <span style={{ minWidth: 0 }}>
              <span style={{ fontWeight: 600 }}>{project.id}</span>
              <span className="goal">{project.goal}</span>
            </span>
            <span className="row" style={{ justifyContent: 'flex-end', gap: 10 }}>
              <span className="dim" style={{ fontSize: 12 }}>{counts.done || 0} done · {(counts.ready || 0) + (counts.running || 0) + (counts.review || 0)} open</span>
              <StatusMark status={project.active_runs ? 'working' : project.status === 'done' ? 'done' : 'idle'} />
            </span>
          </a>
        )
      })}
      {projects.length === 0 && <a className="pane space-card" href={href('new')}><Icon name="plus" size={18} /><span>Start your first space</span><span /></a>}
      <Pane title="Quota" sub="left in each window"><QuotaSummary quota={quota} /></Pane>
    </div>
  )
}

export function QuotaPage() {
  const quota = useResource('/quota', { refreshMs: 15000 })
  const [act, busy, error] = useAction(quota.reload)
  const [account, setAccount] = useState('anthropic')
  const [minutes, setMinutes] = useState('60')
  const data = quota.data
  return (
    <div className="page">
      <div className="page-head">
        <h1>Quota</h1>
        <span className="sub">from Claude rate-limit events, Codex session rollouts, the OpenRouter balance, and limit errors</span>
        <span className="actions"><button type="button" className="chip" disabled={busy} onClick={() => act(() => api('/quota/poll', { method: 'POST' }))}>Poll now</button></span>
      </div>
      <div className="grid-board">
        <div className="stack">
          <Pane title="Windows" sub="raw samples" bodyClass="flush">
            <table className="table">
              <thead><tr><th>account</th><th>window</th><th className="num">used</th><th>status</th><th>resets</th><th>updated</th><th>source</th></tr></thead>
              <tbody>
                {(data?.windows || []).map((row) => (
                  <tr key={`${row.account}-${row.window_name}`}>
                    <td>{row.account}</td><td className="muted">{row.window_name}</td>
                    <td className="num">{row.used_pct == null ? '—' : `${row.used_pct.toFixed(1)}%`}</td>
                    <td className={row.status === 'allowed' ? 'up' : 'down'}>{row.status}</td>
                    <td className="muted">{relativeTime(row.resets_at)}</td>
                    <td className="dim">{relativeTime(row.updated_at)}</td>
                    <td className="dim">{row.source}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Pane>
          <Pane title="Accounts" sub="health the failover policy sees" bodyClass="flush">
            <table className="table">
              <thead><tr><th>account</th><th>health</th><th className="num">spent today</th><th>why</th></tr></thead>
              <tbody>
                {Object.entries(data?.accounts || {}).map(([name, health]) => (
                  <tr key={name}>
                    <td>{name}</td>
                    <td className={health.status === 'healthy' ? 'up' : health.status === 'throttled' ? 'warn' : 'down'}>{health.status}</td>
                    <td className="num">${health.spent_today.toFixed(2)}</td>
                    <td className="dim wrap">{health.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Pane>
        </div>
        <div className="stack">
          <Pane title="Left" sub="like the providers' own usage pages"><QuotaSummary quota={data} /></Pane>
          <Pane title="Manual hold" sub="bench an account so work fails over away from it">
            <form className="row" onSubmit={(event) => {
              event.preventDefault()
              act(() => api('/quota/holds', { method: 'POST', body: { account, minutes: Number(minutes), reason: 'manual hold from dashboard' } }))
            }}>
              <input className="input grow" value={account} onChange={(event) => setAccount(event.target.value)} aria-label="account" />
              <input className="input" value={minutes} onChange={(event) => setMinutes(event.target.value)} aria-label="minutes" style={{ width: '8ch' }} />
              <button type="submit" className="button" disabled={busy}>Hold</button>
            </form>
            {(data?.holds || []).map((hold) => (
              <p key={hold.account} className="row" style={{ marginTop: 8 }}>{hold.account} until {relativeTime(hold.until_at)} <button type="button" className="chip" onClick={() => act(() => api(`/quota/holds/${hold.account}`, { method: 'DELETE' }))}>Release</button></p>
            ))}
            {error && <p className="error">{error}</p>}
          </Pane>
        </div>
      </div>
    </div>
  )
}

const LOG_FILTERS = {
  lifecycle: new Set(['run_started', 'run_finished', 'handoff', 'task_created', 'task_assigned', 'task_review', 'task_done', 'task_failed', 'task_requeued', 'verdict', 'merged', 'merge_failed', 'needs_approval', 'waiting', 'all_exhausted', 'account_held', 'project_started', 'project_done', 'goal_changed', 'quota_paused', 'quota_resumed', 'quota_probe']),
  agents: new Set(['text', 'tool_call', 'tool_result', 'thinking', 'checkpoint', 'message']),
  problems: new Set(['error', 'rate_limited', 'stderr', 'merge_failed', 'task_failed', 'all_exhausted', 'account_held']),
  everything: null,
}

export function LogsPage() {
  const [mode, setMode] = useState('lifecycle')
  const allowed = LOG_FILTERS[mode]
  // Seed only the kinds this mode shows, so the server does not send bulky output to discard.
  const seedPath = `/events?limit=600${allowed ? `&kinds=${[...allowed].join(',')}` : ''}`
  const { events, live } = useLiveEvents({ seedPath, limit: 1500 })
  const shown = allowed ? events.filter((event) => allowed.has(event.kind)) : events
  return (
    <div className="page" style={{ height: '100%' }}>
      <div className="page-head">
        <h1>Logs</h1>
        <span className="sub">every space, as it happens · {live ? 'live' : 'reconnecting'} · {shown.length} lines</span>
        <span className="actions">
          {Object.keys(LOG_FILTERS).map((name) => (
            <button key={name} type="button" className="chip" aria-pressed={mode === name} onClick={() => setMode(name)}>{name}</button>
          ))}
        </span>
      </div>
      <Pane title="Event stream" style={{ flex: 1 }}><LogLines events={shown} showAgent /></Pane>
    </div>
  )
}

const EXAMPLE = `project: my-app
repo: ~/my-app            # created with an initial commit if missing
goal: "Describe what done looks like."

chief: claude:claude-opus-5-5   # plans and assigns work; never writes code

team:                     # the chief picks who does each task, cheapest tier first
  - codex:gpt-6.2-sol                              # tier from the catalog: strong
  - {harness: grok, model: grok-4.7-build-fast, count: 2}
  - {harness: pi, model: "~z-ai/glm-flash-latest", provider: openrouter, tier: cheap}

policy:
  quota_threshold_pct: 90   # switch harness before a provider runs out
  max_concurrent: 4
  merge: auto               # or human_gate
  checks: []                # e.g. ["cargo test", "npm run build"]
  daily_budget_usd: {openrouter: 5}
`

export function SpecEditor({ projectId, initialYaml, onBack }) {
  const existing = useResource(projectId ? `/projects/${encodeURIComponent(projectId)}/spec` : null)
  const [yaml, setYaml] = useState(initialYaml || EXAMPLE)
  const [run, busy, error] = useAction(null)
  useEffect(() => {
    if (existing.data?.spec_yaml) setYaml(existing.data.spec_yaml)
  }, [existing.data])
  const editing = Boolean(projectId)
  return (
    <div className="page" style={{ height: '100%' }}>
      <div className="page-head">
        <h1>{editing ? `${projectId} · swarm.yaml` : 'New space · swarm.yaml'}</h1>
        <span className="sub">every agent runs headless with full permissions in its own git worktree</span>
        <span className="actions">
          {onBack && <button type="button" className="chip" onClick={onBack}>Back to form</button>}
          {editing && <a className="chip" href={projectHref(projectId)}>Cancel</a>}
          <button type="button" className="chip primary" disabled={busy} onClick={() => run(async () => {
            if (editing) {
              await api(`/projects/${projectId}/spec`, { method: 'PUT', body: { yaml } })
              window.location.hash = projectHref(projectId)
            } else {
              const project = await api('/projects', { method: 'POST', body: { yaml } })
              window.location.hash = projectHref(project.id)
            }
          })}>{editing ? 'Save' : 'Create'}</button>
        </span>
      </div>
      {error && <p className="error">{error}</p>}
      <Pane title="swarm.yaml" style={{ flex: 1 }} bodyClass="flush">
        <textarea className="textarea mono" style={{ height: '100%', minHeight: '60vh', border: 0, borderRadius: 0, background: 'transparent', padding: '14px 16px' }} value={yaml} onChange={(event) => setYaml(event.target.value)} spellCheck={false} aria-label="swarm.yaml" />
      </Pane>
    </div>
  )
}
