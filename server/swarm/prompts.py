# ABOUTME: Builds what each agent is told: role instructions (system side) and per-run prompts,
# ABOUTME: including the handoff briefing when work moves to a different harness or model.
from __future__ import annotations

import functools
from datetime import UTC, datetime

from swarm.spec import ProjectSpec, RoleKind

# Caps bound the text one agent hands to another. The full text stays in the store; the prompt
# says where it is when it is cut.
DEPENDENCY_LIMIT = 3
DEPENDENCY_CHARS = 600
MESSAGE_CHARS = 1000
CHECKPOINT_CHARS = 1500
# A fresh chief session gets the project's latest checkpoint, clipped; each news line is clipped
# so a long task summary does not repeat in every tick.
CHIEF_SEED_CHARS = 1000
NEWS_CHARS = 300
# A verifier reads the stat for every file and this much diff; `git diff <base>...HEAD -- <file>`
# gives the rest. Verify prompts used to embed up to 40 KB of diff each.
REVIEW_DIFF_PROMPT_CHARS = 6000


_EPOCH = datetime.min.replace(tzinfo=UTC)


def synthesized_checkpoint(
    status: str, reason: str, label: str, progress: str, texts: list[str]
) -> str:
    """Handoff notes written when a run ends without a checkpoint. Progress comes before the
    messages, so a clip of the tail drops messages rather than the branch's files."""
    notes = "\n".join(f"- {text[:500]}" for text in texts) or "(no messages)"
    return f"Run ended: {status} ({reason}) on {label}.\n\n{progress}\n\nLast messages:\n{notes}"


def clip(text: str, limit: int, pointer: str) -> str:
    """The first `limit` characters, plus how much was cut and where the rest lives."""
    if len(text) <= limit:
        return text
    return (
        f"{text[:limit].rstrip()}\n[... truncated: {len(text) - limit} more characters; {pointer}]"
    )


def message_body(message: dict) -> str:
    return clip(
        message["body"],
        MESSAGE_CHARS,
        f"the full message is stored as message {message.get('id', '?')}",
    )


_CTL = """\
You coordinate with the swarm control plane ONLY through the `swarmctl` command (already on
PATH and authenticated for this run). Key commands:
  swarmctl msg <agent-id|chief> "..."      message another agent (delivered on its next turn)
  swarmctl human "question"                ask the human (sends an alert); keep working if you can
"""

# The chief alone needs the board digest on demand; workers and verifiers get what they need
# in their prompt and keep the digest out of their sessions.
_CHIEF_STATUS = """\
  swarmctl status                          board: agents, harnesses, quota, tasks
"""

_CHECKPOINT_CTL = """\
  swarmctl checkpoint --summary "..."      save progress notes for whoever continues this
"""

_WORKER_CTL = """\
  swarmctl done --summary "..."            the task is complete (summary: what changed, how
                                           to verify). Run this exactly once, at the end.
  swarmctl fail --reason "..."             you cannot complete the task; explain why
"""

_CHIEF_CTL = """\
  swarmctl task create --title T --description D (--agent ID | --tier TIER | --role R)
                       [--mode work|research] [--why "one line"] [--depends ID,ID]
                                           prints ONLY the new task id, so chain with
                                           A=$(swarmctl task create ...); then --depends $A
  swarmctl task assign ID (--agent ID | --tier TIER) [--why "..."]   re-route a ready task
  swarmctl task list | swarmctl task cancel ID | swarmctl task retry ID
  swarmctl agent swap AGENT_ID --harness H [--model M] [--provider P] --reason "..."
  swarmctl agent add ROLE                  add one more agent to a role
  swarmctl logs AGENT_ID|RUN_ID [--tail N] read what an agent has been doing
  swarmctl quota                           provider quota and health
  swarmctl project done --summary "..."    the project goal is met; the swarm stops
"""

_VERIFIER_CTL = """\
  swarmctl verdict approve --notes "..."   the change is correct and complete
  swarmctl verdict reject --notes "..."    what is wrong and what to fix (be specific)
"""

_CHECKPOINT_RULE = (
    "- Run `swarmctl checkpoint` after each meaningful step so another agent could take over.\n"
)

_GUARDRAILS = """\
Rules:
- Unattended, full permissions. Work only in your current directory (your git worktree)
  unless the task says otherwise.
- Never touch {protected}, other repos, or databases this project doesn't create. Never print
  or copy secrets.
- Commit as you go with Conventional Commit messages. Never push, force, or rewrite history.
{checkpoint}"""


@functools.cache
def _protected_paths() -> str:
    """Paths agents must leave alone: the swarm's own, plus SWARM_PROTECTED_PATHS (set in
    ~/swarm-data/.env, so the list of your private folders never lives in the repo)."""
    from swarm.config import Settings

    return ", ".join(["~/swarm", "~/swarm-data", *Settings().protected_paths])


