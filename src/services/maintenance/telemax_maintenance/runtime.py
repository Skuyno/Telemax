"""Atomic selection of pinned runtime Compose plans outside the source checkout."""

import json
from pathlib import Path

from telemax_maintenance.bundle import digest
from telemax_maintenance.errors import StateError
from telemax_maintenance.store import _atomic_json


def installed(config) -> dict | None:
    """Read verified installed metadata; VERSION alone does not prove installation."""
    path = config.state_dir / "installed.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        compose = Path(data["compose_file"])
        if (
            data["deployment"] != config.deployment
            or not compose.resolve().is_relative_to(
                (config.state_dir / "deployments").resolve()
            )
            or compose.is_symlink()
            or compose.name != "runtime.json"
            or digest(compose) != data["compose_sha256"]
        ):
            raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateError("Invalid installed deployment metadata") from exc


def select(
    config,
    compose: Path,
    *,
    version=None,
    commit=None,
    release_id=None,
    container_files=None,
) -> None:
    """Publish the active plan only through an atomic, checksummed state record."""
    _atomic_json(
        config.state_dir / "installed.json",
        {
            "deployment": config.deployment,
            "compose_file": str(compose),
            "compose_sha256": digest(compose),
            "version": version,
            "commit": commit,
            "release_id": release_id,
            "container_files": container_files or {},
        },
    )
