# ABOUTME: API tests: dashboard endpoints, run-token auth and role scoping, SSE, swarmctl CLI.
import asyncio
import json
import os
import subprocess
import sys

import httpx
import pytest

from swarm.api import _clean
from tests.conftest import project_yaml

pytestmark = pytest.mark.postgres

ROLES = (
    "  - {name: builder, harness: fake, model: work, provider: acct-a}\n"
    "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-v}\n"
)


@pytest.fixture
async def client(swarm):
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{swarm.port}", timeout=10) as http:
        yield http


async def make_project(client, swarm):
    yaml = project_yaml(swarm.tmp / "repo", ROLES)
    response = await client.post("/api/projects", json={"yaml": yaml})
    assert response.status_code == 200, response.text
    return yaml


async def token_for(swarm, kind, task_id=None, agent="demo.builder-1"):
    run = await swarm.store.create_run(
        project_id="demo",
        agent_id=agent,
        task_id=task_id,
        kind=kind,
        harness="fake",
        account="acct-a",
        prompt="p",
        instructions="i",
    )
    return await swarm.store.issue_token(run["id"], agent, "demo", task_id, kind)


async def test_project_crud_and_board(client, swarm):
    yaml = await make_project(client, swarm)
    assert (await client.post("/api/projects", json={"yaml": yaml})).status_code == 409
    assert (await client.post("/api/projects", json={"yaml": "nope: ["})).status_code == 409
    listing = (await client.get("/api/projects")).json()
    assert listing[0]["id"] == "demo" and listing[0]["status"] == "paused"
    board = (await client.get("/api/projects/demo")).json()
    assert [a["id"] for a in board["agents"]] == ["demo.chief-1", "demo.builder-1", "demo.verify-1"]
    assert board["agents"][1]["account"] == "acct-a"
    assert "accounts" in board["quota"]
    assert (await client.put("/api/projects/demo/spec", json={"yaml": yaml})).status_code == 200
    assert (await client.post("/api/projects/demo/start")).json()["status"] == "running"
    assert (await client.post("/api/projects/demo/pause")).json()["status"] == "paused"
    assert (await client.post("/api/projects/demo/bogus")).status_code == 404
    assert (
        await client.put("/api/projects/demo/merge-mode", json={"mode": "human_gate"})
    ).status_code == 200
    assert (
        await client.put("/api/projects/demo/merge-mode", json={"mode": "yolo"})
    ).status_code == 422
    task = (
        await client.post("/api/projects/demo/tasks", json={"title": "t", "role": "builder"})
    ).json()
    assert task["created_by"] == "user"
    bad = await client.post("/api/projects/demo/tasks", json={"title": "t", "role": "ghost"})
    assert bad.status_code == 409
    detail = (await client.get(f"/api/tasks/{task['id']}")).json()
    assert detail["runs"] == [] and detail["checkpoints"] == []
    assert (await client.post(f"/api/tasks/{task['id']}/cancel")).json()["status"] == "cancelled"
    assert (await client.post(f"/api/tasks/{task['id']}/retry")).json()["status"] == "ready"
    assert (await client.get("/api/agents/demo.builder-1")).json()["agent"]["role"] == "builder"
    swapped = await client.post(
        "/api/agents/swap", json={"agent_id": "demo.builder-1", "harness": "codex", "model": "gpt"}
    )
    assert swapped.json()["harness"] == "codex" and swapped.json()["swap_reason"].startswith("user")
    assert (
        await client.post(
            "/api/agents/swap", json={"agent_id": "demo.builder-1", "harness": "nope"}
        )
    ).status_code == 422
    added = (await client.post("/api/projects/demo/agents", json={"role": "builder"})).json()
    assert added["id"] == "demo.builder-2"
    msg = await client.post("/api/projects/demo/messages", json={"to": "chief", "body": "hi"})
    assert msg.json()["to_agent"] == "demo.chief-1"
    events = (await client.get("/api/events", params={"project_id": "demo"})).json()
    assert any(e["kind"] == "message" for e in events)
    assert (await client.post("/api/quota/holds", json={"account": "acct-a", "minutes": 5})).json()[
        "ok"
    ]
    quota = (await client.get("/api/quota")).json()
    assert quota["accounts"]["acct-a"]["status"] == "exhausted"
    assert (await client.delete("/api/quota/holds/acct-a")).json()["ok"]
    assert "claude" in (await client.get("/api/harnesses")).json()["harnesses"]
    assert (await client.delete("/api/projects/demo")).json()["ok"]
    assert (await client.get("/api/projects/demo")).status_code == 404