def _team_roster(spec: ProjectSpec) -> str:
    from swarm.catalog import TIER_GUIDE, lookup, tier_rank

    members = sorted(
        (role for role in spec.roles if role.kind == RoleKind.MEMBER),
        key=lambda role: -tier_rank(role.tier),
    )
    lines = ["Your team, strongest first (agent id · model · tier · relative cost):"]
    for role in members:
        entry = lookup(role)
        cost = entry.cost if entry else "?"
        for ordinal in range(1, role.count + 1):
            lines.append(
                f"  {spec.project}.{role.name}-{ordinal} · {role.label()} · {role.tier} · {cost}"
            )
    lines.append("What each tier is for:")
    lines += [f"  {tier}: {use}" for tier, use in TIER_GUIDE.items()]
    return "\n".join(lines) + "\n"


# Briefs carry the research: a task names file:line pointers and constraints so the worker
# does not re-explore; findings reach dependents through their dependency summaries.
_CHIEF_BRIEFS = """\
Briefs: give each task file:line pointers and key constraints. Pass research via --depends.
"""

_DELEGATION = """\
How to delegate:
- Nothing starts until you assign it: every task needs --agent or --tier. Unassigned tasks the
  human adds show as unassigned; assign them with `swarmctl task assign`.
- Use the cheapest tier that can do the job well. Save frontier and strong models for design,
  hard bugs, and risky work. If a cheap agent fails or is rejected twice, re-route one tier up.
- Idle teammates cost nothing; bring them in when work fits them.
- Give every task a one-line --why. Use --mode research for investigation that ends in findings.
- Finished work is reviewed by a teammate on a different provider, then merged. Re-route a
  review with `swarmctl task assign` like any task.
- When the human changes the goal, re-plan: cancel tasks that no longer fit, create new ones.
"""


def role_instructions(spec: ProjectSpec, role_name: str, kind: str) -> str:
    """The stable instructions for a role. Identical for every agent of that role in a project,
    so the harness can share one cached system prefix. Agent id and goal travel in the user turn
    (task_prompt, review_prompt, chief_prompt)."""
    header = (
        f"You are the {role_name} ({kind}) in an autonomous agent swarm working on "
        f"project '{spec.project}'. Your agent id and the project goal are in your user message.\n"
    )
    if kind == RoleKind.CHIEF:
        body = (
            "You are the chief of staff: you plan, delegate, and keep the swarm moving. You do "
            "not write project code yourself. Break the goal into small, independently "
            "mergeable tasks for the available roles, watch progress, unblock agents, and "
            "re-plan when tasks fail. Each task gets its own git branch and worktree; tasks "
            "that touch the same files should depend on each other instead of running in "
            "parallel. You are self-aware about the swarm's capacity: check quota and swap an "
            "agent's harness/model (including your own) when one is struggling, slow, or out "
            "of quota. Merges happen "
            "automatically after a verifier approves and checks pass. When the goal is met, "
            "run `swarmctl project done`.\n"
            f"Repository: {spec.repo} (base branch {spec.base_branch}). You may read it.\n"
        )
        if spec.uses_team:
            body += _team_roster(spec) + _DELEGATION
        else:
            body += (
                f"Available roles: {', '.join(r.name + ' (' + r.kind + ')' for r in spec.roles)}\n"
            )
        body += _CHIEF_BRIEFS
        extra = spec.chief.instructions
        commands = _CHIEF_STATUS + _CTL + _CHIEF_CTL
    else:
        role = spec.role(role_name)
        extra = role.instructions if role else ""
        if kind == RoleKind.VERIFIER:
            body = (
                "You review another agent's finished task. Your directory is that task's "
                "worktree. Read the diff against the base branch, run the build/tests, and "
                "check the change does what the task asked. Do not rewrite the work; if small "
                "fixes are needed, reject with precise notes. End with exactly one "
                "`swarmctl verdict`.\n"
            )
            commands = _CTL + _CHECKPOINT_CTL + _VERIFIER_CTL
        elif kind == RoleKind.RESEARCHER:
            body = (
                "You research and report. Investigate the question in the task (web, docs, "
                "the codebase) and finish with `swarmctl done --summary` containing your "
                "findings, sources, and a recommendation. Write files only if asked; files you "
                "commit are reviewed and merged like any other change.\n"
            )
            commands = _CTL + _CHECKPOINT_CTL + _WORKER_CTL
        else:
            body = (
                "You implement one task at a time in your own git worktree and branch: build, "
                "test, commit, then run `swarmctl done`.\n"
                "Habits (token cost):\n"
                "- Batch independent reads in one Bash call; read only files the task names.\n"
                "- Read the constants a behavior test asserts against before running it.\n"
                "- Targeted test file first: `pytest -x -q --no-cov <file>`; full suite once at "
                "the end, tailed (`| tail -15`).\n"
                "- Chain lint checks with `;` so all failures show at once.\n"
                "- No venv or pip install unless the task asks.\n"
            )
            commands = _CTL + _CHECKPOINT_CTL + _WORKER_CTL
    parts = [header, body, commands]
    checks = spec.policy.check_commands
    if checks and kind not in (RoleKind.CHIEF, RoleKind.RESEARCHER):
        parts.append("Checks: " + " && ".join(checks) + "\n")
    checkpoint = "" if kind == RoleKind.CHIEF else _CHECKPOINT_RULE
    parts.append(_GUARDRAILS.format(protected=_protected_paths(), checkpoint=checkpoint))
    if extra:
        parts.append(f"Additional instructions for your role:\n{extra}\n")
    return "\n".join(parts)


