"""Isolated deployment fixtures; no Docker or application database is touched."""

import json

import pytest
from telemax_maintenance.config import Config
from telemax_maintenance.runner import Runner


@pytest.fixture
def config_file(tmp_path):
    """Create a fake checkout and a separate runner configuration."""
    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "deploy" / "docker-compose.yml").write_text("services: {}\n")
    (repo / "VERSION").write_text("0.1.0\n")
    path = tmp_path / "maintenance.toml"
    values = {
        "deployment": "telemax-test",
        "repo_root": str(repo),
        "state_dir": str(tmp_path / "state"),
    }
    path.write_text(
        "\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items()),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def config(config_file):
    """Load the isolated configuration through production validation."""
    return Config.load(config_file)


@pytest.fixture
def runner(config):
    """Build a runner whose state is confined to pytest's temporary directory."""
    return Runner(config)