async def test_agent_tokens_are_required_and_scoped(client, swarm):
    await make_project(client, swarm)
    assert (await client.get("/api/agent/status")).status_code == 401
    bad = await client.get("/api/agent/status", headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401
    worker = await token_for(swarm, "work")
    auth = {"Authorization": f"Bearer {worker}"}
    assert "Agents:" in (await client.get("/api/agent/status", headers=auth)).json()["board"]
    denied = await client.post(
        "/api/agent/tasks", headers=auth, json={"title": "x", "role": "builder"}
    )
    assert denied.status_code == 403
    assert (
        await client.post("/api/agent/done", headers=auth, json={"summary": "x"})
    ).status_code == 409
    chief = await token_for(swarm, "chief", agent="demo.chief-1")
    cauth = {"Authorization": f"Bearer {chief}"}
    created = await client.post(
        "/api/agent/tasks", headers=cauth, json={"title": "x", "role": "builder"}
    )
    assert created.status_code == 200
    logs = await client.get("/api/agent/logs/demo.builder-1", headers=cauth)
    assert logs.status_code == 200
    run_id = (await swarm.store.list_runs(agent_id="demo.builder-1"))[0]["id"]
    await swarm.store.revoke_run_tokens(run_id)
    assert (await client.get("/api/agent/status", headers=auth)).status_code == 401


async def test_sse_stream_delivers_events(client, swarm):
    await make_project(client, swarm)
    received = []

    async def listen():
        async with client.stream("GET", "/api/stream", params={"project_id": "demo"}) as response:
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    received.append(json.loads(line[6:]))
                    return

    listener = asyncio.create_task(listen())
    await asyncio.sleep(0.3)
    await swarm.bus.emit("hello", {"x": 1}, project_id="demo")
    await asyncio.wait_for(listener, 5)
    assert received[0]["kind"] == "hello"


async def test_swarmctl_cli(client, swarm):
    await make_project(client, swarm)
    chief = await token_for(swarm, "chief", agent="demo.chief-1")
    env = {**os.environ, "SWARM_URL": f"http://127.0.0.1:{swarm.port}", "SWARM_TOKEN": chief}

    def ctl(*args):
        return subprocess.run(
            [sys.executable, "-m", "swarm.ctl", *args], env=env, capture_output=True, text=True
        )

    def run_ctl(*args):
        return asyncio.to_thread(ctl, *args)

    created = await run_ctl("task", "create", "--title", "a", "--role", "builder")
    assert created.returncode == 0 and created.stdout.strip().startswith("t_")
    assert "[ready]" in (await run_ctl("task", "list")).stdout
    assert "Agents:" in (await run_ctl("status")).stdout
    swap = await run_ctl("agent", "swap", "demo.builder-1", "--harness", "pi", "--model", "m")
    assert "now pi:m" in swap.stdout
    assert "added demo.builder-2" in (await run_ctl("agent", "add", "builder")).stdout
    assert (await run_ctl("msg", "demo.builder-1", "hello")).returncode == 0
    assert (await run_ctl("msg", "user", "status: all good")).returncode == 0
    board = (await client.get("/api/projects/demo")).json()
    assert any(
        m["to_agent"] == "user" and m["body"] == "status: all good" for m in board["messages"]
    )
    assert (await run_ctl("quota")).returncode == 0
    assert (await run_ctl("logs", "demo.chief-1")).returncode == 0
    fail = await run_ctl("done", "--summary", "x")
    assert fail.returncode == 1 and "no task" in fail.stderr
    no_env = subprocess.run(
        [sys.executable, "-m", "swarm.ctl", "status"],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("SWARM")},
    )
    assert no_env.returncode == 1
    assert (await run_ctl("project", "done", "--summary", "all good")).returncode == 0
    assert (await swarm.store.get_project("demo"))["status"] == "done"


