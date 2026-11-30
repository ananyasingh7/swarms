# ABOUTME: CI gate for the no-harm bench: runs the fake-agent suite against the committed baseline,
# ABOUTME: pins prompt bytes and the fields task and review prompts must keep, and checks the gate.
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from swarm import prompts
from swarm.adapters.fake import FakeAdapter
from tests.conftest import TEST_DB, TEST_DSN, create_database_if_missing

pytestmark = pytest.mark.postgres

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASELINE = SCRIPTS / "regression_baseline.json"


@pytest.fixture
async def dsn():
    # open_plane drops the whole public schema, so it must get this checkout's own database
    # (the same one the `store` fixture uses), never the shared swarm_test that every worktree
    # and concurrent pytest run would otherwise wipe mid-test.
    if "SWARM_TEST_DSN" not in os.environ:
        await create_database_if_missing(TEST_DB)
    return TEST_DSN


def _load_bench():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))  # the bench imports its sibling bench_paths
    spec = importlib.util.spec_from_file_location(
        "regression_bench", SCRIPTS / "regression_bench.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look up the defining module by name, so it must be registered first.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()


def _baseline() -> dict:
    return json.loads(BASELINE.read_text())


async def test_fake_suite_passes_the_gate(dsn, tmp_path):
    async with bench.open_plane(dsn, tmp_path, bench.FAKE_HARNESSES) as plane:
        report = await bench.run_suite(plane)
    failed = [name for name, case in report["cases"].items() if not case["passed"]]
    assert not failed, bench.render(report)
    assert bench.compare(report, _baseline()) == []


async def test_fake_mode_never_spawns_a_real_harness(dsn, tmp_path):
    async with bench.open_plane(dsn, tmp_path, bench.FAKE_HARNESSES) as plane:
        adapters = plane.dispatcher.runner.adapters
        assert {"claude", "codex", "fake"} <= set(adapters)
        assert all(isinstance(adapter, FakeAdapter) for adapter in adapters.values())
        assert all(adapter.name == name for name, adapter in adapters.items())


def test_live_without_baseline_refuses_before_any_run(monkeypatch, capsys):
    def no_plane(*args, **kwargs):
        raise AssertionError("a live run must not start without an explicit --baseline")

    monkeypatch.setattr(bench, "open_plane", no_plane)
    argv = [
        "--live",
        "--builder",
        "claude:haiku:anthropic",
        "--verifier",
        "codex:gpt:openai",
        "--dsn",
        "postgresql://localhost/swarm_test_bench",
    ]
    assert bench.main(argv) == 2
    assert "--live needs an explicit --baseline" in capsys.readouterr().err


def test_live_write_baseline_without_path_never_targets_the_fake_baseline(monkeypatch, capsys):
    def no_plane(*args, **kwargs):
        raise AssertionError("a live run must not start without an explicit --baseline")

    monkeypatch.setattr(bench, "open_plane", no_plane)
    argv = [
        "--live",
        "--write-baseline",
        "--builder",
        "claude:haiku:anthropic",
        "--verifier",
        "codex:gpt:openai",
        "--dsn",
        "postgresql://localhost/swarm_test_bench",
    ]
    assert bench.main(argv) == 2
    assert "--live needs an explicit --baseline" in capsys.readouterr().err


def test_prompt_bytes_are_stable_and_match_the_baseline():
    first = bench.prompt_digests()
    assert first == bench.prompt_digests(), "prompts must be deterministic within a process"
    recorded = _baseline()["prompts"]
    assert set(first) == set(recorded)
    moved = [name for name in first if first[name]["sha256"] != recorded[name]["sha256"]]
    assert not moved, (
        f"prompt bytes changed: {moved}. If the change is intended, re-record the baseline with "
        "`python scripts/regression_bench.py --write-baseline`."
    )


def test_task_prompt_keeps_its_required_fields():
    task = {
        "id": "t_0000beef",
        "title": "Fix add()",
        "description": "Use a + b.",
        "review_notes": None,
    }
    text = prompts.task_prompt(
        task, "/w/t", "swarm/t_0000beef", "main", [], None, False, [], agent_id="a", goal="g"
    )
    assert "Task t_0000beef: Fix add()" in text
    assert "Use a + b." in text
    assert "Worktree: /w/t (branch swarm/t_0000beef, based on main)." in text

    handoff = prompts.handoff_briefing(
        previous=[{"agent_id": "a.b-1", "harness": "fake", "model": "x"}],
        checkpoint=None,
        recent_texts=[],
        git_progress="1 commit ahead",
        reason="rate_limited",
    )
    resumed = prompts.task_prompt(
        task, "/w/t", "b", "main", [], handoff, False, [], agent_id="a", goal="g"
    )
    assert "## Handoff" in resumed and "because: rate_limited." in resumed

    rejected = {**task, "review_notes": "rename the file"}
    retry = prompts.task_prompt(
        rejected, "/w/t", "b", "main", [], None, False, [], agent_id="a", goal="g"
    )
    assert "A reviewer rejected the previous attempt:\nrename the file" in retry


def test_review_prompt_keeps_its_required_fields():
    original = {
        "id": "t_0000beef",
        "title": "Fix add()",
        "description": "Use a + b.",
        "summary": "ok",
    }
    text = prompts.review_prompt(
        original,
        "main",
        "swarm/t_0000beef",
        "1 commit ahead",
        "+return a + b",
        agent_id="a",
        goal="g",
    )
    assert "Review task t_0000beef: Fix add()" in text
    assert "Original task description:\nUse a + b." in text
    assert "Author's summary:\nok" in text
    assert "+return a + b" in text
    assert "git diff main...HEAD" in text
    assert 'swarmctl verdict approve --notes "..."' in text
    assert 'swarmctl verdict reject --notes "..."' in text


def test_role_instructions_keep_their_control_commands():
    samples = bench.prompt_samples()
    assert "swarmctl done --summary" in samples["instructions.builder"]
    assert "swarmctl verdict approve" in samples["instructions.verifier"]
    assert "swarmctl project done" in samples["instructions.chief"]


def test_worker_instructions_stay_lean_and_keep_their_commands():
    # Worker instructions are re-sent on every model call of every worker run, so a byte budget
    # guards against regrowth. Keep the control commands and the guardrail rules.
    text = bench.prompt_samples()["instructions.builder"]
    assert len(text) <= 1900, len(text)
    for needle in (
        "swarmctl done --summary",
        "swarmctl fail",
        "swarmctl checkpoint",
        "Conventional",
    ):
        assert needle in text, needle


def test_database_guard_refuses_live_names():
    assert bench._check_dsn("postgresql://localhost/swarm") is not None
    assert bench._check_dsn("postgresql://localhost/swarm_bench") is None
    assert bench._check_dsn("postgresql://localhost/swarm_test_x") is not None


def _report(success: float, total: int, case_total: int, passed: bool = True) -> dict:
    case = {
        "expected": "approved",
        "outcome": "approved" if passed else "rejected",
        "passed": passed,
        "tokens": {"total": case_total},
    }
    return {
        "mode": "fake",
        "summary": {"success_rate": success, "tokens": {"total": total}},
        "cases": {"only": case},
    }


def _base(success: float = 1.0, total: int = 1000, case_total: int = 1000) -> dict:
    return {
        "mode": "fake",
        "summary": {"success_rate": success, "tokens": {"total": total}},
        "cases": {
            "only": {"expected": "approved", "outcome": "approved", "tokens": {"total": case_total}}
        },
    }


def test_gate_flags_a_dropped_success_rate():
    failures = bench.compare(_report(0.5, 1000, 1000, passed=False), _base())
    assert any("success rate dropped" in failure for failure in failures)
    assert any("expected approved, got rejected" in failure for failure in failures)


def test_gate_allows_tokens_up_to_ten_percent_and_flags_past_it():
    assert bench.compare(_report(1.0, 1100, 1100), _base()) == []
    failures = bench.compare(_report(1.0, 1101, 1101), _base())
    assert any("total tokens rose" in failure for failure in failures)
    assert any("only: tokens rose" in failure for failure in failures)


def test_gate_flags_missing_case_and_mode_mismatch():
    report = _report(1.0, 1000, 1000)
    report["cases"] = {}
    assert bench.compare(report, _base()) == ["case missing from run: only"]
    live = {**_report(1.0, 1000, 1000), "mode": "live"}
    assert bench.compare(live, _base()) == ["mode mismatch: run is live, baseline is fake"]
