# ABOUTME: Board and chief digest callers read task summaries, not full rows. These tests pin that the
# ABOUTME: summary rows omit the heavy text, and that the digest renders exactly as it did from full rows.
from swarm.board import CLOSED_NOTE_CHARS, digest


async def _project_with_tasks(store):
    await store.create_project("demo", {}, "")
    done = await store.create_task(
        "demo", "shipped", "builder", description="x" * 5000, status="done"
    )
    await store.update_task(done["id"], review_notes="line one\nline two " + "y" * 400)
    failed = await store.create_task("demo", "broke", "builder", status="failed")
    await store.update_task(failed["id"], review_notes="merge failed: " + "z" * 300)
    await store.create_task("demo", "open work", "builder", description="d" * 2000)
    return done, failed


async def test_summaries_omit_description_and_review_notes(store):
    await _project_with_tasks(store)
    rows = await store.list_task_summaries("demo")
    assert len(rows) == 3
    for row in rows:
        assert "description" not in row
        assert "review_notes" not in row
        assert row["title"]


async def test_note_chars_returns_review_notes_cut_to_the_limit(store):
    done, failed = await _project_with_tasks(store)
    rows = {
        r["id"]: r for r in await store.list_task_summaries("demo", note_chars=CLOSED_NOTE_CHARS)
    }
    assert "description" not in rows[done["id"]]
    assert rows[failed["id"]]["review_notes"] == ("merge failed: " + "z" * 300)[:CLOSED_NOTE_CHARS]
    full = {r["id"]: r for r in await store.list_tasks("demo")}
    assert rows[done["id"]]["review_notes"] == full[done["id"]]["review_notes"][:CLOSED_NOTE_CHARS]


async def test_board_digest_is_identical_from_summaries_and_full_rows(store):
    await _project_with_tasks(store)
    agents: list[dict] = []
    full = await store.list_tasks("demo")
    summaries = await store.list_task_summaries("demo", note_chars=CLOSED_NOTE_CHARS)
    assert digest(agents, full, {}, lambda a: "", []) == digest(
        agents, summaries, {}, lambda a: "", []
    )
