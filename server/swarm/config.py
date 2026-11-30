# ABOUTME: Control plane settings, overridable through SWARM_* environment variables
# ABOUTME: or ~/swarm-data/.env (SWARM_ENV_FILE moves that file). Paths, ports, database, and
# ABOUTME: polling cadences live here.
import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DATA_DIR = Path.home() / "swarm-data"


def env_file_path() -> str:
    """Staging runs point this at a file that does not exist, so prod's .env is never read."""
    return os.environ.get("SWARM_ENV_FILE", str(DATA_DIR / ".env"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SWARM_", env_file=env_file_path(), extra="ignore")

    data_dir: Path = DATA_DIR
    database_url: str = "postgresql://localhost/swarm"

    port: int = 8710
    listen_on_tailnet: bool = True
    tailscale_bin: str = "tailscale"
    # Tailnet logins allowed to use the dashboard remotely. Loopback is always allowed.
    allowed_tailscale_logins: list[str] = []
    # Host names the dashboard answers to besides localhost. serve.py adds this Mac's tailnet
    # address and MagicDNS name; anything else is refused (DNS-rebinding protection).
    allowed_hosts: list[str] = []
    # Extra folders agents are told never to touch, e.g. ["~/.hermes", "~/other-project"].
    protected_paths: list[str] = []
    cors_origins: list[str] = ["http://localhost:3010", "http://127.0.0.1:3010"]

    # Where the static web build is served from (web/out after `npm run build`).
    web_dist: Path = Path(__file__).resolve().parents[2] / "web" / "out"

    dispatch_interval_seconds: float = 5.0
    quota_poll_seconds: float = 60.0
    # Where codex writes its session rollouts; the newest one carries rate limits.
    codex_sessions_dir: Path = Path.home() / ".codex" / "sessions"
    # Read-only source for OPENROUTER_API_KEY when it is not set in the swarm .env.
    hermes_env_file: Path = Path.home() / ".hermes" / ".env"
    openrouter_api_key: str | None = None

    # `hermes send` target for alerts, e.g. "discord:#swarm". Empty disables alerts.
    alert_target: str = ""

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    def resolved_openrouter_key(self) -> str | None:
        """The swarm's own key wins; otherwise copy only OPENROUTER_API_KEY from Hermes."""
        if self.openrouter_api_key:
            return self.openrouter_api_key
        try:
            lines = self.hermes_env_file.read_text().splitlines()
        except OSError:
            return None
        for line in lines:
            if line.startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
        return None
