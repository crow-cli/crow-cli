"""Redis (wake bus + celery broker) and Brave API key wiring in init.

Real code paths: run_init writes compose.yaml/.env from the COMPOSE_YAML
template — no mocks beyond the terminal prompts themselves.
"""

import os

import yaml

from crow_cli.cli.init_cmd import run_init
from crow_cli.config.default.defaults import COMPOSE_YAML

_CLEAN_PREFIXES = ("LLM_", "YES_INSTALL_", "RUSTFS_", "POSTGRES_", "REDIS_", "BRAVE_")


def _clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith(_CLEAN_PREFIXES):
            monkeypatch.delenv(key, raising=False)


def test_compose_template_parses_with_redis():
    d = yaml.safe_load(COMPOSE_YAML)
    assert "redis" in d["services"]
    assert "redis_data" in d["volumes"]
    svc = d["services"]["redis"]
    assert svc["ports"] == ["${REDIS_PORT}:6379"]
    assert svc["command"] == ["redis-server", "--appendonly", "yes"]
    assert "redis_data:/data" in svc["volumes"]


def test_run_init_yes_mode_always_installs_redis(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("REDIS_PORT", "6380")  # existing env honored

    run_init(config_dir=tmp_path, yes=True, source=False)

    compose = yaml.safe_load((tmp_path / "compose.yaml").read_text())
    assert "redis" in compose["services"]
    assert "redis_data" in compose["volumes"]
    assert "REDIS_PORT=6380" in (tmp_path / ".env").read_text()


def test_run_init_yes_mode_picks_up_brave_key(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("BRAVE_API_KEY", "brave-test-key")

    run_init(config_dir=tmp_path, yes=True, source=False)

    env_text = (tmp_path / ".env").read_text()
    assert "BRAVE_API_KEY=brave-test-key" in env_text
    assert "brave-test-key" not in (tmp_path / "compose.yaml").read_text()


def test_run_init_interactive_brave_key_and_redis_only(tmp_path, monkeypatch):
    """Brave key entered, rustfs/postgres declined → redis-only compose,
    key in .env (owner-only), never in compose."""
    _clean_env(monkeypatch)

    # provider name, base url, brave key — provider API key via getpass is
    # empty so no model fetch happens
    prompt_answers = iter(["testprov", "http://localhost:1234", "brave-test-key"])
    monkeypatch.setattr(
        "rich.prompt.Prompt.ask", staticmethod(lambda *a, **k: next(prompt_answers))
    )
    monkeypatch.setattr("getpass.getpass", lambda *a, **k: "")

    def confirm(question, *a, **k):
        if "RustFS" in question or "PostgreSQL" in question:
            return False
        if "another provider" in question:
            return False
        return True  # looks-good

    monkeypatch.setattr("rich.prompt.Confirm.ask", staticmethod(confirm))

    run_init(config_dir=tmp_path, yes=False, source=False)

    compose = yaml.safe_load((tmp_path / "compose.yaml").read_text())
    assert list(compose["services"]) == ["redis"]
    env_text = (tmp_path / ".env").read_text()
    assert "BRAVE_API_KEY=brave-test-key" in env_text
    assert "REDIS_PORT=6379" in env_text
    assert "brave-test-key" not in (tmp_path / "compose.yaml").read_text()
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
