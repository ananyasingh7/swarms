'use client'
// ABOUTME: The dashboard shell, laid out like Herdr: a sidebar of Spaces (projects) and the selected
// ABOUTME: project's Agents, a tab bar (Board / Sessions / open detail), the work area, a status bar.

import { useCallback, useEffect, useState } from 'react'
import { AgentView, RunView, TaskView } from '../components/Details'
import NewProject from '../components/NewProject'
import { LogsPage, Overview, QuotaPage, SpecEditor } from '../components/Pages'
import PerformancePage from '../components/Performance'
import SystemPage from '../components/System'
import ProjectBoard, { ProjectControls } from '../components/ProjectView'
import Sessions from '../components/Sessions'
import { Avatar, HarnessIcon, Icon, StatusMark } from '../components/ui'
import { useLiveEvents, useResource } from '../components/useSwarm'
import { agentRole, agentStatus, shortAgent } from '../lib/agents.mjs'
import { duration, money, relativeTime } from '../lib/format.mjs'
import { api } from '../lib/api.mjs'
import { href, parseRoute, projectHref, routeProject } from '../lib/route.mjs'

const short = (iso) => (iso ? relativeTime(iso).replace(' ago', '') : '')

function SpaceRow({ project, current }) {
  const working = project.active_runs
  return (
    <a className="side-row" href={projectHref(project.id)} aria-current={current ? 'page' : undefined}>
      <Avatar name={project.id} />
      <span className="name">{project.id}</span>
      <span className="more" />
      {working > 0 && <span className="when" style={{ color: 'var(--working)' }}>{working}</span>}
      {working > 0 ? <StatusMark status="working" /> : <span className="when">{project.status === 'running' ? '' : project.status}</span>}
    </a>
  )
}

function AgentRow({ agent, board, route }) {
  const status = agentStatus(agent, board.active_runs)
  const run = board.active_runs.find((r) => r.agent_id === agent.id)
  const last = board.recent_runs.find((r) => r.agent_id === agent.id)
  const when = run ? duration(run.started_at) : short(last?.ended_at || last?.started_at)
  const model = agent.model || 'default'
  const role = agentRole(agent)
  return (
    <a className={`side-row ${status === 'idle' ? 'idle' : ''}`} href={projectHref(board.id, 'sessions', agent.id)}
      aria-current={route.agent === agent.id || route.id === agent.id ? 'page' : undefined} title={`${agent.id} · ${agent.harness}:${model} · ${role.last ? 'last worked as' : 'role'} ${role.label}`}>
      <HarnessIcon harness={agent.harness} />
      <span className="name">{shortAgent(agent.id)}</span>
      <span className="more">· <span className={role.active ? 'role-now' : ''}>{role.label}</span>{agent.kind === 'chief' ? '' : ` · ${model}`}</span>
      {when && <span className="when">{when}</span>}
      <StatusMark status={status} />
    </a>
  )
}

function AgentsList({ board, route, loading }) {
  if (!board) return <p className="side-empty">{loading ? 'Loading agents…' : 'Pick a space to see its agents.'}</p>
  const agents = board.agents.filter((agent) => agent.status !== 'stopped')
  const working = agents.filter((agent) => agentStatus(agent, board.active_runs) === 'working')
  const idle = agents.filter((agent) => !working.includes(agent))
  return (
    <>
      {working.length > 0 && <div className="group-head working">Working {working.length}</div>}
      {working.map((agent) => <AgentRow key={agent.id} agent={agent} board={board} route={route} />)}
      {idle.length > 0 && <div className="group-head">Idle {idle.length}</div>}
      {idle.map((agent) => <AgentRow key={agent.id} agent={agent} board={board} route={route} />)}
    </>
  )
}

const PAUSE_NAMES = { anthropic: 'Claude', openai: 'Codex', 'antigravity-gemini': 'Antigravity' }

