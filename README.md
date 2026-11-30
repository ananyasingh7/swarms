<!-- ABOUTME: User guide: what Swarm is, how to run it, configure projects, and read the dashboard. -->

# Swarm

A 24/7 swarm of coding agents across harnesses: **claude**, **codex**, **grok**, **agy**
(Google Antigravity), **opencode**, **pi**, and **hermes**. For each project you pick a goal, a chief of staff, and a team of models ranked
from frontier to cheap. The chief decides who works on what, choosing the cheapest teammate
that can do each task well; idle teammates cost nothing. The control
plane watches every provider's quota and moves work to another harness before (or when) one
runs out. The work carries over through git and checkpoint notes, so nothing is lost.

![Swarm dashboard: a project's board with tasks, team, the goal, and the chief of staff](docs/dashboard.png)

Dashboard: **http://127.0.0.1:8710** (also on this Mac's tailnet address for allowed logins).

The dashboard is laid out like Herdr: **Spaces** (projects) and the selected project's **Agents**
in the sidebar; each project has a **Board** tab (tasks, team, goal, chat with the chief, quota)
and a **Sessions** tab showing every agent's chat session side by side (click an agent in the
sidebar to open just its session). Quota shows what is left per window, like the providers'
own usage pages. Harnesses: claude, codex, grok, opencode, pi, hermes.

## How it works

- Every agent runs as a real CLI in headless JSON mode with **full permissions**, in its own
  git worktree and branch (`~/swarm-data/worktrees/<project>/<task>`).
- The **chief** is an LLM agent on any harness. It plans tasks, assigns each to a teammate or
  a tier (with a one-line reason shown on the task), messages agents, and swaps any agent's
  harness/model, including its own, through `swarmctl`. Message it from the project page any
  time, or change the goal there; it is woken at once to re-plan.
- The **dispatcher** is plain code. It wakes the chief, starts tasks on the agents the chief
  chose, picks reviewers (another provider, at least as strong as the author), enforces quota policy,
  kills stalled runs, and merges approved work. If the chief runs out of quota, the dispatcher
  swaps the chief too.
- **Quota signals**: Claude's `rate_limit_event` (5-hour/7-day utilization), Codex session
  rollouts (5-hour/weekly `used_percent`), OpenRouter key limits and credit balance, error
  text from any harness, per-project daily budgets, and manual holds.
- **Handoff**: when an agent's account is over the threshold (default 90%), or blocked and not
  resetting within a few minutes, the next run goes to the role's fallback list (or the
  healthiest other provider). The new agent gets the task, the last checkpoint (its own
  `swarmctl checkpoint` notes, or one synthesized from the run log), and the git progress.
  When the home provider recovers, the agent swaps back between tasks.
- **Failover keeps the tier**: an agent that runs out moves to a model of its own tier first
  (frontier: Claude Opus 5.5 and GPT-6.2-Sol back each other up; strong: Sonnet), then stronger,
  and only then weaker. An agent left on a weaker stand-in moves back up between tasks, and a
  chief returning from a stand-in reviews what the stand-in decided. Reset times in limit errors
  ("Resets in 1h1m5s") are honoured, so a provider is retried when it actually resets.
- **Prepaid balances**: at $0 on OpenRouter, new work stops and running OpenRouter agents are
  stopped and handed off.
- **Leftovers**: stopping or deleting a project, or cancelling or merging a task, also stops any
  processes agents left running in its folders (detached servers, benchmarks).
- **Merges** are automatic only when a verifier on a *different provider* than the author
  approves and the project's checks pass. Every merge is tagged `swarm/merge/<task>` and can
  be reverted from the task page. The "merge: auto / human gate" toggle is the kill switch.

## Project config (`swarm.yaml`)

Create projects from the dashboard (**new project**): name, folder, goal, then switch models
on in the team table and pick the chief. Tiers come from `server/swarm/catalog.py` and can be
overridden per model. **edit as yaml** shows the generated `swarm.yaml`:

```yaml
project: wc-lite
repo: ~/swarm-projects/wc-lite
goal: "…"
chief: claude:sonnet
team:
  - claude:haiku                                  # tier from the catalog (standard)
  - {harness: pi, model: "~z-ai/glm-flash-latest", provider: openrouter, tier: cheap, count: 2}
policy: {merge: auto, checks: ["python3 -m unittest -q"]}
```