async def test_transcript_goal_and_assign_endpoints(client, swarm):
    await make_project(client, swarm)
    run = await swarm.store.create_run(
        project_id="demo",
        agent_id="demo.builder-1",
        task_id=None,
        kind="work",
        harness="fake",
        account="acct-a",
        prompt="build the thing",
        instructions="secret instructions",
    )
    await swarm.bus.emit(
        "text", {"text": "on it"}, project_id="demo", run_id=run["id"], agent_id="demo.builder-1"
    )
    await swarm.bus.emit(
        "quota", {"x": 1}, project_id="demo", run_id=run["id"], agent_id="demo.builder-1"
    )
    await client.post("/api/projects/demo/messages", json={"to": "demo.builder-1", "body": "hey"})
    body = (await client.get("/api/agents/demo.builder-1/transcript")).json()
    assert body["agent"]["account"] == "acct-a"
    [only] = body["runs"]
    assert only["prompt"] == "build the thing" and "instructions" not in only
    assert [e["kind"] for e in only["events"]] == ["text"]
    assert body["messages"][0]["body"] == "hey"
    assert (await client.get("/api/agents/nobody/transcript")).status_code == 404
    goal = await client.put("/api/projects/demo/goal", json={"goal": "new scope"})
    assert goal.json()["goal"] == "new scope"
    task = (
        await client.post("/api/projects/demo/tasks", json={"title": "t", "role": "builder"})
    ).json()
    moved = await client.post(f"/api/tasks/{task['id']}/assign", json={"agent": "builder-1"})
    assert moved.json()["assignee"] == "demo.builder-1"
    catalog = (await client.get("/api/harnesses")).json()["catalog"]
    labels = {entry["label"] for entry in catalog}
    assert "claude:claude-opus-5-5" in labels and "claude:opus" not in labels
    assert any(entry["family"] == "Grok" for entry in catalog)


async def test_audit_trail_records_users_agents_and_screens(client, swarm):
    await make_project(client, swarm)
    await client.put("/api/projects/demo/goal", json={"goal": "audited scope"})
    await client.get("/api/projects/demo")  # dashboard polling is not an action
    token = await token_for(swarm, "work")
    await client.get("/api/agent/status", headers={"Authorization": f"Bearer {token}"})
    await client.post(
        "/api/audit/view", json={"screen": "#/project/demo/sessions", "project_id": "demo"}
    )

    async def rows():
        for _ in range(50):
            found = (await client.get("/api/audit", params={"project_id": "demo"})).json()
            if len(found) >= 4:
                return found
            await asyncio.sleep(0.05)
        return found

    found = await rows()
    by_kind = {row["actor_kind"]: row for row in found}
    assert by_kind["user"]["action"] in {
        "PUT /api/projects/{project_id}/goal",
        "POST /api/projects",
    }
    assert any(
        r["action"] == "PUT /api/projects/{project_id}/goal" and r["status"] == 200 for r in found
    )
    assert by_kind["agent"]["actor"] == "demo.builder-1"
    assert by_kind["agent"]["action"] == "GET /api/agent/status"
    assert by_kind["screen"]["target"] == "#/project/demo/sessions"
    assert all(r["actor"] == "local" for r in found if r["actor_kind"] != "agent")
    assert not any(r["action"].startswith("GET /api/projects") for r in found)
    perf = (await client.get("/api/performance", params={"project_id": "demo"})).json()
    assert perf["agents"][0]["agent_id"] == "demo.builder-1" and perf["agents"][0]["runs"] == 1
    assert perf["models"][0]["harness"] == "fake"
    assert perf["actions_by_actor"]["local"] >= 2


