'use client'
// ABOUTME: Click-to-configure project setup: name, folder, goal, a team picked from the model catalog
// ABOUTME: (grouped Claude / Codex / Grok / OpenRouter, tier + count) and a chief. Writes swarm.yaml.

import { useEffect, useMemo, useState } from 'react'
import { api } from '../lib/api.mjs'
import { projectHref } from '../lib/route.mjs'
import { buildSpecYaml, formProblems, independentReview, slugify } from '../lib/spec.mjs'
import { SpecEditor } from './Pages'
import { HarnessIcon, Pane } from './ui'
import { useAction, useResource } from './useSwarm'

// A sensible starting team across providers: strong models for real work, cheap ones for chores.
const DEFAULT_TEAM = ['claude:claude-sonnet-5-5', 'codex:gpt-6.2-sol', 'grok:grok-4.7-build-fast', 'opencode:openrouter/z-ai/glm-5.3-flash']
const DEFAULT_CHIEF = 'claude:claude-sonnet-5-5'
const FAMILIES = ['Claude', 'Codex', 'Grok', 'Antigravity', 'Hermes', 'OpenRouter']

export default function NewProject() {
  const harnesses = useResource('/harnesses')
  const catalog = useMemo(() => (harnesses.data?.catalog || []).filter((entry) => entry.installed), [harnesses.data])
  const tiers = harnesses.data?.tiers || ['cheap', 'standard', 'strong', 'frontier']
  const guide = harnesses.data?.tier_guide || {}
  const [name, setName] = useState('')
  const [repo, setRepo] = useState('')
  const [repoEdited, setRepoEdited] = useState(false)
  const [goal, setGoal] = useState('')
  const [picks, setPicks] = useState({})
  const [chief, setChief] = useState('')
  const [merge, setMerge] = useState('auto')
  const [checks, setChecks] = useState('')
  const [yamlMode, setYamlMode] = useState(false)
  const [run, busy, error] = useAction(null)

  useEffect(() => {
    if (!catalog.length) return
    setPicks((current) => (Object.keys(current).length ? current
      : Object.fromEntries(catalog.map((entry) => [entry.label, { on: DEFAULT_TEAM.includes(entry.label), count: 1, tier: entry.tier }]))))
    setChief((current) => current || (catalog.find((entry) => entry.label === DEFAULT_CHIEF) || catalog[0]).label)
  }, [catalog])

  useEffect(() => {
    if (!repoEdited) setRepo(slugify(name) ? `~/swarm-projects/${slugify(name)}` : '')
  }, [name, repoEdited])

  const team = catalog
    .filter((entry) => picks[entry.label]?.on)
    .map((entry) => ({ ...entry, tier: picks[entry.label].tier, count: picks[entry.label].count }))
  const chiefEntry = catalog.find((entry) => entry.label === chief)
  const form = { name, repo, goal, team }
  const problems = formProblems(form)
  const yaml = chiefEntry ? buildSpecYaml({ ...form, chief: chiefEntry, merge, checks: checks.split('\n') }) : ''
  const update = (label, change) => setPicks((current) => ({ ...current, [label]: { ...current[label], ...change } }))
  const families = FAMILIES.filter((family) => catalog.some((entry) => entry.family === family))

  if (yamlMode) return <SpecEditor initialYaml={yaml} onBack={() => setYamlMode(false)} />

  const create = (startNow) => run(async () => {
    const project = await api('/projects', { method: 'POST', body: { yaml } })
    if (startNow) await api(`/projects/${project.id}/start`, { method: 'POST' })
    window.location.hash = projectHref(project.id)
  })

  return (
    <div className="page">
      <div className="page-head">
        <h1>New space</h1>
        <span className="sub">pick a goal and a team; the chief decides who works on what, and idle teammates cost nothing</span>
        <span className="actions">
          <button type="button" className="chip" disabled={!chiefEntry} onClick={() => setYamlMode(true)}>Edit as YAML</button>
          <button type="button" className="chip" disabled={busy || problems.length > 0} onClick={() => create(false)}>Create</button>
          <button type="button" className="chip primary" disabled={busy || problems.length > 0} onClick={() => create(true)}>Create &amp; start</button>
        </span>
      </div>
      {error && <p className="error">{error}</p>}
      <div className="grid-board">
        <div className="stack">
          <Pane title="Project">
            <label className="field"><span>Name</span>
              <input className="input" value={name} onChange={(event) => setName(event.target.value)} placeholder="todo-cli" />
            </label>
            <label className="field"><span>Folder</span>
              <input className="input" value={repo} onChange={(event) => { setRepo(event.target.value); setRepoEdited(true) }} placeholder="~/code/my-app" />
            </label>
            <label className="field top"><span>Goal</span>
              <textarea className="textarea" style={{ minHeight: 150, fontSize: 14 }} value={goal} onChange={(event) => setGoal(event.target.value)} placeholder="What does done look like?" />
            </label>
            <p className="hint">An existing git repo, or a new folder (created with a first commit). Work lands on its main branch.</p>
          </Pane>
          <Pane title="Team" sub={`${team.reduce((n, m) => n + m.count, 0)} agents`}>
            {harnesses.error && <p className="error">{harnesses.error}</p>}
            {families.map((family) => (
              <div key={family}>
                <div className="team-family">{family}</div>
                {catalog.filter((entry) => entry.family === family).map((entry) => {
                  const pick = picks[entry.label] || { on: false, count: 1, tier: entry.tier }
                  return (
                    <div key={entry.label} className="team-row" data-off={pick.on ? undefined : ''}>
                      <button type="button" className="toggle" aria-pressed={pick.on} aria-label={`use ${entry.label}`} onClick={() => update(entry.label, { on: !pick.on })}>{pick.on ? 'On' : 'Off'}</button>
                      <HarnessIcon harness={entry.harness} />
                      <span className="name">{entry.note}<small>{entry.model || entry.harness}</small></span>
                      <select className="select" value={pick.tier} onChange={(event) => update(entry.label, { tier: event.target.value })} aria-label={`tier for ${entry.label}`}>
                        {tiers.slice().reverse().map((tier) => <option key={tier} value={tier}>{tier}</option>)}
                      </select>
                      <span className="dim">{entry.cost}</span>
                      <select className="select" value={pick.count} disabled={!pick.on} onChange={(event) => update(entry.label, { count: Number(event.target.value) })} aria-label={`how many ${entry.label}`}>
                        {[1, 2, 3, 4, 6, 8].map((count) => <option key={count} value={count}>×{count}</option>)}
                      </select>
                    </div>
                  )
                })}
              </div>
            ))}
            {team.length > 0 && !independentReview(team) && (
              <p className="warn" style={{ fontSize: 12, marginTop: 8 }}>Every teammate is on one provider, so each merge waits for your approval. Add a model from another provider to merge automatically.</p>
            )}
          </Pane>
        </div>
        <div className="stack">
          <Pane title="Chief of staff" icon={chiefEntry && <HarnessIcon harness={chiefEntry.harness} />}>
            <select className="select" style={{ width: '100%' }} value={chief} onChange={(event) => setChief(event.target.value)} aria-label="chief model">
              {families.map((family) => (
                <optgroup key={family} label={family}>
                  {catalog.filter((entry) => entry.family === family).map((entry) => <option key={entry.label} value={entry.label}>{entry.note} · {entry.tier}</option>)}
                </optgroup>
              ))}
            </select>
            <p className="hint" style={{ marginTop: 8 }}>Plans the work, gives each task to the cheapest teammate that can do it well, and re-plans when you message it or change the goal. It never writes code.</p>
          </Pane>
          <Pane title="Tiers">
            {tiers.slice().reverse().map((tier) => <p key={tier} style={{ marginBottom: 4 }}><span className="accent">{tier}</span> <span className="dim">{guide[tier]}</span></p>)}
          </Pane>
          <Pane title="Options">
            <div className="row" style={{ marginBottom: 10 }}>
              <span className="dim" style={{ width: 64 }}>Merge</span>
              <button type="button" className="toggle" aria-pressed={merge === 'auto'} onClick={() => setMerge('auto')}>auto</button>
              <button type="button" className="toggle" aria-pressed={merge === 'human_gate'} onClick={() => setMerge('human_gate')}>ask me</button>
            </div>
            <label className="field top"><span>Checks</span>
              <textarea className="textarea mono" style={{ minHeight: 70 }} value={checks} onChange={(event) => setChecks(event.target.value)} placeholder={'optional, one per line, run before every merge\ne.g. npm test'} />
            </label>
          </Pane>
          {problems.length > 0 && <Pane title="Before you create">{problems.map((problem) => <p key={problem} className="dim">· {problem}</p>)}</Pane>}
        </div>
      </div>
    </div>
  )
}
