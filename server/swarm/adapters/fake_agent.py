# ABOUTME: A scripted stand-in for a real coding agent, used by tests and dry runs. It emits
# ABOUTME: JSON lines and talks to the control plane through swarmctl like a real agent would.
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

# Tokens are estimated from characters (about four per token) so that a run's usage moves with
# the prompt and instructions it was sent, which is what the no-harm bench guards.
CHARS_PER_TOKEN = 4
_chars = {"input": 0, "output": 0}


def emit(kind: str, **data) -> None:
    if kind == "text":
        _chars["output"] += len(data.get("text", ""))
    if kind == "result":
        data = {
            **data,
            "input_tokens": math.ceil(_chars["input"] / CHARS_PER_TOKEN),
            "output_tokens": math.ceil(_chars["output"] / CHARS_PER_TOKEN),
        }
    print(json.dumps({"type": kind, **data}), flush=True)


def ctl(*args: str) -> None:
    if os.environ.get("SWARM_URL"):
        subprocess.run([sys.executable, "-m", "swarm.ctl", *args], check=True)


def main() -> int:
    mode, prompt = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""
    instructions = sys.argv[3] if len(sys.argv) > 3 else ""
    _chars["input"] = len(prompt) + len(instructions)
    emit("session", session_id=f"fake-{os.environ.get('SWARM_RUN_ID', 'x')}")
    if mode == "fail":
        emit("error", message="something broke")
        return 1
    if mode == "ratelimit":
        emit("rate_limited", message="usage limit reached", used_pct=100.0)
        return 1
    if mode == "balance402":
        # What Grok Build prints when its prepaid usage balance runs out.
        print("Error: Internal error: {", file=sys.stderr, flush=True)
        print(
            '  "message": "API error (status 402 Payment Required): usage balance exhausted",',
            file=sys.stderr,
            flush=True,
        )
        return 1
    if mode == "hang":
        time.sleep(3600)
        return 0
    if mode == "quota95":
        emit("quota", window="five_hour", used_pct=95.0)
    if mode == "idle":
        # A chief with nothing to plan: it reads its board and stops.
        emit("text", text="nothing to do")
        emit("result", success=True)
        return 0
    if mode == "chief":
        if "No tasks yet" in prompt:
            ctl(
                "task",
                "create",
                "--title",
                "build it",
                "--role",
                "builder",
                "--description",
                "do the work",
            )
        emit("text", text="planned")
        emit("result", success=True)
        return 0
    if mode == "chief-team":
        if "No tasks yet" in prompt:
            ctl(
                "task",
                "create",
                "--title",
                "build it",
                "--tier",
                "cheap",
                "--why",
                "simple file write",
                "--description",
                "do the work",
            )
        emit("text", text="planned")
        emit("result", success=True)
        return 0
    if mode == "idle":
        # A chief with nothing to plan: answers without creating tasks (staging smoke runs).
        emit("text", text="nothing to plan")
        emit("result", success=True)
        return 0
    if mode == "mute-review":
        # A reviewer that writes its verdict in prose and never records it.
        emit("text", text="Verdict: approve. Looks good.")
        emit("result", success=True)
        return 0
    if mode == "reject":
        ctl("verdict", "reject", "--notes", "rename the file")
        emit("result", success=True)
        return 0
    if mode == "verify":
        ctl("verdict", "approve", "--notes", "looks fine")
        emit("result", success=True)
        return 0
    name = f"fake-{os.environ.get('SWARM_TASK_ID', 'task')}.txt"
    Path(name).write_text(prompt[:200])
    emit("tool_call", name="write", input=name)
    emit("text", text="wrote file")
    ctl("done", "--summary", f"wrote {name}")
    emit("result", success=True, cost_usd=0.01)
    return 0


if __name__ == "__main__":
    sys.exit(main())
