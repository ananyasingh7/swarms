'use client'
// ABOUTME: Performance reviews: scorecards per agent and per model (success rate, speed, cost,
// ABOUTME: merges, rejections) and the internal audit trail of every user, agent, and screen action.

import { useState } from 'react'
import { api } from '../lib/api.mjs'
import { programName, shortAgent } from '../lib/agents.mjs'
import { clockTime, money, relativeTime } from '../lib/format.mjs'
import { href } from '../lib/route.mjs'
import { HarnessIcon, Pane } from './ui'
import { useResource } from './useSwarm'

// Success is over finished runs; a run still going has no outcome yet.
const pct = (n, d) => (d > 0 ? `${Math.round((100 * n) / d)}%` : '—')
const secs = (s) => (s == null ? '—' : s < 90 ? `${Math.round(s)}s` : `${Math.round(s / 60)}m`)
const KINDS = ['all', 'user', 'agent', 'screen']

function AuditTrail({ projectId }) {
  const [kind, setKind] = useState('all')
  const [older, setOlder] = useState([])
  const query = new URLSearchParams({ limit: '200' })
  if (projectId) query.set('project_id', projectId)
  if (kind !== 'all') query.set('actor_kind', kind)
  const recent = useResource(`/audit?${query}`, { refreshMs: 10000 })
  const rows = [...(recent.data || []), ...older]
  async function loadOlder() {
    const last = rows.at(-1)
    if (!last) return
    const more = new URLSearchParams(query)
    more.set('before_id', String(last.id))
    setOlder([...older, ...(await api(`/audit?${more}`))])
  }
  return (
    <Pane title="Audit trail" sub="every user action, agent swarmctl call, and screen view"
      actions={KINDS.map((name) => <button key={name} type="button" className="chip" aria-pressed={kind === name} onClick={() => { setKind(name); setOlder([]) }}>{name}</button>)}
      bodyClass="flush">
      <table className="table">
        <thead><tr><th>time</th><th>who</th><th>kind</th><th>action</th><th>target</th><th className="num">status</th><th className="num">ms</th></tr></thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.id} title={new Date(row.ts).toLocaleString()}>
              <td className="dim">{clockTime(row.ts)} <span className="dim">· {relativeTime(row.ts)}</span></td>
              <td>{row.actor_kind === 'agent' ? <a className="link" href={href('agent', row.actor)}>{shortAgent(row.actor)}</a> : row.actor}</td>
              <td className="muted">{row.actor_kind}</td>
              <td>{row.action}</td>
              <td className="dim wrap" style={{ maxWidth: 360 }}>{row.target}</td>
              <td className={`num ${row.status >= 400 ? 'down' : 'dim'}`}>{row.status ?? ''}</td>
              <td className="num dim">{row.duration_ms ?? ''}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && <p className="empty" style={{ padding: 12 }}>nothing recorded yet</p>}
      {rows.length >= 200 && <div style={{ padding: 10 }}><button type="button" className="chip" onClick={loadOlder}>Load older</button></div>}
    </Pane>
  )
}

export default function PerformancePage({ projects }) {
  const [projectId, setProjectId] = useState('')
  const data = useResource(`/performance${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`, { refreshMs: 30000 })
  const agents = data.data?.agents || []
  const models = data.data?.models || []
  const actions = data.data?.actions_by_actor || {}
  return (
    <div className="page">
      <div className="page-head">
        <h1>Performance</h1>
        <span className="sub">scorecards for reviewing agents and models; actions are counted from the audit trail</span>
        <span className="actions">
          <select className="select" value={projectId} onChange={(event) => setProjectId(event.target.value)} aria-label="project">
            <option value="">All spaces</option>
            {projects.map((project) => <option key={project.id} value={project.id}>{project.id}</option>)}
          </select>
        </span>
      </div>
      <Pane title="Agents" sub="runs, outcomes, reviews and cost" bodyClass="flush">
        <table className="table">
          <thead><tr><th>agent</th><th>space</th><th>now on</th><th className="num">runs</th><th className="num">success</th><th className="num">avg run</th><th className="num">tasks done</th><th className="num">merged</th><th className="num">reviews</th><th className="num">rejected</th><th className="num">actions</th><th className="num">cost</th></tr></thead>
          <tbody>
            {agents.map((row) => (
              <tr key={row.agent_id}>
                <td><a className="row" style={{ gap: 7, flexWrap: 'nowrap' }} href={href('agent', row.agent_id)}><HarnessIcon harness={row.harness} />{shortAgent(row.agent_id)}</a></td>
                <td className="dim">{row.project_id}</td>
                <td className="muted">{row.harness}:{row.model || 'default'}</td>
                <td className="num">{row.runs}</td>
                <td className={`num ${row.failed > row.succeeded ? 'down' : ''}`}>{pct(row.succeeded, row.runs - row.running)}</td>
                <td className="num">{secs(row.avg_seconds)}</td>
                <td className="num">{row.tasks_done}</td>
                <td className="num">{row.merged}</td>
                <td className="num">{row.reviews_done}</td>
                <td className={`num ${row.rejected ? 'warn' : ''}`} title={`${row.approved} approved`}>{row.rejected}</td>
                <td className="num">{actions[row.agent_id] || 0}</td>
                <td className="num">{money(row.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!agents.length && <p className="empty" style={{ padding: 12 }}>{data.error || 'no runs yet'}</p>}
      </Pane>
      <Pane title="Models" sub="every run, grouped by harness and model" bodyClass="flush">
        <table className="table">
          <thead><tr><th>model</th><th className="num">runs</th><th className="num">success</th><th className="num">failed</th><th className="num">avg run</th><th className="num">cost</th></tr></thead>
          <tbody>
            {models.map((row) => (
              <tr key={`${row.harness}:${row.model}`}>
                <td><span className="row" style={{ gap: 7, flexWrap: 'nowrap' }}><HarnessIcon harness={row.harness} />{programName(row.harness)} · {row.model}</span></td>
                <td className="num">{row.runs}</td>
                <td className="num">{pct(row.succeeded, row.runs - row.running)}</td>
                <td className={`num ${row.failed ? 'down' : ''}`}>{row.failed}</td>
                <td className="num">{secs(row.avg_seconds)}</td>
                <td className="num">{money(row.cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Pane>
      <AuditTrail projectId={projectId} />
    </div>
  )
}
