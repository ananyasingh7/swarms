# ABOUTME: Guards that test subprocesses (fake agents, swarmctl shim) run this checkout's code
# ABOUTME: and that each checkout tests against its own database.
import os
import subprocess
import sys

from swarm.runner import scrubbed_environ
from tests.conftest import SERVER_DIR, TEST_DB


def test_fake_agent_subprocess_imports_this_checkout(tmp_path):
    """Agents run from a task worktree; they must not fall back to the venv's editable install."""
    found = subprocess.run(
        [sys.executable, "-c", "import swarm; print(swarm.__file__)"],
        cwd=tmp_path,
        env=scrubbed_environ(dict(os.environ)),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert found == str(SERVER_DIR / "swarm" / "__init__.py")


def test_default_test_database_is_per_checkout():
    assert TEST_DB.startswith("swarm_test_") and TEST_DB != "swarm_test"
