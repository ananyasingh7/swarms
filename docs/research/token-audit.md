<!-- ABOUTME: Where each swarm run type spends tokens, and the ten changes that cut the most. -->

# Token audit: where agent runs spend tokens

Code measured at `59aaaa6`; this file is at `e90d270` (no code changed since). No model calls were made. Byte sizes come from the injected text (`prompts.role_instructions` run on `docs/example.swarm.yaml`) and from offline reports (`hermes prompt-size`, `grok inspect --json`, CLI `--help`). Token figures are `bytes / 4`, which ranks work well but is not a provider tokenizer count. Recorded per-request usage comes from `server/tests/fixtures/`.

**Headline.** A worker's swarm text is about 500–2,000 tokens. The CLI wrapped around it adds a fixed prefix of about 20,000 tokens on Claude (measured, below) and about 24,000 on Hermes (earlier report). Most of the usage-window cost is **cold** starts: a session whose prefix is not in cache pays full price for it, and a resumed transcript pays the same if its cache has expired. Trimming the wording in `prompts.py` moves little. Isolating the CLI, keeping the prefix shareable, and avoiding cold restarts move a lot.

Percentages are judgment estimates of each change's share of **all tokens a multi-hour team project spends** (chief, workers, reviewers) on this machine's config. They are not measured. They overlap, so do not add them. The "Before any change" section lists the measurement that would confirm them.

## Cost model (what the numbers below assume)

Official Claude prompt-caching pricing, relative to base input (1×): cache read 0.1×, 5-minute cache write 1.25×, 1-hour cache write 2×. The default TTL is 5 minutes, and the 1-hour cache is optional. Each read resets the clock ([Claude prompt caching docs](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)). Third-party posts say the default changed in March 2026. Those posts are unverified and this audit does not rely on them.

Recorded Claude runs in this repo write to the **1-hour** tier. `server/tests/fixtures/claude.jsonl` line 6 has `cache_creation.ephemeral_1h_input_tokens: 19834`, and a second run (`claude_tool.jsonl`, line 6) writes 19,562 the same way. That is the fixed prefix (system prompt, tool schemas, skills, memory) on Claude. Later requests in the same run read 9,328 and 29,006 tokens from cache.

Consequences used below:

- **Cold start** (new session, prefix not cached): about 20k tokens at 2× ≈ 40k base-input equivalents on Claude.
- **Warm resume** (cache still live): transcript × 0.1. Cheap.
- **Cold resume** (cache expired): transcript × 2. This is worse than a cold start once the transcript is larger than the fixed prefix, about 20k on Claude.

