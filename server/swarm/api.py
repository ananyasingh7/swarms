# ABOUTME: HTTP API. /api/agent/* is for agents (per-run bearer token, scoped to its own task
# ABOUTME: and role); everything else serves the dashboard, including the SSE event stream.
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware

from swarm import macaccess
from swarm.dispatcher import Dispatcher, SwarmError, agent_target, spec_of
from swarm.events import EventBus, jsonable
from swarm.quota import QuotaMonitor
from swarm.spec import RoleKind, Target
from swarm.store.db import Store

logger = logging.getLogger(__name__)


@dataclass
class Services:
    store: Store
    bus: EventBus
    quota: QuotaMonitor
    dispatcher: Dispatcher


def services(request: Request) -> Services:
    return request.app.state.services


def _clean(value: Any) -> Any:
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return jsonable({key: _clean(item) for key, item in value.items()})
    return value


# -- request bodies --------------------------------------------------------------------


class SpecBody(BaseModel):
    yaml: str = Field(max_length=200_000)


class TaskBody(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    role: str | None = None
    agent: str | None = None
    tier: str | None = None
    mode: str = "work"
    why: str | None = Field(default=None, max_length=2000)
    description: str = Field(default="", max_length=50_000)
    depends_on: list[str] = []


class AssignBody(BaseModel):
    agent: str | None = None
    tier: str | None = None
    why: str | None = Field(default=None, max_length=2000)


class ViewBody(BaseModel):
    screen: str = Field(max_length=500)
    project_id: str | None = Field(default=None, max_length=100)
    details: dict = {}


class GoalBody(BaseModel):
    goal: str = Field(min_length=1, max_length=20_000)


class SummaryBody(BaseModel):
    summary: str = Field(default="", max_length=50_000)


class ReasonBody(BaseModel):
    reason: str = Field(default="", max_length=10_000)


class VerdictBody(BaseModel):
    approve: bool
    notes: str = Field(default="", max_length=50_000)


class MessageBody(BaseModel):
    to: str
    body: str = Field(min_length=1, max_length=20_000)


class SwapBody(BaseModel):
    agent_id: str
    harness: str
    model: str | None = None
    provider: str | None = None
    reason: str = Field(default="", max_length=2000)


class RoleBody(BaseModel):
    role: str


class HoldBody(BaseModel):
    account: str
    minutes: float = Field(gt=0, le=60 * 24 * 7)
    reason: str = "manual hold"


class MergeModeBody(BaseModel):
    mode: str


# -- agent API (token auth) ------------------------------------------------------------


async def run_context(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "missing run token")
    ctx = await services(request).store.resolve_token(token)
    if ctx is None:
        raise HTTPException(401, "run token unknown or expired")
    # The audit middleware attributes this request to the agent.
    request.state.actor = ctx["agent_id"]
    request.state.project_id = ctx["project_id"]
    return ctx


def _require_chief(ctx: dict) -> None:
    if ctx["kind"] != "chief":
        raise HTTPException(403, "only the chief may do this")


agent_router = APIRouter(prefix="/api/agent")


@agent_router.get("/status")
async def agent_status(ctx=Depends(run_context), svc: Services = Depends(services)):
    text = await svc.dispatcher.status_digest(ctx["project_id"])
    return {"agent_id": ctx["agent_id"], "task_id": ctx["task_id"], "board": text}


@agent_router.post("/done")
async def agent_done(body: SummaryBody, ctx=Depends(run_context), svc=Depends(services)):
    return _clean(await svc.dispatcher.task_done(ctx, body.summary))


@agent_router.post("/fail")
async def agent_fail(body: ReasonBody, ctx=Depends(run_context), svc=Depends(services)):
    return _clean(await svc.dispatcher.task_fail(ctx, body.reason))


@agent_router.post("/checkpoint")
async def agent_checkpoint(body: SummaryBody, ctx=Depends(run_context), svc=Depends(services)):
    return _clean(await svc.dispatcher.checkpoint(ctx, body.summary))


@agent_router.post("/verdict")
async def agent_verdict(body: VerdictBody, ctx=Depends(run_context), svc=Depends(services)):
    return _clean(await svc.dispatcher.verdict(ctx, body.approve, body.notes))


@agent_router.post("/message")
async def agent_message(body: MessageBody, ctx=Depends(run_context), svc=Depends(services)):
    message = await svc.dispatcher.send_message(
        ctx["project_id"], body.to, body.body, ctx["agent_id"]
    )
    return _clean(message)


@agent_router.post("/human")
async def agent_human(body: ReasonBody, ctx=Depends(run_context), svc=Depends(services)):
    return await svc.dispatcher.send_message(
        ctx["project_id"], "user", body.reason, ctx["agent_id"]
    )


@agent_router.get("/tasks")
async def agent_tasks(ctx=Depends(run_context), svc=Depends(services)):
    return _clean(await svc.store.list_tasks(ctx["project_id"]))


@agent_router.post("/tasks")
async def agent_create_task(body: TaskBody, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    return _clean(await _create_task(svc, ctx["project_id"], body, ctx["agent_id"]))


async def _create_task(svc: Services, project_id: str, body: TaskBody, by: str) -> dict:
    return await svc.dispatcher.create_task(
        project_id,
        body.title,
        body.role,
        body.description,
        body.depends_on,
        by,
        agent=body.agent,
        tier=body.tier,
        mode=body.mode,
        why=body.why,
    )


@agent_router.post("/tasks/{task_id}/assign")
async def agent_assign(
    task_id: str, body: AssignBody, ctx=Depends(run_context), svc=Depends(services)
):
    _require_chief(ctx)
    await _same_project(svc, ctx, task_id)
    return _clean(
        await svc.dispatcher.assign_task(task_id, body.agent, body.tier, body.why, ctx["agent_id"])
    )


@agent_router.post("/tasks/{task_id}/cancel")
async def agent_cancel(task_id: str, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    await _same_project(svc, ctx, task_id)
    return _clean(await svc.dispatcher.cancel_task(task_id, ctx["agent_id"]))


@agent_router.post("/tasks/{task_id}/retry")
async def agent_retry(task_id: str, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    await _same_project(svc, ctx, task_id)
    return _clean(await svc.dispatcher.retry_task(task_id))


async def _same_project(svc: Services, ctx: dict, task_id: str) -> None:
    task = await svc.store.get_task(task_id)
    if not task or task["project_id"] != ctx["project_id"]:
        raise HTTPException(404, "no such task in this project")


@agent_router.post("/swap")
async def agent_swap(body: SwapBody, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    agent = await svc.store.get_agent(body.agent_id)
    if not agent or agent["project_id"] != ctx["project_id"]:
        raise HTTPException(404, "no such agent in this project")
    target = _target(body)
    return _clean(await svc.dispatcher.swap_agent(body.agent_id, target, body.reason, "chief"))


@agent_router.post("/agents")
async def agent_add(body: RoleBody, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    return _clean(await svc.dispatcher.add_agent(ctx["project_id"], body.role))


@agent_router.get("/logs/{subject}")
async def agent_logs(
    subject: str, tail: int = Query(40, le=500), ctx=Depends(run_context), svc=Depends(services)
):
    _require_chief(ctx)
    store = svc.store
    run = await store.get_run(subject)
    if run is None:
        runs = await store.list_runs(agent_id=subject, limit=1)
        run = runs[0] if runs else None
    if run is None or run["project_id"] != ctx["project_id"]:
        raise HTTPException(404, "no run for that agent or run id")
    events = await store.list_events(run_id=run["id"], limit=tail, newest=True)
    return {"run": _clean(run), "events": _clean(events)}


@agent_router.get("/quota")
async def agent_quota(ctx=Depends(run_context), svc=Depends(services)):
    return await _quota_view(svc, ctx["project_id"])


@agent_router.post("/project/done")
async def agent_project_done(body: SummaryBody, ctx=Depends(run_context), svc=Depends(services)):
    _require_chief(ctx)
    await svc.dispatcher.project_done(ctx["project_id"], body.summary)
    return {"ok": True}


def _target(body: SwapBody) -> Target:
    try:
        return Target(harness=body.harness, model=body.model, provider=body.provider)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


async def _quota_view(svc: Services, project_id: str | None = None) -> dict:
    threshold, budgets = 90.0, {}
    if project_id:
        project = await svc.store.get_project(project_id)
        if project:
            policy = spec_of(project).policy
            threshold, budgets = policy.quota_threshold_pct, policy.daily_budget_usd
    windows = await svc.store.quota_state()
    holds = await svc.store.active_holds()
    accounts = sorted(
        {row["account"] for row in windows}
        | {row["account"] for row in holds}
        | {"anthropic", "openai", "openrouter", "xai", "antigravity-gemini"}
    )
    health = {}
    for account in accounts:
        state = await svc.quota.health(account, threshold, budgets)
        health[account] = {
            "status": state.status,
            "used_pct": state.used_pct,
            "reason": state.reason,
            "resets_at": state.resets_at.isoformat() if state.resets_at else None,
            "spent_today": await svc.store.cost_today(account),
        }
    gate = svc.dispatcher.gate
    paused = None
    if gate is not None and gate.state.closed:
        paused = {
            "since": gate.state.since.isoformat() if gate.state.since else None,
            "back": {account: bool(ok) for account, ok in gate.state.available.items()},
        }
    return {
        "accounts": health,
        "paused": paused,
        "remaining": remaining_view(windows, accounts, datetime.now(UTC)),
        "windows": _clean(windows),
        "holds": _clean(holds),
    }


# Audit writes happen off the request path; keep references so they are not collected.
_AUDIT_TASKS: set[asyncio.Task] = set()

_WINDOW_LABELS = {"five_hour": "5h", "seven_day": "weekly", "credits": "balance"}
_BALANCE = re.compile(r"\$(-?\d+(?:\.\d+)?) left")


def remaining_view(windows: list[dict], accounts: list[str], now: datetime) -> dict:
    """Per account, what is LEFT in each window (like the providers' own usage pages). A
    window whose reset time has passed is full again even before a new sample arrives."""
    out: dict[str, dict] = {account: {"windows": [], "balance_usd": None} for account in accounts}
    for row in windows:
        entry = out.setdefault(row["account"], {"windows": [], "balance_usd": None})
        if row["window_name"] == "credits":
            match = _BALANCE.search(row["source"] or "")
            entry["balance_usd"] = float(match.group(1)) if match else None
            entry["balance_at"] = row["updated_at"].isoformat()
            continue
        if row["used_pct"] is None:
            continue
        reset = row["resets_at"] is not None and row["resets_at"] <= now
        entry["windows"].append(
            {
                "name": row["window_name"],
                "label": _WINDOW_LABELS.get(row["window_name"], row["window_name"]),
                "left_pct": 100.0 if reset else max(0.0, round(100 - row["used_pct"], 1)),
                "resets_at": None if reset else _iso(row["resets_at"]),
                "reset": reset,
                "updated_at": row["updated_at"].isoformat(),
                "blocked": row["status"] == "blocked" and not reset,
            }
        )
    order = {"five_hour": 0, "seven_day": 1}
    for entry in out.values():
        entry["windows"].sort(key=lambda w: (order.get(w["name"], 9), w["name"]))
    return out


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


# -- dashboard API ---------------------------------------------------------------------

ui_router = APIRouter(prefix="/api")


# Agents in role-based projects keep one job; team members take whatever the chief assigns.
_FIXED_ROLES = {
    "chief": "chief",
    "worker": "engineer",
    "verifier": "reviewer",
    "researcher": "researcher",
}


def _fixed_role(kind: str) -> str | None:
    return _FIXED_ROLES.get(kind)


async def _project_or_404(svc: Services, project_id: str) -> dict:
    project = await svc.store.get_project(project_id)
    if not project:
        raise HTTPException(404, "no such project")
    return project


def _project_view(project: dict) -> dict:
    spec = project["spec"]
    return _clean(
        {
            "id": project["id"],
            "status": project["status"],
            "merge_mode": project["merge_mode"],
            "goal": spec.get("goal"),
            "repo": spec.get("repo"),
            "base_branch": spec.get("base_branch"),
            "created_at": project["created_at"],
            "updated_at": project["updated_at"],
        }
    )


@ui_router.get("/projects")
async def list_projects(svc: Services = Depends(services)):
    out = []
    for project in await svc.store.list_projects():
        view = _project_view(project)
        tasks = await svc.store.list_tasks(project["id"])
        view["task_counts"] = {}
        for task in tasks:
            view["task_counts"][task["status"]] = view["task_counts"].get(task["status"], 0) + 1
        view["active_runs"] = len(await svc.store.active_runs(project["id"]))
        out.append(view)
    return out


@ui_router.post("/projects")
async def create_project(body: SpecBody, svc: Services = Depends(services)):
    return _project_view(await svc.dispatcher.create_project(body.yaml))


# Task bodies are heavy and only the task page shows them; that page fetches /tasks/{id}.
_BOARD_HIDDEN_TASK_FIELDS = frozenset({"description", "review_notes"})


def _json_with_etag(request: Request, payload: Any) -> Response:
    """JSON with a weak ETag over the body: an unchanged board answers 304 with no body."""
    body = json.dumps(jsonable_encoder(payload), separators=(",", ":"), sort_keys=True).encode()
    etag = f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@ui_router.get("/projects/{project_id}")
async def get_project(project_id: str, request: Request, svc: Services = Depends(services)):
    project = await _project_or_404(svc, project_id)
    store = svc.store
    agents = await store.list_agents(project_id)
    runner = svc.dispatcher.runner
    spec = spec_of(project)
    roles = await store.agent_roles(project_id)
    for agent in agents:
        agent["account"] = runner.account_of(agent_target(agent))
        agent["roles"] = roles.get(agent["id"], {"counts": {}, "now": None, "last": None})
        agent["fixed_role"] = _fixed_role(agent["kind"])
        agent["tier"] = None if agent["kind"] == "chief" else svc.dispatcher.tier_of(spec, agent)
    active = await store.active_runs(project_id)
    tasks = [
        {k: v for k, v in task.items() if k not in _BOARD_HIDDEN_TASK_FIELDS}
        for task in await store.list_tasks(project_id)
    ]
    view = _project_view(project)
    view.update(
        agents=_clean(agents),
        tasks=_clean(tasks),
        active_runs=_clean(
            [
                {k: v for k, v in run.items() if k not in ("prompt", "instructions")}
                for run in active
            ]
        ),
        recent_runs=_clean(await store.list_runs(project_id=project_id, limit=50)),
        messages=_clean(await store.list_messages(project_id, limit=50)),
        quota=await _quota_view(svc, project_id),
    )
    return _json_with_etag(request, view)


@ui_router.get("/projects/{project_id}/spec")
async def get_project_spec(project_id: str, svc: Services = Depends(services)):
    project = await _project_or_404(svc, project_id)
    return {"spec_yaml": project["spec_yaml"]}


@ui_router.put("/projects/{project_id}/spec")
async def update_spec(project_id: str, body: SpecBody, svc: Services = Depends(services)):
    await _project_or_404(svc, project_id)
    return _project_view(await svc.dispatcher.update_spec(project_id, body.yaml))


@ui_router.delete("/projects/{project_id}")
async def delete_project(project_id: str, svc: Services = Depends(services)):
    await svc.dispatcher.delete_project(project_id)
    return {"ok": True}


@ui_router.put("/projects/{project_id}/merge-mode")
async def merge_mode(project_id: str, body: MergeModeBody, svc: Services = Depends(services)):
    if body.mode not in ("auto", "human_gate"):
        raise HTTPException(422, "mode must be auto or human_gate")
    await _project_or_404(svc, project_id)
    await svc.store.set_merge_mode(project_id, body.mode)
    await svc.bus.emit("merge_mode", {"mode": body.mode}, project_id=project_id)
    return {"ok": True}


@ui_router.post("/projects/{project_id}/tasks")
async def user_create_task(project_id: str, body: TaskBody, svc: Services = Depends(services)):
    return _clean(await _create_task(svc, project_id, body, "user"))


@ui_router.post("/tasks/{task_id}/assign")
async def user_assign(task_id: str, body: AssignBody, svc: Services = Depends(services)):
    return _clean(
        await svc.dispatcher.assign_task(task_id, body.agent, body.tier, body.why, "user")
    )


@ui_router.put("/projects/{project_id}/goal")
async def update_goal(project_id: str, body: GoalBody, svc: Services = Depends(services)):
    await _project_or_404(svc, project_id)
    return _project_view(await svc.dispatcher.update_goal(project_id, body.goal))


@ui_router.post("/projects/{project_id}/messages")
async def user_message(project_id: str, body: MessageBody, svc: Services = Depends(services)):
    return _clean(await svc.dispatcher.send_message(project_id, body.to, body.body, None))


@ui_router.post("/tasks/{task_id}/{action}")
async def task_action(task_id: str, action: str, svc: Services = Depends(services)):
    actions = {
        "approve": svc.dispatcher.human_approve,
        "revert": svc.dispatcher.revert,
        "retry": svc.dispatcher.retry_task,
        "cancel": svc.dispatcher.cancel_task,
    }
    if action not in actions:
        raise HTTPException(404, "unknown action")
    return _clean(await actions[action](task_id))


@ui_router.get("/tasks/{task_id}")
async def get_task(task_id: str, svc: Services = Depends(services)):
    task = await svc.store.get_task(task_id)
    if not task:
        raise HTTPException(404, "no such task")
    return _clean(
        {
            **task,
            "runs": await svc.store.list_runs(task_id=task_id),
            "checkpoints": await svc.store.list_checkpoints(task_id),
        }
    )


@ui_router.get("/agents/{agent_id}")
async def get_agent(agent_id: str, svc: Services = Depends(services)):
    agent = await svc.store.get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "no such agent")
    runs = await svc.store.list_runs(agent_id=agent_id, limit=100)
    latest = await svc.store.get_run(runs[0]["id"]) if runs else None
    handoffs = await svc.store.list_events(agent_id=agent_id, kinds=["handoff"], limit=100)
    agent["account"] = svc.dispatcher.runner.account_of(agent_target(agent))
    return _clean({"agent": agent, "runs": runs, "latest_run": latest, "handoffs": handoffs})


# Every event kind the control plane emits, for `exclude` filtering.
_EVENT_KINDS = [
    "project_created", "project_started", "project_paused", "project_stopped", "project_done",
    "spec_updated", "goal_changed", "merge_mode", "agent_added", "task_created", "task_assigned",
    "task_review", "task_done", "task_failed", "task_requeued", "task_cancelled", "verdict",
    "merged", "merge_failed", "merge_deferred", "needs_approval", "reverted", "handoff",
    "run_started", "run_finished", "waiting", "all_exhausted", "account_held", "message",
    "human_request", "checkpoint", "text", "thinking", "tool_call", "tool_result", "error",
    "rate_limited", "result", "session", "usage", "quota", "raw", "stderr",
]  # fmt: skip

TRANSCRIPT_KINDS = [
    "run_started",
    "text",
    "thinking",
    "tool_call",
    "tool_result",
    "error",
    "rate_limited",
    "checkpoint",
    "result",
    "run_finished",
]


@ui_router.get("/agents/{agent_id}/transcript")
async def agent_transcript(
    agent_id: str, runs: int = Query(6, ge=1, le=50), svc: Services = Depends(services)
):
    """The agent's chat session: its latest runs (prompt + what it said and did), oldest first,
    plus messages sent to it. Live updates arrive on /api/stream with the same event shape."""
    agent = await svc.store.get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "no such agent")
    agent["account"] = svc.dispatcher.runner.account_of(agent_target(agent))
    project = await svc.store.get_project(agent["project_id"])
    if project and agent["kind"] != "chief":
        agent["tier"] = svc.dispatcher.tier_of(spec_of(project), agent)
    recent = await svc.store.list_runs(agent_id=agent_id, limit=runs)
    out = []
    for summary in reversed(recent):
        run = await svc.store.get_run(summary["id"])
        events = await svc.store.list_events(
            run_id=run["id"], kinds=TRANSCRIPT_KINDS, limit=600, newest=True
        )
        run.pop("instructions", None)
        out.append({**run, "events": events})
    messages = [
        m for m in await svc.store.list_messages(agent["project_id"]) if m["to_agent"] == agent_id
    ]
    # Live events after this id are new; older ones are already reflected (or out of range).
    last_id = await svc.store.max_event_id()
    return _clean({"agent": agent, "runs": out, "messages": messages, "last_event_id": last_id})


@ui_router.post("/agents/swap")
async def user_swap(body: SwapBody, svc: Services = Depends(services)):
    return _clean(
        await svc.dispatcher.swap_agent(
            body.agent_id, _target(body), body.reason or "manual", "user"
        )
    )


@ui_router.post("/projects/{project_id}/agents")
async def user_add_agent(project_id: str, body: RoleBody, svc: Services = Depends(services)):
    return _clean(await svc.dispatcher.add_agent(project_id, body.role))


@ui_router.get("/runs/{run_id}")
async def get_run(run_id: str, svc: Services = Depends(services)):
    run = await svc.store.get_run(run_id)
    if not run:
        raise HTTPException(404, "no such run")
    return _clean(run)


@ui_router.post("/runs/{run_id}/kill")
async def kill_run(run_id: str, svc: Services = Depends(services)):
    killed = await svc.dispatcher.runner.kill(run_id, "killed by user")
    return {"killed": killed}


@ui_router.get("/events")
async def list_events(
    project_id: str | None = None,
    run_id: str | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
    after: int = 0,
    kinds: str | None = None,
    exclude: str | None = None,
    limit: int = Query(300, le=2000),
    newest: bool = True,
    svc: Services = Depends(services),
):
    if exclude and not kinds:
        # The board's history skips bulky output (tool results, thinking); Sessions has it.
        kinds = ",".join(k for k in _EVENT_KINDS if k not in set(exclude.split(",")))
    events = await svc.store.list_events(
        project_id,
        run_id,
        agent_id,
        task_id,
        after,
        kinds.split(",") if kinds else None,
        limit,
        newest=newest and after == 0,
    )
    return _clean(events)


@ui_router.get("/stream")
async def stream(
    request: Request, project_id: str | None = None, svc: Services = Depends(services)
):
    queue = svc.bus.subscribe(project_id)

    async def body():
        try:
            yield "retry: 3000\n\n"
            closing = asyncio.ensure_future(svc.bus.closing.wait())
            try:
                while not closing.done() and not await request.is_disconnected():
                    getter = asyncio.ensure_future(queue.get())
                    done, _ = await asyncio.wait(
                        {getter, closing}, timeout=15, return_when=asyncio.FIRST_COMPLETED
                    )
                    if getter not in done:
                        getter.cancel()
                        if not closing.done():
                            yield ": keepalive\n\n"
                        continue
                    event = getter.result()
                    yield f"id: {event['id']}\ndata: {json.dumps(event, default=str)}\n\n"
            finally:
                closing.cancel()
        finally:
            svc.bus.unsubscribe(queue)

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@ui_router.websocket("/ws")
async def live_socket(websocket: WebSocket, project_id: str | None = None):
    """Live events over a WebSocket. Browsers cap plain HTTP at 6 connections per server, and
    an EventSource holds one forever; WebSockets have their own, much larger pool, so open
    dashboard tabs no longer starve each other's requests."""
    policy = getattr(websocket.app.state, "access_policy", None)
    if policy is not None:
        refusal = await policy.refusal(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
            websocket.headers.get("tailscale-user-login"),
            websocket.client.host if websocket.client else None,
        )
        if refusal:
            await websocket.close(code=4403, reason=refusal)
            return
    svc = websocket.app.state.services
    await websocket.accept()
    queue = svc.bus.subscribe(project_id)
    closing = asyncio.ensure_future(svc.bus.closing.wait())
    receiver = asyncio.ensure_future(websocket.receive())
    try:
        while not closing.done():
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait(
                {getter, closing, receiver}, timeout=25, return_when=asyncio.FIRST_COMPLETED
            )
            if receiver in done:
                getter.cancel()
                if receiver.result().get("type") == "websocket.disconnect":
                    break
                receiver = asyncio.ensure_future(websocket.receive())
                continue
            if getter not in done:
                getter.cancel()
                if not closing.done():
                    await websocket.send_text('{"kind":"keepalive"}')
                continue
            await websocket.send_text(json.dumps(getter.result(), default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        closing.cancel()
        receiver.cancel()
        svc.bus.unsubscribe(queue)
        with contextlib.suppress(RuntimeError):
            await websocket.close()


@ui_router.get("/quota")
async def quota(project_id: str | None = None, svc: Services = Depends(services)):
    return await _quota_view(svc, project_id)


@ui_router.post("/quota/poll")
async def quota_poll(svc: Services = Depends(services)):
    samples = await svc.quota.poll_once()
    return {"samples": len(samples)}


@ui_router.post("/quota/holds")
async def add_hold(body: HoldBody, svc: Services = Depends(services)):
    from datetime import UTC, datetime, timedelta

    await svc.store.set_hold(
        body.account, datetime.now(UTC) + timedelta(minutes=body.minutes), body.reason
    )
    await svc.bus.emit("account_held", {"account": body.account, "reason": body.reason})
    svc.dispatcher.wake()
    return {"ok": True}


@ui_router.delete("/quota/holds/{account}")
async def clear_hold(account: str, svc: Services = Depends(services)):
    await svc.store.clear_hold(account)
    svc.dispatcher.wake()
    return {"ok": True}


@ui_router.get("/harnesses")
async def harnesses(svc: Services = Depends(services)):
    from swarm.catalog import TIER_GUIDE, TIERS, catalog

    installed = {name for name in svc.dispatcher.runner.adapters if name != "fake"}
    return {
        "harnesses": sorted(installed),
        "catalog": [
            {**entry.view(installed), "account": _account_or_none(svc, entry.target)}
            for entry in catalog()
            if entry.listed
        ],
        "tiers": list(TIERS),
        "tier_guide": TIER_GUIDE,
        "kinds": [kind.value for kind in RoleKind],
    }


def _account_or_none(svc: Services, target: Target) -> str | None:
    try:
        return svc.dispatcher.runner.account_of(target)
    except KeyError:
        return None


@ui_router.post("/audit/view")
async def audit_view(body: ViewBody, request: Request, svc: Services = Depends(services)):
    """The dashboard reports each screen it shows, so reviews can see what people looked at."""
    await svc.store.add_audit(
        getattr(request.state, "actor", "local"),
        "screen",
        "view",
        project_id=body.project_id,
        target=body.screen,
        details={k: str(v)[:200] for k, v in list(body.details.items())[:10]},
    )
    return {"ok": True}


@ui_router.get("/audit")
async def audit_log(
    project_id: str | None = None,
    actor: str | None = None,
    actor_kind: str | None = None,
    before_id: int | None = None,
    limit: int = Query(200, le=1000),
    svc: Services = Depends(services),
):
    return _clean(await svc.store.list_audit(project_id, actor, actor_kind, before_id, limit))


@ui_router.get("/performance")
async def performance(project_id: str | None = None, svc: Services = Depends(services)):
    """Scorecards for performance reviews: per agent and per model."""
    data = await svc.store.performance(project_id)
    actions = await svc.store.list_audit(project_id=project_id, limit=1000)
    by_actor: dict[str, int] = {}
    for row in actions:
        by_actor[row["actor"]] = by_actor.get(row["actor"], 0) + 1
    return _clean({**data, "actions_by_actor": by_actor})


class PaneBody(BaseModel):
    pane: str


@ui_router.get("/system/access")
async def system_access():
    """What macOS lets the agents do, checked from inside the running service."""
    return {"checks": macaccess.as_dicts(await macaccess.checks())}


@ui_router.post("/system/open")
async def system_open(body: PaneBody):
    """Open a System Settings pane on this Mac (only the known privacy panes)."""
    url = macaccess.SETTINGS_PANES.get(body.pane)
    if url is None:
        raise HTTPException(404, "unknown settings pane")
    code, output = await macaccess.run(["open", url])
    if code:
        raise HTTPException(500, output.strip() or "could not open System Settings")
    return {"ok": True}


@ui_router.post("/system/automation")
async def system_automation():
    return {"results": await macaccess.request_automation()}


# Registered last so the specific /projects/{id}/... routes above match first.
@ui_router.post("/projects/{project_id}/{action}")
async def project_action(project_id: str, action: str, svc: Services = Depends(services)):
    statuses = {"start": "running", "pause": "paused", "stop": "stopped"}
    if action not in statuses:
        raise HTTPException(404, "unknown action")
    await svc.dispatcher.set_status(project_id, statuses[action])
    return _project_view(await _project_or_404(svc, project_id))


_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico"})


def _cache_control(relative: Path) -> str:
    """Hashed build assets never change; fonts and images get a day and then revalidate; pages
    always revalidate, or browsers keep showing the old dashboard after a deploy."""
    if relative.parts[:2] == ("_next", "static"):
        return "public, max-age=31536000, immutable"
    if relative.parts[:1] in (("fonts",), ("icons",)) or relative.suffix.lower() in _IMAGE_SUFFIXES:
        return "public, max-age=86400, must-revalidate"
    return "no-cache"


def _weak_etag(stat_result: os.stat_result) -> str:
    """Weak because gzip changes the bytes on the wire but not the file it came from."""
    return f'W/"{stat_result.st_size:x}-{stat_result.st_mtime_ns:x}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison of an If-None-Match header against one ETag."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    opaque = etag.removeprefix("W/")
    return any(
        candidate.strip().removeprefix("W/") == opaque for candidate in if_none_match.split(",")
    )


def _static_file_response(request: Request, root: Path, path: Path) -> Response:
    stat_result = path.stat()
    etag = _weak_etag(stat_result)
    headers = {"ETag": etag, "Cache-Control": _cache_control(path.relative_to(root))}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return FileResponse(path, headers=headers, stat_result=stat_result)


def build_app(svc: Services | None, web_dist: Path | None, lifespan=None) -> FastAPI:
    app = FastAPI(title="Swarm", lifespan=lifespan)
    # Registered first so it is the innermost middleware. Outer BaseHTTPMiddleware layers (auth,
    # audit) re-chunk bodies, which would make GZip treat every response as a stream and ignore
    # minimum_size. Starlette's GZip skips text/event-stream, so SSE is never buffered.
    app.add_middleware(GZipMiddleware, minimum_size=500)
    if svc is not None:
        app.state.services = svc

    @app.exception_handler(SwarmError)
    async def swarm_error(_: Request, error: SwarmError):
        return JSONResponse({"detail": str(error)}, 409)

    @app.get("/health")
    async def health():
        return {"ok": True}

    app.include_router(agent_router)
    app.include_router(ui_router)

    @app.middleware("http")
    async def audit(request: Request, call_next):
        """Record every user action and every agent swarmctl call (not dashboard polling)."""
        path = request.url.path
        agent_call = path.startswith("/api/agent/")
        user_action = path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS")
        if not (agent_call or user_action) or path == "/api/audit/view":
            return await call_next(request)
        started = time.monotonic()
        response = await call_next(request)
        services_ = getattr(request.app.state, "services", None)
        if services_ is None:
            return response
        route = request.scope.get("route")
        params = request.scope.get("path_params") or {}
        project_id = getattr(request.state, "project_id", None) or params.get("project_id")
        record = services_.store.add_audit(
            getattr(request.state, "actor", "local"),
            "agent" if agent_call else "user",
            f"{request.method} {getattr(route, 'path', path)}",
            project_id=project_id,
            target=path + (f"?{request.url.query}" if request.url.query else ""),
            status=response.status_code,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        task = asyncio.ensure_future(record)
        _AUDIT_TASKS.add(task)
        task.add_done_callback(_AUDIT_TASKS.discard)
        return response

    if web_dist is not None:

        @app.get("/{path:path}", include_in_schema=False)
        async def static(request: Request, path: str):
            root = web_dist.resolve()
            candidates = [root / path, root / f"{path}.html", root / path / "index.html"]
            for candidate in candidates:
                resolved = candidate.resolve()
                if resolved.is_file() and resolved.is_relative_to(root):
                    return _static_file_response(request, root, resolved)
            index = root / "index.html"
            if index.is_file():
                return _static_file_response(request, root, index)
            return JSONResponse({"detail": "web UI not built; run `npm run build` in web/"}, 404)

    return app
