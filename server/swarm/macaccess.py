# ABOUTME: Checks, from inside the control plane, what macOS lets Swarm's agents do (privacy grants,
# ABOUTME: sleep, restart, login) and how to fix each gap; opens the right System Settings pane.
from __future__ import annotations

import asyncio
import ctypes
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

APP_PATH = Path.home() / "Applications" / "Swarm Agents.app"
ASSERTION_NAME = "Swarm agents are working"
_PRIVACY = "x-apple.systempreferences:com.apple.preference.security?Privacy_"
SETTINGS_PANES = {
    "full_disk": _PRIVACY + "AllFiles",
    "accessibility": _PRIVACY + "Accessibility",
    "screen_recording": _PRIVACY + "ScreenCapture",
    "input_monitoring": _PRIVACY + "ListenEvent",
    "automation": _PRIVACY + "Automation",
    "developer_tools": _PRIVACY + "DevTools",
    "app_management": _PRIVACY + "AppBundles",
    "login_items": "x-apple.systempreferences:com.apple.LoginItems-Settings.extension",
}


@dataclass
class Check:
    id: str
    name: str
    status: str  # ok | missing | unknown | warn
    detail: str
    fix: str = ""
    pane: str | None = None  # a SETTINGS_PANES key the dashboard can open
    command: str | None = None  # a Terminal command the user must run (needs their password)


CommandRunner = Callable[[list[str]], Awaitable[tuple[int, str]]]