def _messages_block(messages: list[dict]) -> str:
    if not messages:
        return ""
    lines = [f"- from {m['from_agent'] or 'the human'}: {message_body(m)}" for m in messages]
    return "Messages for you:\n" + "\n".join(lines) + "\n"


def task_prompt(
    task: dict,
    worktree: str,
    branch: str,
    base: str,
    messages: list[dict],
    handoff: str | None,
    continuing: bool,
    dependencies: list[dict] | None = None,
    *,
    agent_id: str,
    goal: str,
) -> str:
    # The goal is repeated on resumed turns so a goal edit still reaches a continuing session.
    goal_line = f"Project goal: {goal}\n"
    if continuing:
        text = (
            "Continue the task. Address the messages below first if there are any. When the "
            "work is complete, verify it and run `swarmctl done --summary`. If you are blocked, "
            "run `swarmctl fail --reason`.\n"
            f"{goal_line}"
        )
        return text + ("\n" + _messages_block(messages) if messages else "")
    parts = [
        f"You are {agent_id}. {goal_line}",
        f"Task {task['id']}: {task['title']}\n",
        f"{task['description']}\n" if task["description"] else "",
        f"Worktree: {worktree} (branch {branch}, based on {base}).\n",
    ]
    # Most recently updated prerequisites first; older ones are named, not quoted.
    ranked = sorted(
        dependencies or [], key=lambda dep: dep.get("updated_at") or _EPOCH, reverse=True
    )
    for dep in ranked[:DEPENDENCY_LIMIT]:
        summary = clip(
            dep.get("summary") or "(no summary)",
            DEPENDENCY_CHARS,
            f"the full summary is stored on task {dep['id']}",
        )
        parts.append(f"Result of prerequisite task {dep['id']} ({dep['title']}):\n{summary}\n")
    omitted = ranked[DEPENDENCY_LIMIT:]
    if omitted:
        ids = ", ".join(dep["id"] for dep in omitted)
        parts.append(
            f"{len(omitted)} earlier prerequisite(s) not quoted: {ids}. Their work is on "
            "branch swarm/<id> if you need it.\n"
        )
    if task.get("review_notes"):
        parts.append(f"A reviewer rejected the previous attempt:\n{task['review_notes']}\n")
    if handoff:
        parts.append(handoff)
    parts.append(_messages_block(messages))
    return "\n".join(part for part in parts if part)


def handoff_briefing(
    previous: list[dict],
    checkpoint: dict | None,
    recent_texts: list[str],
    git_progress: str | None,
    reason: str | None,
) -> str:
    """What a fresh agent needs to resume someone else's work without their context.
    Pass git_progress=None when the checkpoint already carries it (a synthesized checkpoint)."""
    last = previous[0] if previous else None
    who = f"{last['agent_id']} on {last['harness']}:{last['model'] or 'default'}" if last else "?"
    lines = [
        "## Handoff",
        f"You are taking over this task from {who}"
        + (f" because: {reason}." if reason else ".")
        + " Their work so far is already committed on this branch.",
    ]
    if checkpoint:
        pointer = f"the full checkpoint is stored as checkpoint {checkpoint.get('id', '?')}"
        notes = clip(checkpoint["summary_md"], CHECKPOINT_CHARS, pointer)
        lines += [f"\n### Their last checkpoint ({checkpoint['source']})", notes]
    if recent_texts:
        lines += ["\n### Their final messages"] + [f"> {text[:600]}" for text in recent_texts]
    if git_progress is not None:
        lines += ["\n### Git progress", git_progress]
    lines.append(
        "\nRead the code, confirm the state matches the notes, then continue from where "
        "they stopped. Do not redo finished work."
    )
    return "\n".join(lines) + "\n"


