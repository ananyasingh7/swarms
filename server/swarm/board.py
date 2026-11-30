# ABOUTME: Plain-text board digest (agents, quota health, tasks) shared by the chief's prompt
# ABOUTME: and `swarmctl status`, so every agent sees the same picture of the swarm.
from __future__ import annotations

from swarm.quota import AccountHealth

_OPEN = ("ready", "running", "review", "approved", "merging")
CLOSED_SHOWN = 4
CLOSED_NOTE_CHARS = 80
# Open tasks listed in full; the rest are counted. Running and ready work is listed first.
OPEN_SHOWN = 30
_OPEN_RANK = {"running": 0, "ready": 1}
# Failed tasks stay visible for this many recent closed tasks, even past CLOSED_SHOWN.
FAILED_LOOKBACK = 20


def target_label(row: dict) -> str:
    label = f"{row['harness']}:{row['model'] or 'default'}"
    return f"{label} ({row['provider']})" if row.get("provider") else label


def _quota(account: str, state: AccountHealth | None) -> str:
    """Quota text only when it needs attention; a healthy account is the default and is omitted."""
    if state is None or state.status == "healthy":
        return ""
    pct = f" {state.used_pct:.0f}%" if state.used_pct is not None else ""
    return f" quota={account} {state.status}{pct}"


def digest(
    agents: list[dict],
    tasks: list[dict],
    health: dict[str, AccountHealth],
    account_of,
    active_runs: list[dict],
    tier_of=None,
) -> str:
    running_by_agent = {run["agent_id"]: run for run in active_runs}
    lines = ["Agents:"]
    idle: list[str] = []
    for agent in agents:
        if agent["status"] == "stopped":
            continue
        account = account_of(agent)
        run = running_by_agent.get(agent["id"])
        tier = f" tier={tier_of(agent)}" if tier_of and agent["kind"] != "chief" else ""
        ident = f"{agent['id']} role={agent['role']}{tier} {target_label(agent)}"
        quota = _quota(account, health.get(account))
        if agent["status"] == "idle" and run is None and not agent.get("swap_reason") and not quota:
            idle.append(ident)
            continue
        doing = f" working on {run['task_id'] or run['kind']}" if run else ""
        swapped = f" [swapped: {agent['swap_reason']}]" if agent.get("swap_reason") else ""
        lines.append(f"- {ident}{quota} {agent['status']}{doing}{swapped}")
    if idle:
        lines.append(f"- idle ({len(idle)}): " + "; ".join(idle))
    lines.append("\nTasks:")
    open_all = [task for task in tasks if task["status"] in _OPEN]
    # Stable sort: within a rank, tasks keep their creation order.
    open_tasks = sorted(open_all, key=lambda task: _OPEN_RANK.get(task["status"], 2))
    closed = [task for task in tasks if task["status"] not in _OPEN]
    for task in open_tasks[:OPEN_SHOWN]:
        deps = f" depends_on={','.join(task['depends_on'])}" if task["depends_on"] else ""
        if task["assignee"]:
            who = f" assignee={task['assignee']}"
        elif task.get("tier"):
            who = f" tier={task['tier']} (any free agent)"
        elif task.get("review_of"):
            who = " (reviewer picked automatically)"
        elif task["role"]:
            who = f" role={task['role']}"
        else:
            who = " UNASSIGNED (assign it)"
        lines.append(
            f"- {task['id']} [{task['status']}] '{task['title']}'{who}{deps} turns={task['turns']}"
        )
    if not open_all:
        lines.append("- (no open tasks)")
    if len(open_tasks) > OPEN_SHOWN:
        counts: dict[str, int] = {}
        for task in open_tasks[OPEN_SHOWN:]:
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        by_status = ", ".join(f"{n} {status}" for status, n in counts.items())
        lines.append(f"- +{len(open_tasks) - OPEN_SHOWN} more open ({by_status})")
    recent = closed[-FAILED_LOOKBACK:]
    last = {task["id"] for task in closed[-CLOSED_SHOWN:]}
    for task in recent:
        if task["id"] not in last and task["status"] != "failed":
            continue
        note = (task.get("summary") or task.get("review_notes") or "")[:CLOSED_NOTE_CHARS]
        note = note.replace("\n", " ")
        lines.append(f"- {task['id']} [{task['status']}] '{task['title']}' {note}".rstrip())
    return "\n".join(lines)
