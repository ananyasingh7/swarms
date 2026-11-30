# ABOUTME: Pins the board digest: caps on closed tasks, idle agents collapsed to one line,
# ABOUTME: healthy quota omitted, and every actionable item (unassigned, failed, quota) kept.
from swarm import board
from swarm.quota import AccountHealth


def _task(i: int, status: str = "done", summary: str = "") -> dict:
    return {
        "id": f"t_{i:03d}",
        "status": status,
        "title": f"title {i}",
        "summary": summary,
        "review_notes": None,
        "assignee": None,
        "tier": None,
        "review_of": None,
        "role": None,
        "depends_on": [],
        "turns": 1,
    }


def _digest(tasks: list[dict]) -> str:
    return board.digest([], tasks, {}, lambda _a: "acct", [])


def test_constants_match_spec():
    assert board.CLOSED_SHOWN == 4
    assert board.CLOSED_NOTE_CHARS == 80


def test_only_last_closed_tasks_shown():
    tasks = [_task(i, summary=f"note {i}") for i in range(20)]
    text = _digest(tasks)
    shown = [line for line in text.splitlines() if line.startswith("- t_")]
    assert len(shown) == board.CLOSED_SHOWN
    assert shown[0].startswith("- t_016 ")
    assert shown[-1].startswith("- t_019 ")
    assert "t_015" not in text


def test_closed_note_truncated_to_cap():
    long_note = "x" * 500
    text = _digest([_task(1, summary=long_note)])
    line = next(line for line in text.splitlines() if line.startswith("- t_001"))
    note = line.split("' ", 1)[1]
    assert note == "x" * board.CLOSED_NOTE_CHARS


def test_open_tasks_unaffected_by_closed_cap():
    open_task = _task(99, status="running")
    tasks = [_task(i) for i in range(10)] + [open_task]
    text = _digest(tasks)
    assert "- t_099 [running]" in text


def _agent(i: int, status: str = "idle", **extra) -> dict:
    row = {
        "id": f"demo.w-{i}",
        "kind": "work",
        "role": "dev",
        "status": status,
        "harness": "claude",
        "model": "sonnet",
        "provider": None,
        "swap_reason": None,
    }
    row.update(extra)
    return row


def test_idle_agents_collapse_into_one_line():
    agents = [_agent(i) for i in range(5)]
    text = board.digest(agents, [], {}, lambda _a: "acct", [])
    agent_lines = text.split("\n\nTasks:")[0].splitlines()[1:]
    assert len(agent_lines) == 1
    assert agent_lines[0].startswith("- idle (5): ")
    assert "demo.w-4 role=dev claude:sonnet" in agent_lines[0]


def test_busy_agent_keeps_its_own_line():
    agents = [_agent(1), _agent(2, status="running")]
    runs = [{"agent_id": "demo.w-2", "task_id": "t_9", "kind": "work"}]
    text = board.digest(agents, [], {}, lambda _a: "acct", runs)
    assert "quota=" not in text  # healthy accounts carry no quota text
    assert "- demo.w-2 role=dev claude:sonnet running working on t_9" in text
    assert "- idle (1): demo.w-1 " in text


def test_healthy_quota_is_omitted_but_alerts_are_kept():
    agents = [_agent(1, status="running"), _agent(2, status="running")]
    health = {
        "ok": AccountHealth("ok", "healthy", 12.0, None, ""),
        "spent": AccountHealth("spent", "exhausted", 100.0, None, "out"),
    }
    accounts = {"demo.w-1": "ok", "demo.w-2": "spent"}
    text = board.digest(agents, [], health, lambda a: accounts[a["id"]], [])
    assert "quota=ok" not in text
    assert "12%" not in text
    assert "quota=spent exhausted 100%" in text


def test_unassigned_open_task_is_kept():
    task = _task(1, status="ready")
    task["assignee"] = None
    text = _digest([task])
    assert "UNASSIGNED (assign it)" in text


def test_failed_task_kept_past_closed_cap():
    tasks = [_task(0, status="failed", summary="boom")] + [_task(i) for i in range(1, 8)]
    text = _digest(tasks)
    assert "- t_000 [failed] 'title 0' boom" in text
    assert "t_001" not in text


def test_open_tasks_capped_with_more_count():
    tasks = [_task(i, status="ready") for i in range(40)]
    text = _digest(tasks)
    shown = [line for line in text.splitlines() if line.startswith("- t_") and "[ready]" in line]
    assert len(shown) == board.OPEN_SHOWN
    assert "- +10 more open (10 ready)" in text
    assert "t_039" not in text


def test_running_and_ready_listed_before_review():
    tasks = [_task(i, status="review") for i in range(35)] + [
        _task(100, status="running"),
        _task(101, status="ready"),
    ]
    text = _digest(tasks)
    assert "- t_100 [running]" in text
    assert "- t_101 [ready]" in text
    assert "t_000 [review]" in text
    assert "t_034" not in text
    assert "- +7 more open (7 review)" in text
