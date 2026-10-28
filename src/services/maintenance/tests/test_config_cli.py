"""Configuration boundaries and operator-facing command behavior."""

import json
from pathlib import Path

import pytest
from telemax_maintenance.cli import main
from telemax_maintenance.config import Config
from telemax_maintenance.errors import ConfigurationError
from telemax_maintenance.locking import deployment_lock
from telemax_maintenance.models import OperationKind


@pytest.mark.parametrize("target", ["repo", "repo/operations", "."])
def test_state_cannot_live_in_or_above_checkout(config_file, tmp_path, target):
    """Updating source code must not overwrite runner state or its parent tree."""
    state_dir = json.dumps(str((tmp_path / target).resolve()))
    lines = config_file.read_text().splitlines()
    config_file.write_text(
        "\n".join(
            f"state_dir = {state_dir}" if line.startswith("state_dir") else line
            for line in lines
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


@pytest.mark.parametrize(
    "replacement",
    [
        'deployment = "../other"',
        'deployment = "Bad Name"',
        'state_dir = "relative"',
        "state_dir = 123",
        'extra = "not accepted"',
    ],
)
def test_invalid_config_is_rejected(config_file, replacement):
    """Unexpected keys, unsafe names and non-absolute paths are invalid."""
    lines = config_file.read_text().splitlines()
    key = replacement.split("=", 1)[0].strip()
    lines = [line for line in lines if not line.startswith(f"{key} =")]
    config_file.write_text("\n".join([*lines, replacement]), encoding="utf-8")
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


def test_root_state_directory_is_rejected(config_file, config):
    """A filesystem root cannot become a runner state directory."""
    root = json.dumps(str(Path(config.state_dir.anchor)))
    config_file.write_text(
        config_file.read_text().replace(
            f"state_dir = {json.dumps(str(config.state_dir))}", f"state_dir = {root}"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


def test_invalid_toml_has_operator_facing_error(config_file):
    """Malformed configuration is not reported as an internal traceback."""
    config_file.write_text("bad = [", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


def test_cli_run_status_logs(config_file, capsys):
    """The CLI prints machine-readable status and the persisted stage journal."""
    args = ["--config", str(config_file)]
    assert main([*args, "run", "check"]) == 0
    operation = json.loads(capsys.readouterr().out)
    assert operation["status"] == "succeeded"
    assert main([*args, "status", operation["id"]]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == operation["id"]
    assert main([*args, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == operation["id"]
    assert main([*args, "logs", operation["id"]]) == 0
    assert "Worker started" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["update"])
def test_cli_reserved_operations_fail(config_file, capsys, kind):
    """Operators cannot mistake scaffolding for a successful backup/update."""
    assert main(["--config", str(config_file), "start", kind]) == 5
    assert "not implemented" in capsys.readouterr().err


def test_cli_rejects_shell_commands(config_file):
    """There is no exec/shell escape command exposed by the CLI."""
    with pytest.raises(SystemExit) as error:
        main(["--config", str(config_file), "run", "docker compose down"])
    assert error.value.code == 2


def test_status_of_missing_state_does_not_create_it(config_file, config, capsys):
    """Read-only status queries must not initialize or rewrite deployment state."""
    assert main(["--config", str(config_file), "status"]) == 1
    assert not config.state_dir.exists()
    assert "Cannot read state" in capsys.readouterr().err


def test_cli_recovery_exit_codes_and_confirmation(runner, capsys):
    """Busy and recovery-required results remain distinguishable to future callers."""
    # Record queued work directly under the same lock, without starting a child.
    runner.store.prepare()
    with deployment_lock(runner.store.lock_path):
        runner.store.bind()
        operation = runner._new(OperationKind.CHECK)
    args = ["--config", str(runner.config.path)]
    assert main([*args, "run", "check"]) == 3
    capsys.readouterr()
    assert main([*args, "recover"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == operation.id
    assert main([*args, "run", "check"]) == 4
    capsys.readouterr()
    assert (
        main([*args, "acknowledge", operation.id, "--confirm-deployment", "wrong"]) == 1
    )
    capsys.readouterr()
    assert (
        main(
            [
                *args,
                "acknowledge",
                operation.id,
                "--confirm-deployment",
                runner.config.deployment,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "interrupted"
    assert main([*args, "run", "check"]) == 0