async def run(argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (OSError, TimeoutError) as error:
        return 1, str(error)
    return process.returncode or 0, out.decode(errors="replace")


def _framework(name: str):
    return ctypes.cdll.LoadLibrary(f"/System/Library/Frameworks/{name}.framework/{name}")


def accessibility_trusted() -> bool | None:
    try:
        fn = _framework("ApplicationServices").AXIsProcessTrusted
        fn.restype = ctypes.c_bool
        return bool(fn())
    except (OSError, AttributeError):
        return None


def screen_recording_allowed() -> bool | None:
    try:
        fn = _framework("CoreGraphics").CGPreflightScreenCaptureAccess
        fn.restype = ctypes.c_bool
        return bool(fn())
    except (OSError, AttributeError):
        return None


def input_monitoring_allowed() -> bool | None:
    try:
        fn = _framework("IOKit").IOHIDCheckAccess
        fn.restype = ctypes.c_uint32
        fn.argtypes = [ctypes.c_uint32]
        result = fn(1)  # kIOHIDRequestTypeListenEvent; 0 granted, 1 denied, 2 not decided
    except (OSError, AttributeError):
        return None
    return {0: True, 1: False}.get(result)


# Places only Full Disk Access opens. Several, because which ones exist (and which stay locked
# even with access, like the privacy database on some releases) varies by Mac and macOS version.
_FDA_PROBES = (
    "Library/Mail",
    "Library/Messages",
    "Library/Safari",
    "Library/Cookies",
    "Library/Application Support/com.apple.TCC",
)


def full_disk_access(home: Path | None = None) -> bool:
    """True when any Full Disk Access-only location can be listed."""
    home = home or Path.home()
    for relative in _FDA_PROBES:
        try:
            os.listdir(home / relative)
            return True
        except OSError:
            continue
    return False


def parse_pmset(settings: str, assertions: str) -> dict:
    def value(key: str) -> str | None:
        match = re.search(rf"^\s*{key}\s+(\d+)", settings, re.M)
        return match.group(1) if match else None

    return {
        "autorestart": value("autorestart"),
        "sleep": value("sleep"),
        "awake_assertion": ASSERTION_NAME in assertions,
    }


def _grant(check_id: str, name: str, granted: bool | None, why: str) -> Check:
    if granted:
        return Check(check_id, name, "ok", f"granted: {why}")
    return Check(
        check_id,
        name,
        "unknown" if granted is None else "missing",
        f"not granted: {why}",
        fix=f"Turn on Swarm Agents in System Settings > Privacy & Security > {name}.",
        pane=check_id,
    )


async def checks(runner: CommandRunner = run, launched_by: str | None = None) -> list[Check]:
    if launched_by is None:
        _, launched_by = await runner(["ps", "-o", "comm=", "-p", str(os.getppid())])
    via_app = launched_by.strip().endswith("Swarm Agents.app/Contents/MacOS/swarm")
    out: list[Check] = [
        Check(
            "launcher",
            "Runs as Swarm Agents.app",
            "ok" if via_app else "warn",
            "permissions granted to Swarm Agents.app reach every agent"
            if via_app
            else f"started by {launched_by.strip() or 'unknown'}; "
            "grants to Swarm Agents.app won't apply",
            fix="" if via_app else "Run ./scripts/install-service.sh",
        ),
        _grant(
            "full_disk",
            "Full Disk Access",
            full_disk_access(),
            "agents can read and write every file, including Desktop, Documents, Mail, Messages",
        ),
        _grant(
            "accessibility",
            "Accessibility",
            accessibility_trusted(),
            "agents can control the Mac: click, type, drive other apps",
        ),
        _grant(
            "screen_recording",
            "Screen & System Audio Recording",
            screen_recording_allowed(),
            "agents can take screenshots and see the screen",
        ),
        _grant(
            "input_monitoring",
            "Input Monitoring",
            input_monitoring_allowed(),
            "agents can watch keyboard and mouse input",
        ),
        Check(
            "automation",
            "Automation",
            "unknown",
            "macOS asks once per app an agent scripts (e.g. System Events, Finder); approve each",
            fix="Use 'Ask now' to raise the prompts for System Events and Finder while you are "
            "at the Mac.",
            pane="automation",
        ),
        Check(
            "developer_tools",
            "Developer Tools",
            "unknown",
            "lets agents run freshly built programs without Gatekeeper delays (cannot be "
            "checked from here)",
            fix="Add Swarm under Privacy & Security > Developer Tools.",
            pane="developer_tools",
        ),
    ]
    _, settings = await runner(["pmset", "-g"])
    _, assertions = await runner(["pmset", "-g", "assertions"])
    power = parse_pmset(settings, assertions)
    out.append(
        Check(
            "awake",
            "Stays awake",
            "ok" if power["awake_assertion"] else "warn",
            "Swarm holds a no-idle-sleep assertion while it runs"
            if power["awake_assertion"]
            else "no Swarm sleep assertion found; the Mac may idle-sleep",
        )
    )
    restart = power["autorestart"] == "1"
    out.append(
        Check(
            "autorestart",
            "Restart after power failure",
            "ok" if restart else "missing",
            "the Mac powers back on by itself after an outage"
            if restart
            else "after a power cut the Mac stays off",
            fix="" if restart else "Run in Terminal (asks for your password):",
            command=None if restart else "sudo pmset -a autorestart 1",
        )
    )
    _, filevault = await runner(["fdesetup", "status"])
    vault_on = "FileVault is On" in filevault
    out.append(
        Check(
            "filevault",
            "Starts by itself after a restart",
            "warn" if vault_on else "ok",
            "FileVault is on: after any restart the Mac waits at the unlock screen until "
            "someone types the password; then Swarm starts on its own"
            if vault_on
            else "Swarm starts at login",
            fix="Unlock once after each restart (or turn FileVault off and enable automatic "
            "login, which trades disk encryption for unattended restarts)."
            if vault_on
            else "",
        )
    )
    return out


def as_dicts(items: list[Check]) -> list[dict]:
    return [asdict(item) for item in items]


AUTOMATION_TARGETS = ("System Events", "Finder")


async def _slow(argv: list[str]) -> tuple[int, str]:
    return await run(argv, timeout=120)  # a prompt waits for someone to click


async def request_automation(runner: CommandRunner = _slow) -> list[dict]:
    """Script each target once so macOS raises its Automation prompt now, while someone is
    at the Mac, instead of in the middle of an agent's unattended run."""
    results = []
    for app in AUTOMATION_TARGETS:
        code, output = await runner(
            ["osascript", "-e", f'tell application "{app}" to get name'],
        )
        results.append({"app": app, "allowed": code == 0, "detail": output.strip()[:200]})
    return results