async def test_websocket_streams_live_events(client, swarm):
    import websockets

    await make_project(client, swarm)
    url = f"ws://127.0.0.1:{swarm.port}/api/ws?project_id=demo"
    async with websockets.connect(url) as socket:
        await asyncio.sleep(0.1)
        await swarm.bus.emit("text", {"text": "over the socket"}, project_id="demo")
        await swarm.bus.emit("text", {"text": "everywhere"})  # no project: not for this socket
        received = json.loads(await asyncio.wait_for(socket.recv(), 5))
    assert received["kind"] == "text" and received["payload"]["text"] == "over the socket"
    transcript = (await client.get("/api/agents/demo.builder-1/transcript")).json()
    assert transcript["last_event_id"] >= received["id"]
    trimmed = (
        await client.get("/api/events", params={"project_id": "demo", "exclude": "text,thinking"})
    ).json()
    assert not any(event["kind"] == "text" for event in trimmed)


async def test_board_omits_spec_and_task_bodies_which_have_their_own_endpoints(client, swarm):
    yaml = await make_project(client, swarm)
    created = await client.post(
        "/api/projects/demo/tasks",
        json={"title": "ship it", "role": "builder", "description": "long body"},
    )
    assert created.status_code == 200, created.text
    board = (await client.get("/api/projects/demo")).json()
    assert "spec_yaml" not in board
    assert [task["title"] for task in board["tasks"]] == ["ship it"]
    assert "description" not in board["tasks"][0]
    assert "review_notes" not in board["tasks"][0]

    task = (await client.get(f"/api/tasks/{created.json()['id']}")).json()
    assert task["description"] == "long body"
    assert (await client.get("/api/projects/demo/spec")).json() == {"spec_yaml": yaml}
    assert (await client.get("/api/projects/nope/spec")).status_code == 404


async def test_board_etag_answers_304_until_the_board_changes(client, swarm):
    await make_project(client, swarm)
    first = await client.get("/api/projects/demo")
    etag = first.headers["etag"]
    assert etag.startswith('W/"')
    assert first.headers["cache-control"] == "no-cache"

    revalidated = await client.get("/api/projects/demo", headers={"If-None-Match": etag})
    assert revalidated.status_code == 304
    assert revalidated.content == b""
    assert revalidated.headers["etag"] == etag

    await client.put("/api/projects/demo/goal", json={"goal": "changed scope"})
    changed = await client.get("/api/projects/demo", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag
    assert changed.json()["goal"] == "changed scope"


async def test_board_and_listing_payloads_are_trimmed_but_equivalent(client, swarm):
    """The board drops description/review_notes; the summary query must match get_task otherwise."""
    await make_project(client, swarm)
    await client.post(
        "/api/projects/demo/tasks",
        json={"title": "t1", "role": "builder", "description": "x" * 5000},
    )
    await client.post("/api/projects/demo/tasks", json={"title": "t2", "role": "builder"})
    board = (await client.get("/api/projects/demo")).json()
    assert len(board["tasks"]) == 2
    full = {t["id"]: t for t in await swarm.store.list_tasks("demo")}
    for task in board["tasks"]:
        assert "description" not in task and "review_notes" not in task
        expected = {
            k: v for k, v in full[task["id"]].items() if k not in ("description", "review_notes")
        }
        assert task == _clean(expected)
    listing = (await client.get("/api/projects")).json()
    assert listing[0]["task_counts"] == {"ready": 2}
    assert listing[0]["active_runs"] == 0