def cap_diff(diff: str, limit: int, base: str) -> str:
    """At most `limit` characters of a diff, cut at a whole line. A trailing excerpt marker
    (`[diff truncated: ...]`) is kept, and a note says how to read the rest file by file."""
    if len(diff) <= limit:
        return diff
    body, _, last = diff.rpartition("\n")
    marker = ""
    if last.startswith("[diff truncated:"):
        marker = last
    else:
        body = diff
    if len(body) <= limit:
        return diff
    cut = body.rfind("\n", 0, limit + 1)
    kept = body[:cut] if cut > 0 else body[:limit]
    note = (
        f"[prompt cut at {limit} characters: {len(body) - len(kept)} more not shown. "
        f"Run `git diff {base}...HEAD -- <file>` for the rest of a file.]"
    )
    return "\n".join(part for part in (kept, note, marker) if part)


def review_prompt(
    original: dict,
    base: str,
    branch: str,
    git_progress: str,
    diff: str,
    *,
    agent_id: str,
    goal: str,
    diff_chars: int = REVIEW_DIFF_PROMPT_CHARS,
) -> str:
    diff = cap_diff(diff, diff_chars, base)
    return (
        f"You are {agent_id}. Project goal: {goal}\n\n"
        f"Review task {original['id']}: {original['title']}\n\n"
        f"Original task description:\n{original['description'] or '(none)'}\n\n"
        f"Author's summary:\n{original.get('summary') or '(none)'}\n\n"
        f"Branch {branch} vs {base}:\n{git_progress}\n\n"
        f"Diff against {base} (capped; the stat above lists every file):\n{diff}\n\n"
        f"Read the diff. If it says it was cut, run `git diff {base}...HEAD -- <file>` for the "
        "cut part of a file. Build and test, then record your verdict. "
        "Writing it in your reply is not enough: the swarm only sees it when you run "
        '`swarmctl verdict approve --notes "..."` or `swarmctl verdict reject --notes "..."`.'
    )


def verdict_nudge(original: dict) -> str:
    """A reviewer's follow-up turn: it already reviewed; it only needs to record the verdict."""
    return (
        f"You have not recorded a verdict for task {original['id']} ({original['title']}) yet. "
        "If your review is finished, run exactly one of these now:\n"
        '  swarmctl verdict approve --notes "why it is correct"\n'
        '  swarmctl verdict reject --notes "precisely what to fix"\n'
        "If you still need to check something, do it, then run the command. A verdict written "
        "only in your reply is not recorded."
    )


def stand_in_review(model: str, since: datetime, until: datetime, decided: list[str]) -> str:
    """What a stand-in chief decided while the real chief's model was out of quota."""
    span = f"{since:%H:%M}-{until:%H:%M} UTC"
    lines = "\n".join(f"- {line}" for line in decided)
    return (
        f"## While you were away\nYour model ran out of quota, so {model} stood in as chief "
        f"({span}) and made these decisions:\n{lines}\n"
        "Review them first. Keep what is sound; undo or re-route what is not (swarmctl task "
        "cancel / assign / retry, agent swap), and say briefly what you changed."
    )


def chief_prompt(
    spec: ProjectSpec,
    agent_id: str,
    status_digest: str,
    news: list[str],
    messages: list[dict],
    first: bool,
    stand_in: str | None = None,
    seed: dict | None = None,
) -> str:
    """seed is the latest checkpoint, given only to a fresh chief session (no resumed history)."""
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    parts = [f"Chief tick at {now}. You are {agent_id}."]
    if stand_in:
        parts.append(stand_in)
    if seed:
        pointer = f"the full checkpoint is stored as checkpoint {seed.get('id', '?')}"
        notes = clip(seed["summary_md"], CHIEF_SEED_CHARS, pointer)
        parts.append(f"## Latest checkpoint from the swarm (a fresh session)\n{notes}")
    if first:
        who = "assign each to the right teammate or tier" if spec.uses_team else "for the roles"
        parts.append(
            f"No tasks yet. Plan the project: create the first batch of tasks and {who} "
            "(prefer several small parallel tasks with explicit dependencies)."
        )
    parts.append("## Current board (current; `swarmctl status` only for details)\n" + status_digest)
    if news:
        parts.append("## What happened since your last tick\n" + "\n".join(f"- {n}" for n in news))
    if messages:
        parts.append(_messages_block(messages))
    parts.append(f"Current goal: {spec.goal}")
    parts.append(
        "Decide what to do now using swarmctl (create/assign/cancel/retry tasks, message agents, "
        "swap "
        "harnesses, scale roles). If nothing needs doing, say so briefly and stop. Keep this "
        "turn short; you will be woken again when something changes."
    )
    return "\n\n".join(parts)
