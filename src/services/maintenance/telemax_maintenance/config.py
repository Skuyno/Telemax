"""Load the operator-owned runner configuration without application secrets."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from telemax_maintenance.errors import ConfigurationError


@dataclass(frozen=True)
class BackupConfig:
    """Explicit local deployment resources, never supplied by a web request."""

    destination: Path
    compose_files: tuple[Path, ...]
    databases: tuple[str, ...]
    postgres_service: str = "db"
    stateful_services: tuple[str, ...] = ("nats", "seaweedfs")
    extra_config_files: tuple[Path, ...] = ()
    minimum_free_bytes: int = 1_073_741_824
    command_timeout_seconds: int = 1800
    stop_timeout_seconds: int = 30
    start_timeout_seconds: int = 120

    @classmethod
    def load(cls, raw: dict, repo: Path, state: Path) -> "BackupConfig":
        """Validate an optional backup table without changing any resources."""
        allowed = set(cls.__dataclass_fields__)
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise ConfigurationError("Invalid backup configuration keys")
        values = dict(raw)
        for key in ("compose_files", "databases"):
            if not isinstance(values.get(key), list) or not values[key]:
                raise ConfigurationError(f"backup.{key} must be a nonempty list")
        for key in (
            "compose_files",
            "databases",
            "stateful_services",
            "extra_config_files",
        ):
            if key not in values:
                continue
            items = values[key]
            if (
                not isinstance(items, list)
                or not all(isinstance(item, str) and item for item in items)
                or len(items) != len(set(items))
            ):
                raise ConfigurationError(f"Invalid backup.{key} list")
            values[key] = tuple(items)
        for key in ("postgres_service",):
            if key in values and not isinstance(values[key], str):
                raise ConfigurationError(f"Invalid backup.{key}")
        for key in ("databases", "stateful_services"):
            for name in values.get(key, ()):
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}", name):
                    raise ConfigurationError(f"Invalid name in backup.{key}")
        if "postgres_service" in values and not re.fullmatch(
            r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}", values["postgres_service"]
        ):
            raise ConfigurationError("Invalid backup.postgres_service")
        for name in values["databases"]:
            if name.startswith("test_") or name in (
                "template0",
                "template1",
                "postgres",
            ):
                raise ConfigurationError(
                    "Only working application databases are allowed"
                )
        for key in ("compose_files", "extra_config_files"):
            paths = []
            for value in values.get(key, ()):
                path = Path(value)
                path = (
                    (repo / path).resolve()
                    if not path.is_absolute()
                    else path.resolve()
                )
                if not path.is_file():
                    raise ConfigurationError(f"Missing file in backup.{key}")
                paths.append(path)
            if key in values:
                values[key] = tuple(paths)
        destination = values.get("destination", str(state / "backups"))
        if not isinstance(destination, str) or not Path(destination).is_absolute():
            raise ConfigurationError("backup.destination must be absolute")
        destination = Path(destination).resolve()
        if (
            destination == Path(destination.anchor)
            or destination == repo
            or repo in destination.parents
            or destination in repo.parents
            or destination == state
            or destination in state.parents
        ):
            raise ConfigurationError(
                "Backup destination must be private and outside checkout"
            )
        values["destination"] = destination
        for key in (
            "minimum_free_bytes",
            "command_timeout_seconds",
            "stop_timeout_seconds",
            "start_timeout_seconds",
        ):
            if key in values and (type(values[key]) is not int or values[key] <= 0):
                raise ConfigurationError(f"backup.{key} must be a positive integer")
        result = cls(**values)
        if result.postgres_service in result.stateful_services:
            raise ConfigurationError("PostgreSQL uses dumps, not a live rootfs export")
        return result


@dataclass(frozen=True)
class Config:
    """Validated paths and the existing Compose deployment name."""

    path: Path
    deployment: str
    repo_root: Path
    state_dir: Path
    backup: BackupConfig | None = None

    @classmethod
    def load(cls, path: Path) -> "Config":
        """Read a strict TOML configuration and reject unsafe storage locations."""
        path = path.resolve()
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigurationError("Cannot read runner configuration") from exc
        backup = raw.pop("backup", None)
        if set(raw) != {"deployment", "repo_root", "state_dir"} or not all(
            isinstance(value, str) for value in raw.values()
        ):
            raise ConfigurationError(
                "Expected only deployment, repo_root and state_dir strings"
            )
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", raw["deployment"]):
            raise ConfigurationError("Invalid Compose deployment name")
        repo_root, state_dir = Path(raw["repo_root"]), Path(raw["state_dir"])
        if not repo_root.is_absolute() or not state_dir.is_absolute():
            raise ConfigurationError("repo_root and state_dir must be absolute")
        repo_root, state_dir = repo_root.resolve(), state_dir.resolve()
        if not (repo_root / "deploy" / "docker-compose.yml").is_file():
            raise ConfigurationError("repo_root must contain deploy/docker-compose.yml")
        if (
            state_dir == Path(state_dir.anchor)
            or state_dir == repo_root
            or repo_root in state_dir.parents
            or state_dir in repo_root.parents
        ):
            raise ConfigurationError(
                "state_dir must be a dedicated directory outside repo_root"
            )
        settings = (
            BackupConfig.load(backup, repo_root, state_dir)
            if backup is not None
            else None
        )
        return cls(path, raw["deployment"], repo_root, state_dir, settings)
