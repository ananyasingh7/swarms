// ABOUTME: Turns the click-to-configure project form into swarm.yaml, and describes how a task
// ABOUTME: is routed (agent, tier, auto reviewer, or waiting for the chief). Unit-tested.

export function slugify(text) {
  return String(text || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 40)
    .replace(/-+$/, '')
}

function flow(fields) {
  const parts = Object.entries(fields)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => `${key}: ${JSON.stringify(value)}`)
  return `{ ${parts.join(', ')} }`
}

function target(entry) {
  return { harness: entry.harness, model: entry.model, provider: entry.provider }
}

export function buildSpecYaml({ name, repo, goal, chief, team, merge = 'auto', checks = [] }) {
  const lines = [
    `project: ${slugify(name)}`,
    `repo: ${JSON.stringify(repo)}`,
    `goal: ${JSON.stringify(goal)}`,
    `chief: ${flow(target(chief))}`,
    'team:',
    ...team.map((member) => `  - ${flow({ ...target(member), tier: member.tier, count: member.count > 1 ? member.count : null })}`),
    'policy:',
    `  merge: ${merge}`,
    `  checks: ${JSON.stringify(checks.filter((check) => check.trim()))}`,
  ]
  return `${lines.join('\n')}\n`
}

export function formProblems({ name, repo, goal, team }) {
  const problems = []
  if (!slugify(name)) problems.push('give the project a name')
  if (!String(repo || '').trim()) problems.push('choose a folder for the repo')
  if (!String(goal || '').trim()) problems.push('describe the goal')
  if (!team.length) problems.push('pick at least one model for the team')
  return problems
}

export function independentReview(team) {
  return new Set(team.map((member) => member.account)).size > 1
}

export function shortAgent(agentId) {
  return agentId ? agentId.split('.').slice(1).join('.') : ''
}

export function taskRouting(task) {
  if (task.assignee) return shortAgent(task.assignee)
  if (task.tier) return `any ${task.tier}`
  if (task.review_of) return 'auto reviewer'
  if (task.role) return task.role
  return 'unassigned'
}

export function isUnassigned(task) {
  return task.status === 'ready' && taskRouting(task) === 'unassigned'
}
