# ABOUTME: Tests for project worktree setup and advertised check commands: spec parsing, the
# ABOUTME: setup runner, the Checks line in role instructions, and a flow run with setup in a new worktree.
import pytest
from pydantic import ValidationError

from swarm import gitops, prompts
from swarm.dispatcher import spec_of
from swarm.spec import ProjectSpec, RoleKind
from tests.conftest import drive, project_yaml

BASE_SPEC = {
    "project": "demo",
    "repo": "/tmp/demo-repo",
    "goal": "build it",
    "chief": "claude:sonnet",
    "roles": [{"name": "builder", "kind": "worker", "harness": "codex", "model": "gpt"}],
    "policy": {},
}


def spec_with(policy: dict) -> ProjectSpec:
    return ProjectSpec.model_validate({**BASE_SPEC, "policy": policy})


def test_specs_without_the_new_fields_still_load_with_empty_defaults():
    policy = spec_with({}).policy
    assert policy.worktree_setup == [] and policy.check_commands == []
    assert policy.worktree_setup_timeout_minutes == 10


def test_commands_are_stripped_and_blank_ones_rejected():
    policy = spec_with({"check_commands": ["  ruff check .  "]}).policy
    assert policy.check_commands == ["ruff check ."]
    with pytest.raises(ValidationError):
        spec_with({"worktree_setup": ["echo ok", "   "]})


def test_setup_timeout_must_be_positive():
    with pytest.raises(ValidationError):
        spec_with({"worktree_setup_timeout_minutes": 0})


async def test_setup_runs_in_order_inside_the_worktree(tmp_path):
    steps = await gitops.run_setup(
        tmp_path, ["echo one > marker.txt", "cat marker.txt"], timeout=30
    )
    assert [step.ok for step in steps] == [True, True]
    assert (tmp_path / "marker.txt").read_text().strip() == "one"
    assert steps[1].output.strip() == "one"


async def test_setup_stops_at_the_first_failure_and_names_the_failing_step(tmp_path):
    steps = await gitops.run_setup(tmp_path, ["echo boom; exit 3", "touch never"], timeout=30)
    assert len(steps) == 1 and not steps[0].ok
    assert "boom" in steps[0].output
    assert not (tmp_path / "never").exists()


async def test_setup_timeout_is_a_failed_step(tmp_path):
    steps = await gitops.run_setup(tmp_path, ["sleep 5"], timeout=0.3)
    assert not steps[0].ok and "timed out" in steps[0].output


async def test_setup_output_keeps_only_the_tail(tmp_path):
    steps = await gitops.run_setup(tmp_path, ["head -c 9000 /dev/zero | tr '\\0' x"], timeout=30)
    assert steps[0].ok and len(steps[0].output) <= gitops.SETUP_OUTPUT_CHARS


def test_checks_line_reaches_worker_and_verifier_but_not_chief():
    spec = spec_with({"check_commands": ["ruff check .", "cd server && pytest -q"]})
    worker = prompts.role_instructions(spec, "builder", RoleKind.WORKER)
    verifier = prompts.role_instructions(spec, "verify", RoleKind.VERIFIER)
    chief = prompts.role_instructions(spec, "chief", RoleKind.CHIEF)
    line = "Checks: ruff check . && cd server && pytest -q\n"
    assert line in worker and line in verifier
    assert "Checks:" not in chief


def test_no_check_commands_means_no_checks_line_and_unchanged_instructions():
    plain = prompts.role_instructions(spec_with({}), "builder", RoleKind.WORKER)
    assert "Checks:" not in plain
    assert "Checks:" not in prompts.role_instructions(spec_with({}), "verify", RoleKind.VERIFIER)


@pytest.mark.postgres
async def test_setup_runs_once_before_the_agent_in_a_new_worktree(swarm):
    repo = swarm.tmp / "repo"
    roles = (
        "  - {name: builder, kind: worker, harness: fake, model: work, provider: acct-a}\n"
        "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-v}\n"
    )
    policy = '{worktree_setup: ["echo ran > .setup-marker"], check_commands: ["true"]}'
    await swarm.dispatcher.create_project(project_yaml(repo, roles, policy=policy))
    await swarm.dispatcher.set_status("demo", "running")

    async def merged():
        work = [t for t in await swarm.store.list_tasks("demo") if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    events = await swarm.store.list_events(project_id="demo", limit=2000)
    setups = [e for e in events if e["kind"] == "worktree_setup"]
    assert len(setups) == 1  # the review reuses the work's worktree; setup does not repeat
    payload = setups[0]["payload"]
    assert payload["ok"] is True and payload["skipped"] == []
    assert payload["steps"][0]["command"] == "echo ran > .setup-marker"
    first_run = next(
        e for e in events if e["kind"] == "run_started" and e["task_id"] == setups[0]["task_id"]
    )
    assert setups[0]["id"] < first_run["id"]


@pytest.mark.postgres
async def test_failed_setup_is_recorded_and_the_agent_still_runs(swarm):
    repo = swarm.tmp / "repo"
    roles = (
        "  - {name: builder, kind: worker, harness: fake, model: work, provider: acct-a}\n"
        "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-v}\n"
    )
    policy = '{worktree_setup: ["echo no-venv >&2; exit 1", "touch after-failure"]}'
    await swarm.dispatcher.create_project(project_yaml(repo, roles, policy=policy))
    await swarm.dispatcher.set_status("demo", "running")

    async def merged():
        work = [t for t in await swarm.store.list_tasks("demo") if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    events = await swarm.store.list_events(project_id="demo", limit=2000)
    setup = next(e for e in events if e["kind"] == "worktree_setup")["payload"]
    assert setup["ok"] is False
    assert "no-venv" in setup["steps"][0]["output"]
    assert setup["skipped"] == ["touch after-failure"]
    assert any(e["kind"] == "merged" for e in events)


@pytest.mark.postgres
async def test_setup_runs_when_the_stored_spec_json_is_stale(swarm):
    """Prod regression: the `spec` JSON column lagged behind `spec_yaml` (no worktree_setup or
    check_commands), so the dispatcher skipped setup. The YAML is the source of truth."""
    repo = swarm.tmp / "repo"
    roles = (
        "  - {name: builder, kind: worker, harness: fake, model: work, provider: acct-a}\n"
        "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-v}\n"
    )
    policy = '{worktree_setup: ["echo ran > .setup-marker"], check_commands: ["true"]}'
    await swarm.dispatcher.create_project(project_yaml(repo, roles, policy=policy))
    await swarm.store.pool.execute(
        "UPDATE projects SET spec = spec #- '{policy,worktree_setup}' "
        "#- '{policy,check_commands}' WHERE id='demo'"
    )
    stored = await swarm.store.get_project("demo")
    assert "worktree_setup" not in stored["spec"]["policy"]
    assert spec_of(stored).policy.worktree_setup == ["echo ran > .setup-marker"]
    await swarm.dispatcher.set_status("demo", "running")

    async def merged():
        work = [t for t in await swarm.store.list_tasks("demo") if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    events = await swarm.store.list_events(project_id="demo", limit=2000)
    setups = [e for e in events if e["kind"] == "worktree_setup"]
    assert len(setups) == 1 and setups[0]["payload"]["ok"] is True