The older fixed-role form (`roles:` with worker/researcher/verifier kinds, see
`docs/example.swarm.yaml`) still works. Targets are `harness`, `harness:model`, or
`{harness, model, provider}`. `fallback` lists are optional; team members fail over to the
team's other models first, closest in strength.

- `merge_same_provider` (default `false`): with `merge: auto`, merge an approved review even when the verifier shared the author's provider, instead of stalling for the chief. A `verdict` event records the shared provider.

### Worktree setup and check commands

Two optional `policy` fields keep agents from rediscovering the project's environment on every
task. Specs without them behave as before.

- `worktree_setup`: shell commands the dispatcher runs once in each **new** task worktree,
  before the agent starts (cwd is the worktree; zsh login shell). Each run is one
  `worktree_setup` event with `ok`, per-step output tails, and `skipped` (commands after a
  failure). A failure never stops the task. `worktree_setup_timeout_minutes` (default 10)
  bounds the whole step.
- `check_commands`: exact test and lint commands. Worker and verifier instructions get one
  line, `Checks: cmd && cmd`. Merge gating still uses `checks`.

Where a project's spec lives: the control plane stores each project's YAML in its database
(`projects.spec_yaml`). Edit it in the dashboard (**edit as yaml**) or with
`PUT /projects/<project-id>/spec`. Nothing in the repo holds the live `swarm` spec, so paste
this `policy` block into it. `swarm` on this repo's `main` uses:

```yaml
policy:
  worktree_setup:
    - "cd server && (test -x .venv/bin/python || python3.13 -m venv .venv) && .venv/bin/pip install -q -r requirements.txt && .venv/bin/pip install -q -e ."
    # Fails loudly if `import swarm` from this worktree would load another checkout.
    - "cd server && .venv/bin/python -I -c 'import os, swarm; p = os.path.realpath(swarm.__file__); assert p.startswith(os.path.realpath(\"..\") + os.sep), p; print(p)'"
  check_commands:
    - "cd server && .venv/bin/ruff check . && .venv/bin/ruff format --check ."
    - "cd server && .venv/bin/pytest -q --no-cov -x"
```

The first step needs `python3.13` on the agent's PATH. Pip's cache keeps repeat setups fast.

## Running it

```bash
./scripts/install-service.sh      # build the UI, install/restart the launchd service
tail -f ~/swarm-data/logs/control-plane.log
./scripts/uninstall-service.sh
```

Settings live in `~/swarm-data/.env` (reinstalling keeps them), e.g.
`SWARM_ALLOWED_TAILSCALE_LOGINS=["you@example.com"]` for tailnet access and
`SWARM_ALERT_TARGET=discord:#swarm` for alerts via `hermes send`. Restart with the installer.

Developer notes: `AGENTS.md`.

## Full Mac access and running 24/7

The service runs as **`~/Applications/Swarm Agents.app`** (built and ad-hoc signed by
`scripts/install-service.sh`, rebuilt only when `macos/` changes). macOS gives privacy
permissions to the app launchd started, so grants made to Swarm Agents cover every agent.
Open **System access** in the dashboard: it checks each permission live and opens the right
System Settings pane. Grant Swarm Agents:

- **Full Disk Access** (all files, including Desktop, Documents, Mail, Messages)
- **Accessibility** (control the Mac and other apps)
- **Screen & System Audio Recording** (screenshots, seeing the screen)
- **Input Monitoring** and **Developer Tools**
- **Automation**: macOS asks once per scripted app; "Ask now" raises the common prompts

Staying up:

- The launcher holds a no-idle-sleep assertion while it runs (the display may still sleep).
- launchd starts it at login and restarts it if it exits; Postgres starts at login too.
- `sudo pmset -a autorestart 1` powers the Mac back on after an outage.
- With FileVault on, a restarted Mac waits at the unlock screen until someone types the
  password; after that, everything starts by itself. Only turning FileVault off (and enabling
  automatic login) removes that step, at the cost of disk encryption.