Subscription usage windows weight cache reads much lower than API prices. One independent measurement put a cache read at about 1/67 of a fresh token ([limitcast.dev](https://limitcast.dev/blog/claude-code-usage-limits/), one account, so treat as indicative). Direction matters more than the ratio. Non-Claude caches are not measured here, so their TTL is unknown.

## What is injected, by run type

`Dispatcher._start_task_run` (`server/swarm/dispatcher.py:686`) and `_maybe_wake_chief` (`:807`) build every prompt. `Runner.start` (`server/swarm/runner.py:92`) stores it and spawns the CLI. The dispatcher loop calls no model: it wakes every `dispatch_interval_seconds` (5 s, `server/swarm/config.py:33`) and starts a CLI only when a task is ready or the chief gate opens.

| Run | When it fires | New text the swarm adds | Measured size |
|---|---|---|---|
| Chief tick | See cadence below | Role instructions + board + news + messages + goal | Example chief instructions **3,480 B** (~870 tok). Team chief with 7-member roster, earlier measurement: 5,074 B. Full tick with 8 agents, 12 open and 15 closed tasks, 8 news lines: 7,628 B (~1,900 tok) |
| Worker, first turn or fresh session | Task ready, no resumable session | Instructions + title, description, worktree, dep summaries, rejection notes, handoff, messages | Example builder instructions **2,135 B** (~530 tok). Fresh task + one message 1,727 B |
| Worker, resume | Same agent, same task, same target, previous run not `failed` | "Continue the task" + pending messages | 594 B (~150 tok) plus the **entire previous session** on a cold cache |
| Handoff (fresh worker turn) | `resume is None` and the task was worked before (`dispatcher.py:731-732`) | Checkpoint, last 5 texts, git log + diff stat | Sample 11,070 B (~2,800 tok). Git block alone 3,682 B. Checkpoint body has no cap |
| Review, first turn | Review task, no session yet | Verifier instructions + description + author summary + git stat. Prompt then tells the model to run `git diff` and the tests | Review prompt sample 6,325 B (~1,600 tok) plus whatever `git diff` returns into the session |
| Verdict nudge | Same reviewer, same review task, session exists (`dispatcher.py:722-723`) | Four-line "run swarmctl verdict" | 353 B (~90 tok) plus the **entire review session** on a cold cache |
| Dependency block | Fresh worker prompt only | Each prerequisite `summary` | Capped at 6,000 characters **each**, no count limit (`prompts.py:195`). Three full caps ≈ 19,400 B (~4,900 tok) |

Role-instruction pieces (`prompts.role_instructions`, `server/swarm/prompts.py`):

| Piece | Bytes | Where |
|---|---|---|
| Header with agent id and goal | ~200 | `prompts.py:105-107` |
| Example chief (no team roster) | 3,480 | `prompts.py:103-160` |
| Team chief (roster + delegation) | 5,074 | roster `prompts.py:65-82`, delegation `:85-100` |
| Worker / researcher / verifier | 2,135 / ~1,970 / 2,216 (verifier measured on example spec) | `:131-156` |
| Shared `swarmctl` preamble (includes `swarmctl status`) | 509 | `:10-17` |
| Chief command list | 898 | `:25-37` |
| Worker command list | 267 | `:19-23` |
| Verifier command list | 165 | `:39-42` |
| Guardrails | 520 | `:44-53` |

The goal appears in the **system** prefix (`prompts.py:107`) and again in the user turn (`:292`). The header also carries the per-agent id, so no two agents share a system prefix, even two agents in the same role.

Board closed-task lines are capped (last 15, 160 characters, `server/swarm/board.py:61-63`). News lines are capped at 400 characters (`dispatcher.py:952`). Message bodies (`prompts.py:163-166`) and checkpoint markdown (`:222`) are not capped.

### Cadence (how often the meter runs)

| Knob | Default | Effect |
|---|---|---|
| Dispatcher tick | 5 s | No tokens. `config.py:33`, `dispatcher.py:122-132` |
| Chief heartbeat | 10 min | Wakes the chief with an empty news list. `spec.py:130` |
| Routine batch | 5 min | Merges, approvals, handoffs wait while work flows. Urgent news wakes at once. `spec.py:135`, urgent kinds `dispatcher.py:49-57` |
| Chief session length | 6 turns, then a fresh session | `dispatcher.py:851-856`. A resume replays history every tick |
| Chief retry | 60 s after a failed chief run | `dispatcher.py:60`, gate `:818` |
| Stall kill | 15 min with no output and no CPU | `spec.py:147`, `dispatcher.py:328-346`. Status `stalled`, not `failed` |
| Run timeout | 60 min (chief capped at 30) | `spec.py:153`, chief `dispatcher.py:870` |
| Worker turns | 12, then the task fails | `spec.py:150`, `dispatcher.py:693-695` |
| Review turns | 3 with no `swarmctl verdict`, then a new reviewer; after two reviewers, a human | `spec.py:152`, `dispatcher.py:690-692`, `_reroute_review` `:1090` |
| Attempts | 6 | `spec.py:149`. A new attempt is a new assignee or a non-continuing start (`dispatcher.py:754`) |

**Resume rule** (`_task_session`, `dispatcher.py:771-783`): the latest run of this agent on this task that has a `session_id`, is not `failed`, and used the **same** harness, model, and provider. Stalled, timed-out, and killed runs resume. The chief uses the same target check (`dispatcher.py:850`).

On resume, `HarnessAdapter.compose_prompt` (`adapters/base.py:163-166`) sends only the new user text for CLIs without a system-prompt flag (Codex, Hermes, OpenCode, Antigravity). Claude, Grok, and Pi still append the full role instructions on every resume (`adapters/claude.py:40-41`, `grok.py:36-37`, `pi.py:35-36`). Because the prefix is identical each time, those re-sends are cache hits on a warm cache. They are not free on a cold one.

Example project `docs/example.swarm.yaml` is more aggressive than the defaults: heartbeat 8 minutes, stall 12, timeout 40, `max_turns_per_task` 8. It does not set `max_session_turns` or `routine_wake_minutes`, so those stay 6 and 5.

## Harness flags that dominate cost

Swarm passes a full-permission flag and, where the CLI allows it, the role text. It passes no tool allowlist, no MCP config, no skill disable, no reasoning effort, and no isolated config directory. `scrubbed_environ` (`runner.py:33-40`) drops secrets and nesting markers. It leaves `HOME` alone, so each CLI reads the user's real config.

| Harness | What swarm passes | What the CLI still loads | Measured here |
|---|---|---|---|
| Claude | `claude -p … --dangerously-skip-permissions --append-system-prompt` (`adapters/claude.py:27-42`) | User and project settings, skills, plugins, MCP, `CLAUDE.md` | Fixed prefix **≈19.8k tokens** on first request (fixture, above). Skill count and MCP not measured live (that would spend a turn) |
| Grok | `grok -p --permission-mode bypassPermissions --always-approve`, `--rules` = full instructions on every turn (`grok.py:21-38`) | 120 user skills (≈54 KB of descriptions), global `~/.claude/Claude.md` (3,897 B), MCP `aws-mcp`, 3 plugins, 2 hooks (`grok inspect --json`, earlier run). Fixture shows ≈23k cached prefix per request (`grok_messages.jsonl` lines 2, 4) | Partial |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox` (`adapters/codex.py:85-92`). Fresh prompt is instructions + prompt (`base.py:166`). Resume drops instructions | `~/.codex/config.toml` sets `model_reasoning_effort = "medium"` (line 2) and enables at least 8 bundled plugins (lines 170–193), plus MCP servers `node_repl`, `computer-use`, `rea`, `aws-mcp`. Swarm never sets effort or passes `--ignore-user-config` | Config read directly |
| Pi | `--append-system-prompt`, `--approve` (`adapters/pi.py:26-37`) | MCP and extension tools stay on | Not measured |
| Hermes | `hermes -z PROMPT --yolo --accept-hooks` (`adapters/hermes.py:31`). Instructions on fresh sessions only | Default system prompt, skill index, memory, 33 tool schemas | Earlier `hermes prompt-size --json`: ~96 KB fixed (≈24k tokens); skill index 11.7 KB, tool JSON 59.8 KB. Not re-run |
| Antigravity | prompt via `compose_prompt`, `--dangerously-skip-permissions` (`agy.py:33-46`). Instructions prepended on every fresh session | `--disable-slash-commands` exists and is not passed | Not measured |
| OpenCode | `opencode run --format json --auto` (`opencode.py:27-33`) | No tool or MCP flag in the adapter | Not measured |

Flags confirmed against installed `--help` (this machine, 2026-11-29):

- Claude: `--strict-mcp-config` (use only `--mcp-config` servers), `--disable-slash-commands` (disables skills and commands), `--disallowedTools` (deny-list), `--tools` (built-in allowlist), `--effort`, `--autocompact <auto|tokens>` (**minimum 100k tokens**), `--system-prompt-snapshot`, `--exclude-dynamic-system-prompt-sections`.
- Grok: `--no-memory`, `--no-subagents`, `--disable-web-search`, `--tools`, `--max-turns`, `--reasoning-effort`, `--system-prompt-override`.
- Codex: `--ignore-user-config` (drops `config.toml`; auth still uses `CODEX_HOME`), `-c key=value`.
- Pi: `--no-mcp`, `--no-tools`, `--no-builtin-tools`, `--tools` (allowlist), `--no-extensions`.
- Hermes: `-t/--toolsets`.

Claude's `--bare` skips hooks, skills, plugins, MCP, memory, and `CLAUDE.md`. That is what we want for tokens, but it also refuses subscription OAuth (auth is `ANTHROPIC_API_KEY` only, per `claude --help`). The runner removes API keys from the environment. Do not use `--bare` here.

Repo `CLAUDE.md` and `AGENTS.md` are the same 2,900 bytes. Shipping two identical copies is a latent double load for any CLI that reads both.

## Ranked savings

Estimates are judgment, scoped to the swarm's own traffic. The high end is a cold cache (stalls, heartbeats, and non-Claude providers). The low end is a warm Claude cache, where most of the prefix is read at 0.1×.

### 1. Isolate every CLI from user skills, MCP, plugins, and memory — 15–30% cold, 5–10% warm

The fixed prefix is paid on every cold start and every fresh chief session. Claude's ≈20k is the measured example. A large skill list, MCP server, or plugin changes that prefix for every agent.

- Claude: add `--strict-mcp-config` and `--disable-slash-commands`. Add `--disallowedTools` for the subagent tool (confirm its name against the installed CLI first; see item 5). Keep `--tools` unrestricted for workers, which need Bash, Edit, and git.
- Grok: add `--no-memory` and `--disable-web-search` for non-researchers. `--no-subagents` is covered in item 5. Skill count is the largest measured piece; `--system-prompt-override` with a small `--tools` list is the fallback if skills cannot be turned off.
- Codex: add `--ignore-user-config` and verify auth still works. Otherwise drop plugins and MCP per profile with `-p`.
- Pi: `--no-mcp --no-extensions`, and `--tools` as an allowlist for the role.
- Hermes: `-t` with a short toolset list (`hermes.py:31`).
- Antigravity: `--disable-slash-commands` (`agy.py:33-46`).

Risk: medium. Agents lose house skills and MCP that a task might have used. Swarm tasks should be self-contained in the worktree. Keep a researcher escape for web search. Test auth on Codex `--ignore-user-config` and Claude `--strict-mcp-config` before shipping.

### 2. Make the system prefix shareable and byte-stable — 5–15% on cold starts

Today the system prefix is different for every agent and every goal edit. `role_instructions` puts the agent id and goal in the header (`prompts.py:105-107`), and the goal is repeated in the user turn (`:292`). The worktree path also differs per agent.

- Move the agent id and goal out of `role_instructions` into the user turn. Same-role agents then share one prefix in the cache.
- Claude: add `--exclude-dynamic-system-prompt-sections`. Per `claude --help` it moves cwd, env info, memory paths, and git status from the system prompt into the first user message. It applies here because swarm uses `--append-system-prompt`, not `--system-prompt`.
- Leave `--system-prompt-snapshot` at its default (on). It records the prefix on the first request and reuses it on resume. Goal edits mid-session therefore do not reach a resumed Claude chief until the session is recycled, so pair this with item 7.

Risk: low. The goal and agent id still reach the model in the user message. The failure mode is a role that loses its identity line, which the first user message can carry. Verify with the Claude fixture that the first request still shows the instructions.

### 3. Refuse cold resumes of large transcripts — 10–20%

`_task_session` (`dispatcher.py:771-783`) resumes any non-failed run on the same target. A warm resume is cheap on Claude (reads at 0.1×). A **cold** resume rewrites the whole transcript at 2×. By the cost model above, a cold resume costs more than a cold start once its transcript exceeds about 20k tokens.

Concrete rule, which needs the per-run usage from item 0:

- Resume if the cache is still warm (last request under the provider's TTL: 1 hour for Claude as recorded, unknown elsewhere until measured), **or** the transcript is smaller than the fixed prefix.
- Otherwise start fresh and pass the checkpoint that `_save_interrupted_work` already writes (`dispatcher.py:1037-1062`).
- A stall at 15 minutes (`spec.py:147`) is well past a 5-minute TTL, so it is a cold resume on any non-Claude provider.

Risk: medium. A fresh session can redo a finished edit. The checkpoint and git log are the mitigation, and `_commit_wip` (`dispatcher.py:1027-1035`) already commits the work. Keep the session for a succeeded turn that gets a one-line rejection: that case is warm and cheap.

### 4. Set reasoning effort from the tier — 8–15%

`~/.codex/config.toml` sets `model_reasoning_effort = "medium"` (line 2). Every swarm `codex exec` inherits it. Reasoning is output-side, and output is priced higher than input. Set effort per tier: cheap and standard roles `low`, strong `medium`, frontier `high`. Use `codex exec -c model_reasoning_effort=…` (`adapters/codex.py:85-92`), `claude --effort` (`adapters/claude.py:27-42`), and `grok --reasoning-effort` (`grok.py:21-38`). The tier lives on `RoleSpec` (`spec.py:69-86`).

Risk: low on cheap work. Medium if a "standard" task is actually hard. The chief already has the policy "use the cheapest tier that can do the job" (`prompts.py:90-92`), and the CLI default overrides it on Codex today.

### 5. Turn off nested subagents — 5–12%

Swarm is already the supervisor. A subagent starts a new context from scratch and does a full read. Grok has `--no-subagents`. Claude has `--disallowedTools` (its subagent tool name must be confirmed, since it may be `Task` or `Agent` depending on the version). Neither adapter sets it. An earlier source cites about 2% of a 5-hour Claude window per subagent call, but that is one account and not verified here.

Risk: low. A task that truly needs a subagent can shell out. The chief is the one that should fan out (`prompts.py:86-98`).

### 6. Review: one verdict turn, a capped diff, no second full-tree read — 8–15%

`review_prompt` (`prompts.py:233-241`) includes `git diff --stat` and then orders a full `git diff ${base}...HEAD`, a build, and tests. That diff enters the session. The nudge (`prompts.py:245-254`, sent at `dispatcher.py:722-723`) resumes the same session. On a warm cache the nudge is cheap. The costly case is a reviewer that writes its verdict in prose: the swarm retries up to `max_review_turns` of 3 (`spec.py:152`), then `_reroute_review` (`dispatcher.py:1090`) starts a **new** reviewer on a cold session and repeats the diff.

- Inject a capped unified diff (about 400 lines) and say an uncapped `git diff` is only needed if the stat was truncated.
- Keep the stat complete. Truncate hunks, not paths.
- Consider `max_review_turns` 2 so a cold reroute happens sooner, and keep `policy.checks` running on every review.

Risk: medium. A truncated diff can hide a bug. The stat and checks are the mitigation.

### 7. Chief: fresh session more often, slower heartbeat — 3–8%

The board digest is a complete picture (`prompts.py:269-298`, built at `dispatcher.py:839`). Resuming the chief replays its history each tick (`dispatcher.py:851-856`). Injected user text alone grows about 7.6 KB per turn, so turn 6 is about 46 KB before tool results. On a warm cache that is cheap; after a cold tick it is not, and the chief ticks on a 10-minute heartbeat.

- Lower `max_session_turns` from 6 to 3, or set it to 1 if item 3 is not yet live. The code path exists.
- Raise `heartbeat_minutes` (10) and `routine_wake_minutes` (5) to 20 and 15 (`spec.py:130-135`). Urgent kinds stay immediate (`dispatcher.py:49-57`).
- Give the chief Bash limited to `swarmctl` and read-only git, so a tick cannot `cat` the repo.

Risk: low for session length; the prompt already tells the chief the digest is enough. Medium for a longer heartbeat: a stuck worker waits longer for a re-plan. The 15-minute stall kill still requeues without the chief (`dispatcher.py:328`).

### 8. Auto-compact long runs and cap Grok turns — 5–10%

Most tokens are not the swarm prompt. They are the read, grep, and test loop **inside one** CLI process. Claude's `--autocompact` minimum is 100k tokens, so it only helps runs that have already grown large; use `auto` for worker roles. Grok's `--max-turns` (`grok.py:21-38`) caps a confused agent's loop before the 60-minute timeout (`spec.py:153`). Neither flag is set today.

Risk: medium. Compaction can drop a path or test name the agent needed. Leave it off for the verifier, or set it high enough that a normal review fits under the threshold.

### 9. Cap handoff and dependency text; stop sending git progress twice — 2–6%

Steady state this is small. It spikes when quota failover rewrites many tasks, because each new agent gets a handoff (`dispatcher.py:731-732`).

- Dependency summaries are 6,000 characters **each**, with no count limit (`prompts.py:195`). Cap the count at 3 and each at about 1,500 characters.
- A synthesized checkpoint already embeds the git progress (`dispatcher.py:1049-1060`). `handoff_briefing` then appends progress again (`prompts.py:221-225`, `_handoff_briefing` at `dispatcher.py:794`). Drop one.
- Message bodies are uncapped (`prompts.py:163-166`). Cap them like news (400 characters, `dispatcher.py:952`).
- `git log` and `git diff --stat` are uncapped (`gitops.py:105-115`). Cap lines.

Risk: low. The branch is still there to read. The failure mode is a handoff that drops the one file that mattered; a complete stat with truncated hunks keeps every path visible.

### 10. Take `swarmctl status` out of the worker preamble — 2–5%

`_CTL` (`prompts.py:10-17`) is shared by every role and includes `swarmctl status`. That prints the board digest, which the chief already has. Its output stays in the session and is replayed on resume. Workers already receive their messages in the prompt (`prompts.py:163-166`, `dispatcher.py:718`).

Leave `status` on the chief command list (`prompts.py:25-37`). Give workers `checkpoint`, `done`, and `fail` only (`_WORKER_CTL`, `:19-23`).

Risk: low. A curious worker that wants the rest of the swarm's state can ask the chief. It does not need the digest to finish its task.

## Before any change: measure

Two gaps block confirming the percentages above.

- **Per-run usage is dropped.** `ClaudeAdapter._result` (`adapters/claude.py:82-91`) keeps `cost_usd`, `session_id`, and text. It drops the `usage` object, which the Claude result event already carries (fixture `claude.jsonl` line 8: input, cache-creation split 5m/1h, cache-read, output). Store that per run. Item 3 needs it, and so does any real measurement. Grok's fixture carries the same fields (`grok_messages.jsonl` line 5). Codex reports `usage` on its `turn.completed` event (`codex.jsonl` line 6), with cached input split out.
- **No TTL data for non-Claude providers.** Read the cache-read and cache-write fields for Codex, Grok, and Hermes over a stall and see whether a 5-minute or 15-minute gap goes cold.

Injected text, no model call:

```bash
PYTHONPATH=server server/.venv/bin/python - <<'PY'
from swarm.spec import ProjectSpec
from swarm import prompts
spec = ProjectSpec.from_yaml(open("docs/example.swarm.yaml").read())
print(len(prompts.role_instructions(spec, "chief", "chief", "demo.chief").encode()))
PY
```

Harness prefix, no model call: `hermes prompt-size --json`, `grok inspect --json` (count skills and sum description lengths; list `mcpServers`). Do not run `claude -p` or `codex exec` to count. Those spend the window this audit is trying to save.

## What not to bother with first

- Rewriting the worker body copy. It is about 500 tokens against a 20k+ fixed prefix.
- The 5-second dispatcher loop. It does not call a model.
- Caching the board. It is already in the user message, so it is the volatile side. The real problem is the goal and agent id in the **system** side (item 2).
- `--bare` on Claude, for the auth reason above.

## Sources

- This repo: `server/swarm/prompts.py`, `dispatcher.py`, `runner.py`, `adapters/*.py`, `spec.py`, `board.py`, `gitops.py`, `config.py`, `docs/example.swarm.yaml`, `server/tests/fixtures/`.
- Installed CLIs on this machine: `claude --help`, `codex exec --help`, `grok --help`, `pi --help`, `hermes --help`, `grok inspect --json` and `hermes prompt-size --json` (earlier run, not re-run here).
- [Claude prompt caching docs](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) (default 5-minute TTL, 1-hour option, 0.1× read, 1.25× and 2× writes).
- [Claude Code usage limits](https://limitcast.dev/blog/claude-code-usage-limits/) (cache-read weight vs fresh tokens, one account; indicative only).
- [Headless MCP token blowups and `--strict-mcp-config`](https://verboo.ai/en/blog/claude-code-print-mcp-tokens) (third-party, not verified here).
- [Claude usage and length limits](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) (5-hour and weekly windows are shared across Claude surfaces).
