# ABOUTME: Tests for the macOS access checks: pmset parsing and the checklist built from probes,
# ABOUTME: with commands faked so the suite never touches real system settings.
import pytest

from swarm import macaccess

PMSET = " autorestart          0\n sleep                1 (sleep prevented by powerd)\n"
ASSERTIONS = '   pid 42(swarm): [0x1] 00:01:00 PreventUserIdleSystemSleep named: "Swarm agents are working"\n'


def fake(outputs):
    async def runner(argv):
        return 0, outputs.get(argv[0] + (" " + argv[-1] if argv[0] == "pmset" else ""), "")

    return runner


def test_parse_pmset():
    power = macaccess.parse_pmset(PMSET, ASSERTIONS)
    assert power == {"autorestart": "0", "sleep": "1", "awake_assertion": True}


async def test_checklist_reports_gaps_with_fixes(monkeypatch):
    monkeypatch.setattr(macaccess, "full_disk_access", lambda: False)
    monkeypatch.setattr(macaccess, "accessibility_trusted", lambda: True)
    monkeypatch.setattr(macaccess, "screen_recording_allowed", lambda: None)
    monkeypatch.setattr(macaccess, "input_monitoring_allowed", lambda: False)
    runner = fake(
        {"pmset -g": PMSET, "pmset assertions": ASSERTIONS, "fdesetup": "FileVault is On."}
    )
    checks = {
        c.id: c
        for c in await macaccess.checks(
            runner, launched_by="/x/Swarm Agents.app/Contents/MacOS/swarm"
        )
    }
    assert checks["launcher"].status == "ok"
    assert checks["full_disk"].status == "missing" and checks["full_disk"].pane == "full_disk"
    assert checks["accessibility"].status == "ok"
    assert checks["screen_recording"].status == "unknown"
    assert checks["awake"].status == "ok"
    assert checks["autorestart"].command == "sudo pmset -a autorestart 1"
    assert checks["filevault"].status == "warn"


async def test_launcher_warning_when_not_started_by_the_app(monkeypatch):
    runner = fake({"pmset -g": PMSET, "pmset assertions": "", "fdesetup": "FileVault is Off."})
    checks = {c.id: c for c in await macaccess.checks(runner, launched_by="python3.13")}
    assert checks["launcher"].status == "warn" and checks["awake"].status == "warn"
    assert checks["filevault"].status == "ok"


async def test_request_automation_reports_each_app():
    async def runner(argv):
        return (0, "System Events") if "System Events" in argv[-1] else (1, "Not authorized")

    results = await macaccess.request_automation(runner)
    assert [(r["app"], r["allowed"]) for r in results] == [
        ("System Events", True),
        ("Finder", False),
    ]


@pytest.mark.parametrize("pane", sorted(macaccess.SETTINGS_PANES))
def test_settings_urls_are_system_settings_links(pane):
    assert macaccess.SETTINGS_PANES[pane].startswith("x-apple.systempreferences:")


def test_full_disk_access_probes_several_locations(tmp_path):
    assert macaccess.full_disk_access(tmp_path) is False
    (tmp_path / "Library" / "Messages").mkdir(parents=True)
    assert macaccess.full_disk_access(tmp_path) is True
