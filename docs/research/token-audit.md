<!-- ABOUTME: Where each swarm run type spends tokens, and the ten changes that cut the most. -->

# Token audit: where agent runs spend tokens

Measured on this worktree at commit `59aaaa6` (2026-11-29). No model calls were made. Sizes below are bytes of text the control plane injects, plus offline harness reports (`hermes prompt-size`, `grok inspect --json`, CLI `--help`). Token figures are `bytes / 4`, which tracks English and code closely enough to rank work. They are not provider tokenizer counts.

**Headline.** A worker's swarm prompt is about 500–2,000 tokens. The CLI in front of it loads 10,000–25,000 tokens of tools, skills, and memory before it reads that prompt, and a resumed session replays every earlier tool result. Optimizing the wording in `prompts.py` does not move the usage window. Isolating the CLI and stopping large resumes does.

Percentages are an estimated share of **all tokens a multi-hour team project spends** (chief + workers + reviewers), on this machine's harness config. They overlap. Do not add them.

Cache reads still count, but much less than fresh tokens. An independent 2026 measurement of a Claude subscription put 1% of the 5-hour window at about 166k new tokens versus about 11 million cache-read tokens (roughly 1/67). Source: [limitcast.dev](https://limitcast.dev/blog/claude-code-usage-limits/). Claude Code's own cache lifetime for a subscription is about one hour for the main conversation and five minutes for subagents ([Requesty, 2026-11-20](https://www.requesty.ai/blog/claude-code-prompt-caching), pointing at Claude Code's prompt-caching docs). A stall of 15 minutes is still inside Claude's hour, and already past a 5-minute API or Codex cache. The same resume is cheap on Claude and a full rewrite on a short-lived cache.

## What is injected, by run type

`Dispatcher._start_task_run` (`server/swarm/dispatcher.py:686`) and `_maybe_wake_chief` (`:807`) build every prompt. `Runner.start` (`server/swarm/runner.py:92`) stores it and spawns the CLI. The dispatcher loop itself is not a model call: it wakes every `dispatch_interval_seconds` (default 5s, `server/swarm/config.py:33`) and only starts a CLI when a task is ready or the chief gate opens.

| Run | When it fires | New text the swarm adds | Measured size |
|---|---|---|---|
| Chief tick | See cadence below | Role instructions + board + news + messages + goal | Instructions 5,074 B (~1,270 tok) for a 7-model team. Tick 7,628 B (~1,900 tok) with 8 agents, 12 open tasks, 15 closed, 8 news lines |
| Worker, first turn or fresh session | Task ready, no resumable session | Instructions + title, description, worktree, dep summaries, rejection notes, handoff, messages | Instructions ~1,800–2,100 B (~500 tok). Fresh task + one message 1,727 B. Continue prompt 594 B |
| Worker, resume | Same agent, same task, previous run not `failed` | "Continue the task" + pending messages only | 594 B (~150 tok) plus the **entire previous session** |
| Handoff (inside a fresh worker turn) | `resume is None` and the task was worked before (`dispatcher.py:730-732`) | Checkpoint, last 5 texts, git log + diff stat | Large sample 11,070 B (~2,800 tok). Git block alone 3,682 B. No cap on the checkpoint body |
| Review, first turn | Review task, no session yet | Verifier instructions + description + author summary + git stat. Prompt then tells the model to run `git diff` and the tests | Review prompt sample 6,325 B (~1,600 tok) plus whatever `git diff` returns into the session |
| Verdict nudge | Same reviewer, same review task, session exists (`dispatcher.py:722-723`) | Four-line "run swarmctl verdict" | 353 B (~90 tok) plus the **entire review session** |
| Dependency block | Fresh worker prompt only | Each prerequisite `summary` | Hard-capped at 6,000 characters each (`prompts.py:195`). Three full caps = 19,437 B (~4,900 tok) |

Role-instruction breakdown (team shape: 1 chief, 7 members), from `prompts.role_instructions`:

| Piece | Bytes | Where |
|---|---|---|
| Example chief (no team roster) | 3,484 | `prompts.py:103-160` |
| Team chief (roster + delegation) | 5,074 | roster `prompts.py:65-82`, delegation `:85-100` |
| Worker / researcher / verifier | 1,831 / 1,967 / 1,902 | `:131-156` |
| Shared `swarmctl` preamble | 509 | `:10-17` |
| Chief command list | 898 | `:25-37` |
| Worker command list | 267 | `:19-23` |
| Verifier command list | 165 | `:39-42` |
| Guardrails | 520 | `:44-53` |
| Team roster, 7 members | 888 | `:65-82` |
| Delegation policy | 1,122 | `:85-100` |

The project goal is written twice on a chief tick: inside the instructions (`prompts.py:105-107`, and it is true that `team.goal in instructions`) and again as `Current goal:` (`prompts.py:292`). Closed-task lines in the board are already capped (last 15, 160 characters, `server/swarm/board.py:61-63`). News lines are capped at 400 characters (`dispatcher.py:952`). Message bodies and checkpoint markdown are not capped (`prompts.py:163-166`, `:222`).

### Cadence (how often the meter runs)

| Knob | Default | Effect |
|---|---|---|
| Dispatcher tick | 5 s | No tokens. `server/swarm/config.py:33`, `dispatcher.py:122-132` |
| Chief heartbeat | 10 min | Wakes the chief with an empty news list. `spec.py:130`, gate at `dispatcher.py:828-830` |
| Routine batch | 5 min | Merges, approvals, handoffs wait while work is still flowing. Urgent news wakes immediately. `spec.py:135`, `dispatcher.py:874-883`. Urgent kinds: `dispatcher.py:49-57` |
| Chief session length | 6 turns, then a fresh session | Comment at `dispatcher.py:851-856`: a resume re-reads its history every tick. Injected user text alone grows 7.6 KB × turn (turn 6 ≈ 46 KB, ~11k tok) **before tool results** |
| Chief retry | 60 s after a failed chief run | `dispatcher.py:61`, `:818-819` |
| Stall kill | 15 min with no output and no CPU | `spec.py:147`, `dispatcher.py:328-346`. Status is `stalled`, not `failed` |
| Run timeout | 60 min (chief capped at 30) | `spec.py:153`, chief at `dispatcher.py:870` |
| Worker turns | 12, then the task fails | `spec.py:150`, `dispatcher.py:693-695` |
| Review turns | 3 with no `swarmctl verdict`, then a new reviewer; after two reviewers, a human | `spec.py:152`, `dispatcher.py:690-692`, `:1090-1127` |
| Attempts | 6 | `spec.py:149`. A new attempt is a new assignee or a non-continuing start (`dispatcher.py:754`) |

Resume rule (`dispatcher.py:771-783`): the latest run of this agent on this task that has a `session_id` and whose status is not `failed`. **Stalled, timed out, and killed runs resume.** A 15-minute stall on a provider with a 5-minute prompt cache replays the whole trace as new tokens. Claude's one-hour subscription cache usually still hits, so that replay is cheap there and expensive everywhere else.

On resume, `HarnessAdapter.compose_prompt` (`server/swarm/adapters/base.py:163-166`) sends only the new user text for CLIs without a system-prompt flag (Codex, Hermes, OpenCode, Antigravity). Claude, Grok, and Pi still append the full role instructions on every resume (`claude.py:40-41`, `grok.py:36-37`, `pi.py:35-36`). Claude's default `--system-prompt-snapshot` (on, per `claude --help`) records that prefix on the first request and **ignores later changes until compact**. A goal edit in the middle of a chief session does not reach a resumed Claude until turn 6 forces a fresh session.

Example project `docs/example.swarm.yaml` is more aggressive than the defaults: heartbeat 8 minutes, stall 12, timeout 40, `max_turns_per_task` 8. It does not set `max_session_turns` or `routine_wake_minutes`, so those stay 6 and 5.

## Harness flags that dominate cost

Swarm passes a full-permission flag and, where the CLI allows it, the role text. It does not pass a tool allowlist, an MCP config, a skill disable, a reasoning effort, or an isolated config directory. `scrubbed_environ` (`runner.py:33-40`) drops secrets and `CLAUDECODE` nesting markers. It leaves `HOME` in place, so each CLI reads the user's real config.

### Fixed prefix, measured on this machine

| Harness | What swarm passes | What the CLI still loads | Measured |
|---|---|---|---|
| Hermes | `hermes -z PROMPT --yolo` (`hermes.py:30-38`). Instructions are inlined on a fresh session, omitted on resume | Default system prompt, skill index, memory, profile, 33 tool schemas | `hermes prompt-size --json`: system 36,230 B, of which skills-index 11,688 B and AGENTS/cwd context 4,146 B; tool JSON 59,785 B. **Fixed input ≈ 96 KB, ~24,000 tokens**, before the swarm prompt. The largest skill body on disk is 140 KB and is not in the index; it is paid if the model opens it |
| Grok | `grok -p --permission-mode bypassPermissions --always-approve`, `--rules` = full instructions every time (`grok.py:21-38`) | `grok inspect --json` in this worktree: **120 user skills** (name + description ≈ 54 KB, ~12–14k tok), global `~/.claude/Claude.md` (3,897 B, inspect says ~974 tok), MCP server `aws-mcp` from `~/.claude.json`, 3 plugins, 2 hooks. No `--no-memory`, `--no-subagents`, `--disable-web-search`, or `--tools` |
| Claude | `claude -p --verbose --dangerously-skip-permissions`, `--append-system-prompt` every time (`claude.py:27-42`) | User and project settings, skills, plugins, MCP, `CLAUDE.md`. This machine has 31 skills under `~/.claude/skills` and `aws-mcp` in `~/.claude.json`. Not measured live (that would spend a turn). Published headless runs land anywhere from ~3k tokens with `--strict-mcp-config` to tens or hundreds of thousands when MCP connectors are expanded ([Verboo, 2026-11-02](https://verboo.ai/en/blog/claude-code-print-mcp-tokens)) | 
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox` (`codex.py:85-92`). Fresh prompt is `instructions + prompt` (`base.py:166`). Resume drops instructions from the new message | `~/.codex/config.toml` sets `model_reasoning_effort = "medium"` and enables bundled plugins (documents, spreadsheets, presentations, computer-use, browser, pdf, code-review, and others) plus MCP servers `node_repl`, `computer-use`, `rea`, `aws-mcp`. Swarm never overrides effort or passes `--ignore-user-config` | 
| Pi | `--append-system-prompt`, `--approve` (`pi.py:26-37`) | MCP and extension tools stay on. The CLI has `--no-mcp` and `--tools` and swarm uses neither | 
| Antigravity | prompt via `compose_prompt`, `--dangerously-skip-permissions` (`agy.py:33-46`). No system-prompt flag, so instructions are prepended on every fresh session | `--disable-slash-commands` exists and is not passed | 
| OpenCode | `opencode run --format json --auto` (`opencode.py:27-33`) | No tool or MCP flag in the adapter | 

Repo `CLAUDE.md` and `AGENTS.md` are the same 2,900 bytes. Grok's inspect listed only the global Claude file for this worktree, not the repo copies. Claude Code reads `CLAUDE.md` at session start. Shipping two identical copies is a latent double load for any CLI that reads both.

`--bare` on Claude skips hooks, skills, plugins, MCP, memory, and `CLAUDE.md`, which is what we want for tokens, and it also **refuses the subscription OAuth keychain** (`claude --help`: auth is strictly `ANTHROPIC_API_KEY`). The runner deletes API keys from the environment. `--bare` would break Claude runs or push them onto a billed API key. Do not use it here. `--strict-mcp-config` without `--mcp-config` drops MCP and keeps subscription login.

## Ranked savings

Estimates assume a team like the one above, several parallel workers, a frontier chief, and tasks that take 2–4 swarm turns. The high end is a short-lived prompt cache (stall and heartbeat both outlive a 5-minute TTL). The low end is a warm Claude subscription cache.

### 1. Isolate every CLI from user skills, MCP, plugins, and memory — about 15–30%

This is paid on **every** run, including the first turn and every nudge, and it sits in front of the cache prefix so a single extra MCP server invalidates everyone.

- Claude: add `--strict-mcp-config` and `--disable-slash-commands`. Do not add `--bare`. `server/swarm/adapters/claude.py:27-42`.
- Grok: add `--no-memory`, `--no-subagents`, `--disable-web-search` (leave web on only for `RoleKind.RESEARCHER`). 120 skill descriptions are the large measured piece. `grok.py:21-38`. There is no skill-disable flag in `grok --help`; `--system-prompt-override` plus a small `--tools` list is the lever if skills cannot be turned off.
- Codex: stop inheriting plugins and MCP. `--ignore-user-config` keeps `CODEX_HOME` auth (`codex exec --help`) but needs a check that login still works. `codex.py:85-92`.
- Hermes: pass a short `--toolsets` list. The offline report is ~24k tokens before the task. `hermes.py:30-38`.
- Pi: `--no-mcp` and an allowlist `--tools`. `pi.py:26-37`.
- Antigravity: `--disable-slash-commands`. `agy.py:33-46`.

Risk: medium. Agents lose house skills and MCP that a task might have wanted. Swarm tasks are supposed to be self-contained in the worktree. Keep a per-role escape (researcher may search the web). Auth regressions on Codex `--ignore-user-config` and Claude `--bare` are the failure mode to test before shipping.

### 2. Resume only small, fresh sessions — about 15–25%

`_task_session` (`dispatcher.py:771-783`) resumes any non-failed run. Combined with `max_turns_per_task` of 12 (`spec.py:150`), a worker that reads the tree on turn 1 re-sends that transcript on turns 2–12. The continue prompt itself is 594 bytes. The transcript is the bill.

Concrete change:

- Resume only when the previous status is `succeeded` (the model finished a turn and is waiting on a message or a rejection), not `stalled`, `timeout`, or `killed`.
- If the stored transcript is over a byte cap, start fresh and pass the checkpoint that `_save_interrupted_work` already writes (`dispatcher.py:1037-1062`).
- Prefer a fresh session whenever the gap since `ended_at` exceeds the provider cache TTL (5 minutes for API-style caches, under an hour for Claude subscription). A stall at 15 minutes (`spec.py:147`) is already past the short TTL.

Risk: medium. A fresh session can redo a finished edit. The checkpoint and the git log are the mitigation; they are already committed by `_commit_wip` (`dispatcher.py:1027-1035`). The dangerous case is a succeeded turn that was about to be resumed with a one-line rejection: that one **should** keep the session, because the cache is warm and the new text is ~150 tokens.

### 3. Set Codex reasoning effort from the tier — about 8–15%

`~/.codex/config.toml` has `model_reasoning_effort = "medium"`. Every swarm `codex exec` inherits it. Reasoning tokens are output. Cheap and standard roles should pass `-c model_reasoning_effort="low"` (or the current CLI key), strong `medium`, frontier `high`. `server/swarm/adapters/codex.py:85-92` and the tier on `RoleSpec` (`spec.py:70`).

Risk: low on cheap work, medium if a "standard" task is actually hard. The chief already has the policy "use the cheapest tier that can do the job" (`prompts.py:90-92`); the CLI setting undoes that for Codex.

### 4. One review turn, a capped diff, no second full-tree read — about 8–15%

`review_prompt` (`prompts.py:233-241`) already includes `git diff --stat` and then orders a full `git diff ${base}...HEAD` plus a build and tests. That diff enters the session. The nudge (`prompts.py:245-254`, sent at `dispatcher.py:722-723`) replays it, up to `max_review_turns` of 3 (`spec.py:152`). A reviewer who writes the verdict in prose instead of `swarmctl verdict` pays for the diff two more times, then `_reroute_review` (`dispatcher.py:1090`) starts a **new** reviewer on a fresh session and does it again.

Concrete change:

- Inject a capped unified diff (for example 400 lines) and tell the reviewer not to run an uncapped `git diff` unless the stat was truncated.
- After one turn with no verdict, send the nudge once. On the second miss, parse is unnecessary: cancel and reroute, or drop `max_review_turns` from 3 to 2.
- Do not resume a review session that already contains a full diff just to append 353 bytes.

Risk: medium. A truncated diff can hide a bug. Keep the stat complete, truncate only hunks, and still run the project's `policy.checks`.

### 5. Turn off nested subagents — about 5–12%

Swarm is already the supervisor. Claude's Task tool and Grok's subagents start another context from scratch. The same independent write-up cites roughly 2% of a 5-hour Claude window per subagent, and those calls use the **5-minute** cache TTL, so they rarely hit. Grok has `--no-subagents` (`grok --help`). Claude can `--disallowedTools Task` (name should be confirmed against the installed CLI). Neither adapter sets it.

Risk: low. A task that truly needs a subagent can shell out. The swarm chief is the one who should fan out (`prompts.py:86-98`).

### 6. Chief: fresh session every tick, slower heartbeat — about 5–10%

The board digest is a complete picture (`prompts.py:269-298`, built at `dispatcher.py:839`). Resuming the chief re-sends old boards and old tool results for up to 6 turns (`dispatcher.py:850-856`). Injected text alone is ~11k tokens by turn 6; `swarmctl logs` output in that session is unbounded.

- Default `max_session_turns` to 1. The code path already exists.
- Raise `heartbeat_minutes` from 10 to 20–30 and `routine_wake_minutes` from 5 to 15 (`spec.py:130-135`). Urgent kinds stay immediate (`dispatcher.py:49-57`).
- Pass the chief a tool allowlist of Bash limited to `swarmctl` and `git` read commands, so a tick cannot `cat` the repo.

Risk: low for the fresh session (the prompt tells the chief the digest is enough). Medium for a longer heartbeat: a stuck worker waits longer for a re-plan. Stall kill at 15 minutes still requeues without the chief (`dispatcher.py:328`).

### 7. Compact inside a long CLI turn — about 5–10%

Most tokens are not the swarm prompt. They are the read/grep/test loop **inside one** `claude -p` or `codex exec` process. Claude has `--autocompact <auto|tokens>` and `--effort`. Grok has `--max-turns` and `--reasoning-effort`. Swarm sets none of these (`claude.py`, `grok.py`).

Set effort `low` on cheap/standard, and an autocompact threshold so a run that has already pulled 80k tokens of files summarizes before continuing. Cap Grok `--max-turns` per role so a confused agent cannot loop to the 60-minute timeout (`spec.py:153`).

Risk: medium. Compaction drops a path or a test name the agent needed. Keep it off for the verifier, or set it high enough that a normal review fits underneath.

### 8. Cap handoff and dependency text; stop sending git progress twice — about 2–6%

Steady-state this is small. It spikes when quota failover rewrites many tasks (each new agent gets a handoff, `dispatcher.py:730-732`).

- Dependency summaries are 6,000 characters **each** with no limit on how many (`prompts.py:192-196`). Cap the count (3) and lower the per-dep cap (~1,500).
- Synthesized checkpoints embed `progress_summary` (`dispatcher.py:1049-1060`). `handoff_briefing` prints that checkpoint and then appends `progress_summary` again (`prompts.py:221-225`, `gitops.py:105-115`). Drop one.
- `git log` and `git diff --stat` are uncapped (`gitops.py:109-115`). Cap lines.
- Message bodies are uncapped (`prompts.py:163-166`). Cap like news (400) or checkpoints (the event already stores `summary[:2000]` at `dispatcher.py:1282`, but the prompt does not).

Risk: low. The branch is still there to read. The failure mode is a handoff that omits the one file that mattered; a capped stat that lists every path, with hunks truncated, keeps that file visible.

### 9. Take `swarmctl status` out of the worker preamble — about 2–5%

`_CTL` (`prompts.py:13`) tells every agent to run `swarmctl status`. That prints the same digest the chief already has (`board.py:15`, served by `api.py` for the ctl). The output stays in the session and is replayed on every resume. Workers already receive their messages in the prompt (`prompts.py:163-166`, `dispatcher.py:718`).

Leave `status` on the chief command list (`prompts.py:25-37`). Point workers at `swarmctl checkpoint` and `done` only.

Risk: low. An agent that is curious about the rest of the swarm burns a digest (~1,200 tokens in the sample board, more as closed tasks hit the cap of 15). It does not need that to finish its task.

### 10. Make the role prefix byte-stable and smaller — about 1–3%

Small in isolation, and it is what makes the cache from items 1–2 actually hit.

- Move `spec.goal` out of `role_instructions` (`prompts.py:107`) and keep it only in the user turn (`chief_prompt` already repeats it at `:292`; `task_prompt` has the task text). Today any goal edit changes the system prefix and misses the cache for every agent.
- Chief instructions for a 7-member team are 5,074 bytes, mostly the command catalog and delegation essay. The model can run `swarmctl --help`. Keep the five commands it must not get wrong (`done`, `fail`, `verdict`, `task create`, `project done`) and cut the rest.
- On Claude, leave `--system-prompt-snapshot` at the default so the stable prefix is recorded once. Do not change instructions mid-session and expect a resume to see them (help text: later launches reuse the record until compact).

Risk: low. The goal still arrives in the user message. The risk is a chief that forgets a rare subcommand; `swarmctl` with no args can print help.

## What not to bother with first

- Rewriting the worker body copy. It is ~500 tokens against a ~24,000-token Hermes prefix.
- The 5-second dispatcher loop. It does not call a model.
- Caching the board. It is already only in the user message, which is the volatile side of the prefix. The bug is the goal living in the **system** side.
- `--bare` on Claude, for the auth reason above.

## How to remeasure

Injected text, no API call:

```bash
PYTHONPATH=server /path/to/server/.venv/bin/python - << 'PY'
from swarm.spec import ProjectSpec
from swarm import prompts
spec = ProjectSpec.from_yaml(open("docs/example.swarm.yaml").read())
text = prompts.role_instructions(spec, "chief", "chief", "demo.chief-1")
print(len(text.encode()))
PY
```

Harness prefix, no API call: `hermes prompt-size --json`, `grok inspect --json` (count `skills`, sum description lengths, list `mcpServers`). Do not run `claude -p` or `codex exec` just to count; those spend the window this audit is trying to save.

## Sources

- This repo: `server/swarm/prompts.py`, `dispatcher.py`, `runner.py`, `adapters/*.py`, `spec.py`, `board.py`, `gitops.py`, `config.py`, `docs/example.swarm.yaml`.
- Installed CLIs on this machine: `claude --help`, `codex exec --help`, `grok --help`, `grok inspect --json`, `agy --help`, `pi --help`, `hermes prompt-size --json`, `hermes --help`.
- [Claude Code usage limits](https://limitcast.dev/blog/claude-code-usage-limits/) (cache-read vs new-token weight, one account).
- [Claude Code prompt caching](https://www.requesty.ai/blog/claude-code-prompt-caching) (1-hour subscription cache, 5-minute subagent cache).
- [Headless MCP token blowups and `--strict-mcp-config`](https://verboo.ai/en/blog/claude-code-print-mcp-tokens).
- Anthropic help center, [how usage limits work](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) (5-hour and weekly windows are shared across Claude surfaces; length and model both count).
