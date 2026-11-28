'use client'
// ABOUTME: System access: what macOS lets Swarm's agents do (privacy grants, sleep, restarts),
// ABOUTME: checked live from the service, with one-click links to the right System Settings pane.

import { useState } from 'react'
import { api } from '../lib/api.mjs'
import { Pane } from './ui'
import { useAction, useResource } from './useSwarm'

const MARK = { ok: ['✓', 'up'], missing: ['✗', 'down'], warn: ['!', 'warn'], unknown: ['?', 'muted'] }

export default function SystemPage() {
  const access = useResource('/system/access', { refreshMs: 10000 })
  const [act, busy, error] = useAction(access.reload)
  const [automation, setAutomation] = useState(null)
  const checks = access.data?.checks || []
  const open = (pane) => act(() => api('/system/open', { method: 'POST', body: { pane } }))
  return (
    <div className="page">
      <div className="page-head">
        <h1>System access</h1>
        <span className="sub">what macOS lets the agents do, checked from inside the running service</span>
        <span className="actions"><button type="button" className="chip" disabled={busy} onClick={access.reload}>Check again</button></span>
      </div>
      {error && <p className="error">{error}</p>}
      <Pane title="How this works" sub="grant once to Swarm Agents.app; every agent inherits it">
        <p style={{ marginBottom: 6 }}>macOS gives privacy permissions to the app launchd started. Swarm runs as <code>~/Applications/Swarm Agents.app</code>, so turning on Swarm Agents in each pane below covers every agent and harness. Each button opens the pane on this Mac; click <b>+</b> and choose Swarm Agents.app if it is not listed.</p>
        <p className="hint">These grants let agents with full permissions read every file and control this Mac. Turn off a pane, or set merges to &ldquo;ask me&rdquo;, whenever you want a tighter leash.</p>
      </Pane>
      <Pane title="Checklist" bodyClass="flush">
        <table className="table">
          <tbody>
            {checks.map((check) => {
              const [mark, cls] = MARK[check.status] || MARK.unknown
              return (
                <tr key={check.id}>
                  <td className={cls} style={{ width: 24, fontWeight: 700 }}>{mark}</td>
                  <td style={{ fontWeight: 500 }}>{check.name}</td>
                  <td className="wrap muted">{check.detail}{check.fix && check.status !== 'ok' && <div className="dim" style={{ marginTop: 2 }}>{check.fix}</div>}{check.command && <div><code>{check.command}</code></div>}</td>
                  <td style={{ textAlign: 'right' }}>
                    {check.pane && check.status !== 'ok' && <button type="button" className="chip" disabled={busy} onClick={() => open(check.pane)}>Open settings</button>}
                    {check.id === 'automation' && <button type="button" className="chip" disabled={busy} onClick={() => act(async () => setAutomation((await api('/system/automation', { method: 'POST' })).results))}>Ask now</button>}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
        {!checks.length && <p className="empty" style={{ padding: 12 }}>{access.error || 'checking…'}</p>}
        {automation && <p className="hint" style={{ padding: '6px 12px 10px' }}>{automation.map((r) => `${r.app}: ${r.allowed ? 'allowed' : 'not allowed'}`).join(' · ')}</p>}
      </Pane>
    </div>
  )
}
