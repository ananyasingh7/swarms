'use client'
// ABOUTME: Herdr-style building blocks: Pane, Icon (masked chrome icons), HarnessIcon, status
// ABOUTME: marks, Avatar, the event LogLines, and the per-window "left" quota summary.

import { avatarColor, avatarLetter, harnessIcon, leftClass, shortAgent } from '../lib/agents.mjs'
import { clockTime, describeEvent, money, relativeTime, statusClass } from '../lib/format.mjs'
import { href } from '../lib/route.mjs'

export function Icon({ name, size = 14, spin = false, className = '' }) {
  return <i aria-hidden="true" className={`icon ${spin ? 'spin' : ''} ${className}`} style={{ '--icon': `url(/icons/${name}.svg)`, width: size, height: size }} />
}

// Herdr tints these monochrome logos with the text colour (programs.json "tint": true).
const TINTED = new Set(['grok', 'hermes', 'opencode', 'pi', 'fake'])

export function HarnessIcon({ harness, size = 14 }) {
  if (TINTED.has(harness) || !harness) {
    return <i aria-hidden="true" className="icon harness-tint" style={{ '--icon': `url(${harnessIcon(harness)})`, width: size, height: size }} />
  }
  // eslint-disable-next-line @next/next/no-img-element
  return <img className="harness-icon" src={harnessIcon(harness)} alt="" width={size} height={size} />
}

/** Just enough Markdown for agent prose: **bold**, `code`, and bullet lines. No HTML injection. */
export function Prose({ text }) {
  const lines = String(text || '').split('\n')
  return lines.map((line, index) => {
    const bullet = /^\s*[-*]\s+/.test(line)
    const body = bullet ? line.replace(/^\s*[-*]\s+/, '') : line
    const parts = body.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, at) => {
      if (part.startsWith('**') && part.endsWith('**') && part.length > 4) return <b key={at}>{part.slice(2, -2)}</b>
      if (part.startsWith('`') && part.endsWith('`') && part.length > 2) return <code key={at}>{part.slice(1, -1)}</code>
      return part
    })
    return <span key={index} className={bullet ? 'md-li' : 'md-line'}>{bullet ? '· ' : ''}{parts}{index < lines.length - 1 ? '\n' : ''}</span>
  })
}

export function Avatar({ name }) {
  return <span className="avatar" style={{ background: avatarColor(name) }} aria-hidden="true">{avatarLetter(name)}</span>
}

/** Herdr's agent marks: a spinner while working, a hollow ring when idle. */
export function StatusMark({ status }) {
  if (status === 'working') return <span className="st st-working" title="working"><Icon name="spinner" size={12} spin /></span>
  if (status === 'blocked') return <span className="pill pill-blocked">Needs you</span>
  if (status === 'done') return <span className="st st-done" title="done" />
  if (status === 'stopped') return <span className="st st-off" title="removed" />
  return <span className="st st-idle" title="idle" />
}

export function Status({ value }) {
  return <span className={statusClass(value)}>{value || '—'}</span>
}

export function Pane({ title, sub, icon, actions, children, className = '', bodyClass = '', foot, style }) {
  return (
    <section className={`pane ${className}`} style={style}>
      {(title || actions) && (
        <header className="pane-head">
          {icon}
          {title && <span className="title">{title}</span>}
          {sub && <span className="sub">{sub}</span>}
          {actions && <span className="actions">{actions}</span>}
        </header>
      )}
      <div className={`pane-body ${bodyClass}`}>{children}</div>
      {foot && <div className="pane-foot">{foot}</div>}
    </section>
  )
}

export function LogLines({ events, showAgent = false, empty = 'no events yet' }) {
  if (!events.length) return <p className="empty">{empty}</p>
  return (
    <div className="log" role="log" aria-live="polite">
      {events.map((event) => {
        const [tag, text, cls] = describeEvent(event)
        return (
          <div key={event.id} className={`log-line ${showAgent ? '' : 'narrow'}`}>
            <span className="dim">{clockTime(event.ts)}</span>
            {showAgent && (
              <span className="muted">{event.agent_id ? <a className="link" href={href('agent', event.agent_id)}>{shortAgent(event.agent_id) || event.agent_id}</a> : (event.project_id || 'swarm')}</span>
            )}
            <span className={cls || 'dim'}>{event.run_id ? <a href={href('run', event.run_id)}>{tag}</a> : tag}</span>
            <span className={cls}>{text}</span>
          </div>
        )
      })}
    </div>
  )
}

const ACCOUNT_NAMES = { anthropic: 'Claude', openai: 'Codex', openrouter: 'OpenRouter', xai: 'Grok / xAI', 'antigravity-gemini': 'Antigravity · Gemini', 'antigravity-claude-gpt': 'Antigravity · Claude & GPT' }

function resetText(window) {
  if (window.reset) return 'reset'
  return window.resets_at ? `resets ${relativeTime(window.resets_at)}` : ''
}

/** What is left per provider and window, the way the providers' own usage pages show it. */
export function QuotaSummary({ quota }) {
  const remaining = quota?.remaining || {}
  const accounts = Object.keys(remaining)
  if (!accounts.length) return <p className="empty">no quota readings yet</p>
  return (
    <>
      {accounts.map((account) => {
        const entry = remaining[account]
        const health = quota.accounts?.[account]
        const held = (quota.holds || []).find((hold) => hold.account === account)
        const newest = entry.windows.map((w) => w.updated_at).sort().at(-1) || entry.balance_at
        return (
          <div key={account} className="quota-account" title={health?.reason}>
            <div className="head">
              <b>{ACCOUNT_NAMES[account] || account}</b>
              <span className="dim">{newest ? `as of ${relativeTime(newest)}` : 'no data yet'}{health?.spent_today ? ` · ${money(health.spent_today)} today` : ''}</span>
            </div>
            {entry.windows.map((window) => (
              <div key={window.name} className="gauge">
                <span className="muted">{window.label}</span>
                <span className="bar"><i className={leftClass(window.left_pct)} style={{ width: `${window.left_pct}%` }} /></span>
                <span className="val">{Math.round(window.left_pct)}% <span className="dim">left</span></span>
                <span />
                <span className="dim" style={{ gridColumn: '2 / 4', fontSize: 11, marginTop: -3 }}>{resetText(window)}</span>
              </div>
            ))}
            {entry.balance_usd != null && (
              <div className="gauge"><span className="muted">balance</span><span /><span className="val">${entry.balance_usd.toFixed(2)} <span className="dim">left</span></span></div>
            )}
            {!entry.windows.length && entry.balance_usd == null && <p className="hint">the CLI reports no usage window; failover still reacts to its limit errors</p>}
            {held && <p className="down" style={{ fontSize: 12 }}>held until {relativeTime(held.until_at)}: {held.reason}</p>}
            {health && health.status !== 'healthy' && <p className={health.status === 'throttled' ? 'warn' : 'down'} style={{ fontSize: 12 }}>{health.status}: {health.reason}</p>}
          </div>
        )
      })}
    </>
  )
}
