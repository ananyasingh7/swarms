# ABOUTME: Regression test: a fake (scripted) agent must never fail over to a paid harness, which
# ABOUTME: a staging smoke run did by handing a failing fake task to real Claude.
from swarm.spec import ProjectSpec


def _project(swarm, role_fallback: str) -> str:
    return (
        "project: demo\nrepo: " + str(swarm.tmp / "repo") + "\ngoal: g\n"
        "chief: {harness: fake, model: idle, provider: staging-chief}\n"
        "roles:\n"
        "  - {name: builder, kind: worker, harness: fake, model: work, provider: staging"
        + role_fallback
        + "}\n"
    )


async def test_fake_agent_without_fallbacks_has_no_failover_options(swarm):
    text = _project(swarm, "")
    await swarm.dispatcher.create_project(text)
    builder = await swarm.store.get_agent("demo.builder-1")
    options = swarm.dispatcher._options(ProjectSpec.from_yaml(text), builder)
    assert options == []


async def test_fake_agent_keeps_its_own_fake_fallbacks_only(swarm):
    text = _project(swarm, ", fallback: [{harness: fake, model: work, provider: staging-b}]")
    await swarm.dispatcher.create_project(text)
    builder = await swarm.store.get_agent("demo.builder-1")
    options = swarm.dispatcher._options(ProjectSpec.from_yaml(text), builder)
    assert [option.label() for option in options] == ["fake:work"]
