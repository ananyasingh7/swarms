// ABOUTME: Hash routing: #/project/<id>[/sessions[/<agentId>]], #/agent/<id>, #/run/<id>,
// ABOUTME: #/task/<id>, #/quota, #/logs, #/performance, #/new[/<id>]. Unit-tested.

const VIEWS = new Set(['overview', 'project', 'agent', 'run', 'task', 'quota', 'logs', 'new', 'performance', 'system'])

export function parseRoute(hash) {
  const parts = String(hash || '').replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent)
  const view = VIEWS.has(parts[0]) ? parts[0] : 'overview'
  if (view === 'project') {
    const tab = parts[2] === 'sessions' ? 'sessions' : 'board'
    return { view, id: parts[1] || null, tab, agent: tab === 'sessions' ? parts[3] || null : null }
  }
  return { view, id: parts.slice(1).join('/') || null }
}

export function href(view, id) {
  return id ? `#/${view}/${encodeURIComponent(id)}` : `#/${view}`
}

export function projectHref(projectId, tab = 'board', agentId = null) {
  const base = `#/project/${encodeURIComponent(projectId)}`
  if (tab !== 'sessions') return base
  return agentId ? `${base}/sessions/${encodeURIComponent(agentId)}` : `${base}/sessions`
}

/** The project a route belongs to (agents, runs and tasks carry it in their id). */
export function routeProject(route, runsProject = null) {
  if (route.view === 'project') return route.id
  if (route.view === 'agent') return route.id?.split('.')[0] || null
  if (route.view === 'new') return route.id
  return runsProject
}
