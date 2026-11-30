# ABOUTME: Plain-text board digest (agents, quota health, tasks) shared by the chief's prompt
# ABOUTME: and `swarmctl status`, so every agent sees the same picture of the swarm.
from __future__ import annotations

from swarm.quota import AccountHealth

_OPEN = ("ready", "running", "review", "approved", "merging")
CLOSED_SHOWN = 6
CLOSED_NOTE_CHARS = 100


def target_label(row: dict) -> str:
    label = f"{row['harness']}:{row['model'] or 'default'}"
    return f"{label} ({row['provider']})" if row.get("provider") else label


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
    for agent in agents:
        if agent["status"] == "stopped":
            continue
        account = account_of(agent)
        state = health.get(account)
        quota = f"{account} {state.status}" if state else account
        if state and state.used_pct is not None:
            quota += f" {state.used_pct:.0f}%"
        run = running_by_agent.get(agent["id"])
        doing = f" working on {run['task_id'] or run['kind']}" if run else ""
        swapped = f" [swapped: {agent['swap_reason']}]" if agent.get("swap_reason") else ""
        tier = f" tier={tier_of(agent)}" if tier_of and agent["kind"] != "chief" else ""
        lines.append(
            f"- {agent['id']} role={agent['role']}{tier} {target_label(agent)} quota={quota} "
            f"{agent['status']}{doing}{swapped}"
        )
    lines.append("\nTasks:")
    open_tasks = [task for task in tasks if task["status"] in _OPEN]
    closed = [task for task in tasks if task["status"] not in _OPEN]
    for task in open_tasks:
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
    if not open_tasks:
        lines.append("- (no open tasks)")
    for task in closed[-CLOSED_SHOWN:]:
        note = (task.get("summary") or task.get("review_notes") or "")[:CLOSED_NOTE_CHARS]
        note = note.replace("\n", " ")
        lines.append(f"- {task['id']} [{task['status']}] '{task['title']}' {note}")
    return "\n".join(lines)
