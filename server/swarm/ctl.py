# ABOUTME: `swarmctl`, the client agents use to talk to the control plane from any harness's
# ABOUTME: shell. Stdlib only; authenticates with the per-run SWARM_TOKEN in its environment.
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


class CtlError(RuntimeError):
    pass


def call(method: str, path: str, body: dict | None = None) -> Any:
    base = os.environ.get("SWARM_URL")
    token = os.environ.get("SWARM_TOKEN")
    if not base or not token:
        raise CtlError("SWARM_URL/SWARM_TOKEN are not set; swarmctl only works inside a swarm run")
    if not base.startswith(("http://", "https://")):
        raise CtlError(f"SWARM_URL must be http(s), got {base!r}")
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/api/agent{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except (ValueError, AttributeError):
            pass
        raise CtlError(f"{error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise CtlError(f"control plane unreachable: {error.reason}") from error


def _text(value: str) -> str:
    """Allow `-` to read long text from stdin."""
    return sys.stdin.read() if value == "-" else value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="swarmctl", description="Talk to the swarm control plane.")
    sub = root.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show the board")
    done = sub.add_parser("done", help="mark your task complete")
    done.add_argument("--summary", required=True)
    fail = sub.add_parser("fail", help="give up on your task")
    fail.add_argument("--reason", required=True)
    checkpoint = sub.add_parser("checkpoint", help="save handoff notes")
    checkpoint.add_argument("--summary", required=True)
    msg = sub.add_parser("msg", help="message an agent (or 'chief' / 'user')")
    msg.add_argument("to")
    msg.add_argument("body")
    human = sub.add_parser("human", help="ask the human something")
    human.add_argument("question")
    verdict = sub.add_parser("verdict", help="verifier verdict")
    verdict.add_argument("decision", choices=["approve", "reject"])
    verdict.add_argument("--notes", required=True)
    sub.add_parser("quota", help="provider quota health")

    task = sub.add_parser("task", help="task commands")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    create = task_sub.add_parser("create")
    create.add_argument("--title", required=True)
    create.add_argument("--description", default="")
    create.add_argument("--depends", default="")
    create.add_argument("--agent", help="the teammate who should do it")
    create.add_argument("--tier", help="or: any free teammate of this tier")
    create.add_argument("--role", help="or: any agent of this role (role-based projects)")
    create.add_argument("--mode", default="work", choices=["work", "research"])
    create.add_argument("--why", default="", help="one line: why this agent or tier")
    assign = task_sub.add_parser("assign", help="re-route a ready task")
    assign.add_argument("id")
    assign.add_argument("--agent")
    assign.add_argument("--tier")
    assign.add_argument("--why", default="")
    task_sub.add_parser("list")
    for name in ("cancel", "retry"):
        task_sub.add_parser(name).add_argument("id")

    agent = sub.add_parser("agent", help="agent commands (chief)")
    agent_sub = agent.add_subparsers(dest="agent_command", required=True)
    swap = agent_sub.add_parser("swap")
    swap.add_argument("agent_id")
    swap.add_argument("--harness", required=True)
    swap.add_argument("--model")
    swap.add_argument("--provider")
    swap.add_argument("--reason", default="")
    agent_sub.add_parser("add").add_argument("role")

    logs = sub.add_parser("logs", help="recent events of an agent or run (chief)")
    logs.add_argument("subject")
    logs.add_argument("--tail", type=int, default=40)

    project = sub.add_parser("project", help="project commands (chief)")
    project_sub = project.add_subparsers(dest="project_command", required=True)
    project_sub.add_parser("done").add_argument("--summary", required=True)
    return root


def _print_events(result: dict) -> None:
    run = result["run"]
    print(f"run {run['id']} {run['agent_id']} {run['harness']}:{run['model']} {run['status']}")
    for event in result["events"]:
        payload = event["payload"]
        text = payload.get("text") or payload.get("message") or payload.get("output") or ""
        if event["kind"] == "tool_call":
            text = f"{payload.get('name')} {payload.get('input')}"
        print(f"[{event['kind']}] {str(text)[:300]}")


def execute(args: argparse.Namespace) -> Any:
    command = args.command
    if command == "status":
        return call("GET", "/status")["board"]
    if command == "done":
        call("POST", "/done", {"summary": _text(args.summary)})
        return "task marked done"
    if command == "fail":
        call("POST", "/fail", {"reason": _text(args.reason)})
        return "task marked failed"
    if command == "checkpoint":
        call("POST", "/checkpoint", {"summary": _text(args.summary)})
        return "checkpoint saved"
    if command == "msg":
        call("POST", "/message", {"to": args.to, "body": _text(args.body)})
        return f"message sent to {args.to}"
    if command == "human":
        call("POST", "/human", {"reason": _text(args.question)})
        return "question sent to the human"
    if command == "verdict":
        call(
            "POST", "/verdict", {"approve": args.decision == "approve", "notes": _text(args.notes)}
        )
        return f"verdict recorded: {args.decision}"
    if command == "quota":
        return call("GET", "/quota")["accounts"]
    if command == "task":
        if args.task_command == "create":
            depends = [item.strip() for item in args.depends.split(",") if item.strip()]
            task = call(
                "POST",
                "/tasks",
                {
                    "title": args.title,
                    "role": args.role,
                    "agent": args.agent,
                    "tier": args.tier,
                    "mode": args.mode,
                    "why": args.why or None,
                    "description": _text(args.description),
                    "depends_on": depends,
                },
            )
            return task["id"]  # bare id so `ID=$(swarmctl task create ...)` works
        if args.task_command == "assign":
            body = {"agent": args.agent, "tier": args.tier, "why": args.why or None}
            task = call("POST", f"/tasks/{args.id}/assign", body)
            return f"{task['id']} → {task['assignee'] or 'tier ' + str(task['tier'])}"
        if args.task_command == "list":
            tasks = call("GET", "/tasks")
            lines = []
            for t in tasks:
                who = t["assignee"] or t["tier"] or t["role"] or "unassigned"
                lines.append(f"{t['id']} [{t['status']}] {who}: {t['title']}")
            return "\n".join(lines)
        call("POST", f"/tasks/{args.id}/{args.task_command}")
        return f"{args.task_command} {args.id}: ok"
    if command == "agent":
        if args.agent_command == "swap":
            agent = call(
                "POST",
                "/swap",
                {
                    "agent_id": args.agent_id,
                    "harness": args.harness,
                    "model": args.model,
                    "provider": args.provider,
                    "reason": args.reason,
                },
            )
            return f"{agent['id']} now {agent['harness']}:{agent['model'] or 'default'}"
        agent = call("POST", "/agents", {"role": args.role})
        return f"added {agent['id']}"
    if command == "logs":
        _print_events(call("GET", f"/logs/{args.subject}?tail={args.tail}"))
        return None
    if command == "project":
        call("POST", "/project/done", {"summary": _text(args.summary)})
        return "project marked done"
    raise CtlError(f"unknown command {command}")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = execute(args)
    except CtlError as error:
        print(f"swarmctl: {error}", file=sys.stderr)
        return 1
    if result is not None:
        print(result if isinstance(result, str) else json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
