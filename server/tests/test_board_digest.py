# ABOUTME: Pins the board digest caps: only the last CLOSED_SHOWN closed tasks appear,
# ABOUTME: each with at most CLOSED_NOTE_CHARS characters of note.
from swarm import board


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
    assert board.CLOSED_SHOWN == 6
    assert board.CLOSED_NOTE_CHARS == 100


def test_only_last_closed_tasks_shown():
    tasks = [_task(i, summary=f"note {i}") for i in range(20)]
    text = _digest(tasks)
    shown = [line for line in text.splitlines() if line.startswith("- t_")]
    assert len(shown) == board.CLOSED_SHOWN
    assert shown[0].startswith("- t_014 ")
    assert shown[-1].startswith("- t_019 ")
    assert "t_013" not in text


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