function QuotaStatus({ quota }) {
  if (quota?.paused) {
    const waiting = Object.entries(quota.paused.back || {}).filter(([, ok]) => !ok).map(([a]) => PAUSE_NAMES[a] || a)
    return <span className="item right down" title="New work starts again once all three 5-hour windows reset; each is checked every 2 minutes">⏸ Quota pause: waiting for {waiting.join(', ') || 'Claude, Codex, Antigravity'} to reset</span>
  }
  const remaining = quota?.remaining || {}
  const parts = []
  for (const [account, name] of [['anthropic', 'Claude'], ['openai', 'Codex'], ['xai', 'Grok']]) {
    const windows = remaining[account]?.windows || []
    if (windows.length) parts.push(`${name} ${windows.map((w) => `${Math.round(w.left_pct)}%`).join(' / ')}`)
  }
  if (remaining.openrouter?.balance_usd != null) parts.push(`OpenRouter $${remaining.openrouter.balance_usd.toFixed(2)}`)
  return <span className="item right" title="left in each window (5h / weekly)">{parts.join(' · ') || 'no quota readings yet'}</span>
}

export default function Home() {
  const [route, setRoute] = useState({ view: 'overview', id: null })
  const [lastProject, setLastProject] = useState(null)
  const projects = useResource('/projects', { refreshMs: 10000 })
  const quota = useResource('/quota', { refreshMs: 30000 })
  const projectList = projects.data || []

  useEffect(() => {
    function onHash() { setRoute(parseRoute(window.location.hash)) }
    onHash()
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])

  // Every screen shown goes to the audit trail (for performance reviews).
  const screen = typeof window === 'undefined' ? '' : window.location.hash || '#/'
  useEffect(() => {
    const timer = setTimeout(() => {
      api('/audit/view', { method: 'POST', body: { screen, project_id: routeProject(route) || null } }).catch(() => {})
    }, 300)
    return () => clearTimeout(timer)
  }, [screen, route])

  const fromRoute = routeProject(route)
  useEffect(() => { if (fromRoute) setLastProject(fromRoute) }, [fromRoute])
  const inProjectView = ['project', 'agent', 'run', 'task'].includes(route.view) || (route.view === 'new' && route.id)
  const projectId = inProjectView ? (fromRoute || lastProject) : null
  const known = projectList.some((project) => project.id === projectId)

  const board = useResource(projectId && known ? `/projects/${encodeURIComponent(projectId)}` : null, { refreshMs: 8000, cached: true, pauseWhileLive: true })
  const boardReload = board.reload
  const projectsReload = projects.reload
  const reloadAll = useCallback(() => { boardReload(); projectsReload() }, [boardReload, projectsReload])
  const { events, live } = useLiveEvents({
    projectId,
    enabled: Boolean(projectId && known),
    // Tool output and thinking are bulky and only shown in Sessions, which loads transcripts.
    seedPath: projectId && known ? `/events?project_id=${encodeURIComponent(projectId)}&limit=300&exclude=tool_call,tool_result,thinking,quota,raw,stderr,usage,session` : null,
    filter: (event) => !['raw', 'session', 'usage', 'stderr'].includes(event.kind),
    onBoardChange: reloadAll,
    limit: 3000,
  })
  const data = board.data && board.data.id === projectId ? board.data : null
  const working = data ? data.agents.filter((a) => agentStatus(a, data.active_runs) === 'working').length : 0
  const teamSize = data ? data.agents.filter((a) => a.status !== 'stopped').length : 0
  const spent = data ? data.recent_runs.reduce((sum, run) => sum + (run.cost_usd || 0), 0) : 0
  const detail = ['agent', 'run', 'task'].includes(route.view) ? route : null

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">S</span>
          <span className="brand-name">Swarm</span>
          <a className="icon-button" href="#/" title="Overview"><Icon name="monitor" size={15} /></a>
          <a className="icon-button" href={href('new')} title="New project"><Icon name="square-pen" size={15} /></a>
        </div>
        <section className="side-section spaces">
          <div className="side-head"><span>Spaces</span><a className="icon-button" href={href('new')} title="New space"><Icon name="plus" /></a></div>
          <nav className="side-list" aria-label="Spaces">
            {projectList.map((project) => <SpaceRow key={project.id} project={project} current={project.id === projectId} />)}
            {!projectList.length && <a className="side-row idle" href={href('new')}><Icon name="plus" size={12} /><span className="name">New space</span></a>}
          </nav>
        </section>
        <section className="side-section agents">
          <div className="side-head"><span>Agents</span>{data && <a className="icon-button" href={projectHref(data.id, 'sessions')} title="All sessions"><Icon name="layers" /></a>}</div>
          <nav className="side-list" aria-label="Agents"><AgentsList board={data} route={route} loading={Boolean(projectId && known)} /></nav>
        </section>
        <nav className="side-foot" aria-label="Pages">
          <a className="foot-row" href={href('quota')} aria-current={route.view === 'quota' ? 'page' : undefined}><Icon name="server" />Quota</a>
          <a className="foot-row" href={href('logs')} aria-current={route.view === 'logs' ? 'page' : undefined}><Icon name="files" />Logs</a>
          <a className="foot-row" href={href('performance')} aria-current={route.view === 'performance' ? 'page' : undefined}><Icon name="circle-check" />Performance</a>
          <a className="foot-row" href={href('system')} aria-current={route.view === 'system' ? 'page' : undefined}><Icon name="settings" />System access</a>
        </nav>
      </aside>

      <div className="work">
        <div className="tabbar">
          {projectId && known ? (
            // The project's tabs stay put while its board loads, so switching never blanks them.
            <>
              <span className="tab-title">{projectId}</span>
              <a className="tab" href={projectHref(projectId)} aria-current={route.view === 'project' && route.tab === 'board' ? 'page' : undefined}><Icon name="layers" size={13} />Board</a>
              <a className="tab" href={projectHref(projectId, 'sessions')} aria-current={route.view === 'project' && route.tab === 'sessions' ? 'page' : undefined}>
                <Icon name="terminal" size={13} />Sessions {data && <span className="count">{teamSize}</span>}
              </a>
              {detail && <span className="tab" aria-current="page">{detail.view} {detail.view === 'agent' ? shortAgent(detail.id) : detail.id}<a href={projectHref(projectId)} title="Close"><Icon name="x" size={11} /></a></span>}
              {route.view === 'new' && <span className="tab" aria-current="page">swarm.yaml</span>}
              <span className="spacer" />
              {data && <ProjectControls project={data} reload={reloadAll} />}
            </>
          ) : (
            <span className="tab" aria-current="page">{({ overview: 'Overview', quota: 'Quota', logs: 'Logs', new: 'New project', performance: 'Performance', system: 'System access' })[route.view] || route.view}</span>
          )}
        </div>

        <main className="work-body">
          {route.view === 'overview' && <Overview projects={projectList} quota={quota.data} />}
          {route.view === 'project' && route.id && !known && projects.data && <p className="empty">No project “{route.id}”.</p>}
          {route.view === 'project' && known && !data && <p className="empty">Loading {route.id}…</p>}
          {route.view === 'project' && data && route.tab === 'board' && <ProjectBoard board={data} events={events} reload={reloadAll} />}
          {route.view === 'project' && data && route.tab === 'sessions' && <Sessions board={data} events={events} focus={route.agent} />}
          {route.view === 'agent' && route.id && <AgentView key={route.id} agentId={route.id} />}
          {route.view === 'run' && route.id && <RunView key={route.id} runId={route.id} onProject={setLastProject} />}
          {route.view === 'task' && route.id && <TaskView key={route.id} taskId={route.id} onProject={setLastProject} />}
          {route.view === 'quota' && <QuotaPage />}
          {route.view === 'logs' && <LogsPage />}
          {route.view === 'performance' && <PerformancePage projects={projectList} />}
          {route.view === 'system' && <SystemPage />}
          {route.view === 'new' && route.id && <SpecEditor key={route.id} projectId={route.id} />}
          {route.view === 'new' && !route.id && <NewProject />}
        </main>

        <footer className="statusbar">
          {data ? (
            <>
              <span className="item"><span className={`dot ${working ? 'live' : ''}`} />{working} of {teamSize} agents working</span>
              <span className="item"><Icon name="git-branch" size={13} />{data.base_branch}</span>
              <span className="item" style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis' }}><Icon name="folder" size={13} />{data.repo}</span>
              <span className="item">{money(spent)} recent spend</span>
              <span className="item"><span className={`dot ${live ? 'live' : ''}`} />{live ? 'live' : 'reconnecting'}</span>
            </>
          ) : (
            <span className="item">{projectList.length} spaces · {projectList.reduce((sum, p) => sum + p.active_runs, 0)} agents working</span>
          )}
          <QuotaStatus quota={quota.data} />
        </footer>
      </div>
    </div>
  )
}
