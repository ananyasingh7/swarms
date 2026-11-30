# ABOUTME: Checks where the control plane reads its .env file from, so staging never reads prod's.
from swarm.config import DATA_DIR, env_file_path


def test_env_file_defaults_to_the_prod_data_dir(monkeypatch):
    monkeypatch.delenv("SWARM_ENV_FILE", raising=False)
    assert env_file_path() == str(DATA_DIR / ".env")


def test_env_file_can_be_moved_away_from_prod(monkeypatch, tmp_path):
    staging_env = tmp_path / "staging.env"
    monkeypatch.setenv("SWARM_ENV_FILE", str(staging_env))
    assert env_file_path() == str(staging_env)
