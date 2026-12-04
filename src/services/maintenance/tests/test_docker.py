"""Subprocess boundaries for the local, non-shell Docker adapter."""

import io
import json
import os
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from telemax_maintenance.config import BackupConfig
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import BackupError, CommandTimeout


@pytest.fixture
def adapter(config):
    """Construct the adapter without relaxing the production platform guard."""
    settings = BackupConfig(config.state_dir / "backups", (), ("app",))
    result = Docker.__new__(Docker)
    result.config = replace(config, backup=settings)
    result.settings = settings
    result.lock_fd = None
    return result


def test_call_streams_artifacts_without_a_shell_or_password_output(
    adapter, monkeypatch
):
    """Artifacts are file descriptors, not stdout captured into memory or logs."""
    target = io.BytesIO()
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=None))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("COMPOSE_FILE", "unexpected.yml")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "wrong")
    assert adapter.call(["export", "a" * 64], output=target) == b""
    args, kwargs = run.call_args
    assert args[0] == ["docker", "export", "a" * 64]
    assert kwargs["stdout"] is target
    assert kwargs["shell"] is False
    assert not any(key.startswith("COMPOSE_") for key in kwargs["env"])
    assert kwargs["timeout"] == 1800


def test_children_inherit_the_lock_when_supplied(adapter, monkeypatch):
    """A surviving Docker client keeps the deployment lock after worker death."""
    adapter.lock_fd = 123
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=b""))
    monkeypatch.setattr(subprocess, "run", run)
    adapter.call(["version"])
    assert run.call_args.kwargs["pass_fds"] == (123,)


@pytest.mark.parametrize("problem", ["failed", "timeout", "missing"])
def test_command_failure_does_not_leak_raw_stderr(adapter, monkeypatch, problem):
    """Failure messages must not expose raw Docker or SQL output."""
    if problem == "failed":
        run = Mock(
            return_value=SimpleNamespace(returncode=1, stdout=b"", stderr=b"secret")
        )
    elif problem == "timeout":
        run = Mock(
            side_effect=subprocess.TimeoutExpired(["docker"], 1, stderr=b"secret")
        )
    else:
        run = Mock(side_effect=OSError("secret"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(
        CommandTimeout if problem == "timeout" else BackupError
    ) as error:
        adapter.call(["version"])
    assert "secret" not in str(error.value)


def test_postgres_uses_local_socket_and_never_passes_a_password(adapter, monkeypatch):
    """The local DB client cannot be redirected by PGHOST or a command string."""
    call = Mock(return_value=b"")
    monkeypatch.setattr(adapter, "call", call)
    postgres = {
        "Id": "a" * 64,
        "Config": {
            "Env": ["POSTGRES_USER=owner", "POSTGRES_PASSWORD=secret", "PGHOST=remote"]
        },
    }
    adapter.postgres(postgres, ["pg_dump", "--format=custom", "--dbname=app"])
    argv = call.call_args.args[0]
    assert "--host=/var/run/postgresql" in argv and "--username=owner" in argv
    assert "secret" not in repr(argv) and "remote" not in repr(argv)
    source = io.BytesIO(b"PGDMPfixture")
    adapter.postgres(postgres, ["pg_restore", "--file=/dev/null"], input_file=source)
    assert call.call_args.args[0][:2] == ["exec", "--interactive"]
    assert call.call_args.kwargs["input_file"] is source


def test_postgres_waits_past_temporary_socket_server(adapter, monkeypatch):
    """A healthy initdb process cannot permit restore before TCP startup."""
    monkeypatch.setattr(adapter, "wait_ready", Mock())
    call = Mock(side_effect=[BackupError("initializing"), b""])
    monkeypatch.setattr(adapter, "call", call)
    monkeypatch.setattr("telemax_maintenance.docker.time.sleep", lambda _: None)
    adapter.wait_postgres_ready(
        {
            "Id": "target",
            "Config": {
                "Env": [
                    "POSTGRES_USER=owner",
                    "POSTGRES_PASSWORD=secret",
                    "PGHOST=remote",
                ]
            },
        }
    )
    assert call.call_count == 2
    argv = call.call_args.args[0]
    assert "--host=127.0.0.1" in argv and "--port=5432" in argv
    assert "secret" not in repr(argv) and "remote" not in repr(argv)


@pytest.mark.parametrize("problem", ["timeout", "deadline"])
def test_postgres_readiness_failure_does_not_restore_early(
    adapter, monkeypatch, problem
):
    """Uncertain commands propagate; exhausted readiness budgets fail closed."""
    monkeypatch.setattr(adapter, "wait_ready", Mock())
    monkeypatch.setattr("telemax_maintenance.docker.time.sleep", lambda _: None)
    monkeypatch.setattr(
        "telemax_maintenance.docker.time.monotonic",
        Mock(side_effect=[0, 0, adapter.settings.start_timeout_seconds + 1]),
    )
    error = (
        CommandTimeout("uncertain")
        if problem == "timeout"
        else BackupError("not ready")
    )
    monkeypatch.setattr(adapter, "call", Mock(side_effect=error))
    with pytest.raises(CommandTimeout if problem == "timeout" else BackupError):
        adapter.wait_postgres_ready({"Id": "target", "Config": {"Env": []}})


def test_remote_daemon_is_rejected(adapter, monkeypatch):
    """A local filesystem inventory cannot be used against a remote Docker host."""
    monkeypatch.setenv("DOCKER_HOST", "ssh://remote")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    with pytest.raises(BackupError, match="local"):
        adapter.local_daemon()


def test_remote_context_cannot_be_hidden_by_local_host(adapter, monkeypatch):
    """The adapter must validate the endpoint actually selected by Docker CLI."""
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote-context")
    metadata = Mock(return_value="ssh://remote")
    monkeypatch.setattr(adapter, "json", metadata)
    with pytest.raises(BackupError, match="local"):
        adapter.local_daemon()
    assert metadata.call_args.args[0][:2] == ["context", "inspect"]


def test_database_metadata_is_validated(adapter, monkeypatch):
    """SQL metadata is parsed, not executed or logged as part of an error."""
    postgres = {"Id": "a" * 64, "Config": {"Env": []}}
    monkeypatch.setattr(adapter, "postgres", Mock(return_value=b'{"app":4096}'))
    assert adapter.database_sizes(postgres) == {"app": 4096}
    adapter.postgres.return_value = json.dumps({"app": "secret"}).encode()
    with pytest.raises(BackupError):
        adapter.database_sizes(postgres)


def test_postgres_configuration_discovery_uses_validated_absolute_paths(
    adapter, monkeypatch
):
    """Inventory authentication includes and settings as individual files."""
    postgres = {"Id": "a" * 64, "Config": {"Env": []}}
    response = Mock(return_value=b'["/data/pg_hba.conf", "/data/postgresql.conf"]')
    monkeypatch.setattr(adapter, "postgres", response)
    assert adapter.postgres_config_files(postgres) == [
        "/data/pg_hba.conf",
        "/data/postgresql.conf",
    ]
    query = response.call_args.args[1][-1]
    assert "pg_file_settings" in query and "pg_hba_file_rules" in query
    assert "pg_ident_file_mappings" in query
    response.return_value = b'["relative/path"]'
    with pytest.raises(BackupError):
        adapter.postgres_config_files(postgres)


@pytest.mark.skipif(os.name == "posix", reason="Non-Linux runtime guard")
def test_real_adapter_rejects_windows(config):
    """Mock-backed tests on Windows must not imply support for production backups."""
    with pytest.raises(BackupError, match="Linux"):
        Docker(config)
