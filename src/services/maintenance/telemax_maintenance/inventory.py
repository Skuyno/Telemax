"""Inventory the exact Compose project before permitting any service stop."""

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from telemax_maintenance.config import Config
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import BackupError


def service_name(container: dict) -> str:
    """Read the Compose service label, not the mutable container display name."""
    return container["Config"]["Labels"]["com.docker.compose.service"]


def start_order(services: dict) -> list[str]:
    """Topologically order dependencies, rejecting cycles and unknown references."""
    pending = set(services)
    ordered = []
    while pending:
        ready = sorted(
            name
            for name in pending
            if set(services[name].get("depends_on", {})) <= set(ordered)
        )
        if not ready:
            raise BackupError("Compose dependencies are missing or cyclic")
        ordered.extend(ready)
        pending.difference_update(ready)
    return ordered


@dataclass
class Inventory:
    """Validated resources and restart intent; raw fields remain private."""

    containers: list[dict]
    compose: dict
    source_compose: dict
    mounts: list[dict]
    config_files: list[Path]
    image_ids: list[str]
    image_bytes: int
    restart_ids: list[str]

    def container(self, service: str) -> dict:
        """Return the single container belonging to a configured service."""
        return next(item for item in self.containers if service_name(item) == service)


def collect(config: Config, docker: Docker) -> Inventory:
    """Reject incomplete projects, external DBs and unaccounted storage up front."""
    settings = config.backup
    docker.local_daemon()
    compose, source_compose = docker.compose(), docker.compose("--no-env-resolution")
    services = compose.get("services", {})
    if not isinstance(services, dict) or not services:
        raise BackupError("Empty Compose project")
    ids = (
        docker.call(
            [
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={config.deployment}",
            ]
        )
        .decode()
        .split()
    )
    if not ids or not all(re.fullmatch(r"[0-9a-f]{64}", value) for value in ids):
        raise BackupError("Compose project has no valid containers")
    containers = docker.inspect(ids, sizes=True)
    names = []
    for item in containers:
        labels = item.get("Config", {}).get("Labels", {})
        name = labels.get("com.docker.compose.service")
        if (
            item.get("Id") not in ids
            or labels.get("com.docker.compose.project") != config.deployment
            or name not in services
            or name in names
            or str(labels.get("com.docker.compose.oneoff", "false")).lower() == "true"
        ):
            raise BackupError(
                "Only one non-oneoff container per Compose service is supported"
            )
        actual_files = labels.get("com.docker.compose.project.config_files", "").split(
            ","
        )
        expected_files = getattr(docker, "compose_files", settings.compose_files)
        if hasattr(docker, "expected_compose_files"):
            expected_files = docker.expected_compose_files(name)
        if [Path(value).resolve() for value in actual_files] != [
            Path(value).resolve() for value in expected_files
        ]:
            raise BackupError(
                "Configured Compose files do not match running deployment"
            )
        state = item.get("State", {})
        if (
            state.get("Paused")
            or state.get("Restarting")
            or state.get("Dead")
            or state.get("Status") not in ("running", "exited", "created")
            or state.get("Health", {}).get("Status") not in (None, "healthy")
        ):
            raise BackupError("Deployment is paused, restarting or unhealthy")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("Image", "")):
            raise BackupError("Cannot pin an actual container image")
        names.append(name)
    if set(names) != set(services) or not set(settings.stateful_services) <= set(names):
        raise BackupError("Some configured services/storage containers are missing")
    known_stateful = {"nats", "seaweedfs"}.intersection(services)
    if not known_stateful <= set(settings.stateful_services):
        raise BackupError("NATS and SeaweedFS container state must not be omitted")
    if settings.postgres_service not in names:
        raise BackupError("PostgreSQL service is missing")
    postgres = next(
        item for item in containers if service_name(item) == settings.postgres_service
    )
    if not postgres["State"].get("Running") or postgres.get("HostConfig", {}).get(
        "PortBindings"
    ):
        raise BackupError("PostgreSQL must run without host-published ports")

    databases = set()
    files = (
        set(settings.compose_files) | set(settings.extra_config_files) | {config.path}
    )
    files.update(Path(value) for value in getattr(docker, "compose_files", ()))
    installed_metadata = config.state_dir / "installed.json"
    if installed_metadata.is_file():
        files.add(installed_metadata)
    for candidate in (
        config.repo_root / ".env",
        config.repo_root / "deploy" / ".env",
        config.repo_root / "src/services/nginx/nginx.conf",
        config.repo_root / "VERSION",
    ):
        if candidate.is_file():
            files.add(candidate.resolve())
    for service, definition in source_compose.get("services", {}).items():
        for entry in definition.get("env_file", []):
            path = Path(entry["path"] if isinstance(entry, dict) else entry).resolve()
            if path.is_file():
                files.add(path)
            elif not isinstance(entry, dict) or entry.get("required", True):
                raise BackupError("A service environment file is missing")
        environment = compose["services"][service].get("environment", {})
        if service != settings.postgres_service and environment.get("POSTGRES_DB"):
            if (
                environment.get("POSTGRES_HOST", settings.postgres_service)
                != settings.postgres_service
            ):
                raise BackupError("External PostgreSQL servers are not supported")
            databases.add(environment["POSTGRES_DB"])
    if databases != set(settings.databases):
        raise BackupError("Configured databases do not cover all application services")
    # Runtime plans inline environment values. Preserve the original env files
    # too, so subsequent releases can render their bootstrap Compose securely.
    if tuple(getattr(docker, "compose_files", settings.compose_files)) != tuple(
        settings.compose_files
    ):
        bootstrap = docker.compose("--no-env-resolution", bootstrap=True)
        for definition in bootstrap.get("services", {}).values():
            for entry in definition.get("env_file", []):
                path = Path(
                    entry["path"] if isinstance(entry, dict) else entry
                ).resolve()
                if path.is_file():
                    files.add(path)
                elif not isinstance(entry, dict) or entry.get("required", True):
                    raise BackupError("A bootstrap environment file is missing")
    if not set(settings.databases) <= docker.database_sizes(postgres).keys():
        raise BackupError("A configured working database is missing")

    mounts = []
    seen = set()
    pg_environment = dict(
        entry.split("=", 1) for entry in postgres["Config"]["Env"] if "=" in entry
    )
    pgdata = PurePosixPath(pg_environment.get("PGDATA", "/var/lib/postgresql/data"))
    pg_sources = {
        mount["Source"] for mount in postgres.get("Mounts", []) if mount.get("RW")
    }
    for item in containers:
        for mount in item.get("Mounts", []):
            target = PurePosixPath(mount.get("Destination", ""))
            if (
                not target.is_absolute()
                or ".." in target.parts
                or target == PurePosixPath("/")
            ):
                raise BackupError("Unsafe container mount target")
            if (
                mount.get("Type") not in ("volume", "bind")
                or mount.get("Type") == "volume"
                and mount.get("Driver", "local") != "local"
            ):
                raise BackupError("Only local volumes and bind mounts are supported")
            source = mount.get("Source")
            if not isinstance(source, str) or not Path(source).is_absolute():
                raise BackupError("Storage source must be an absolute host path")
            source_path = Path(source).resolve()
            if (
                source_path == config.state_dir / "control"
                and service_name(item) == "administration"
                and str(target) == "/run/telemax-maintenance"
                and mount.get("Type") == "bind"
                and not mount.get("RW")
            ):
                continue  # Live control sockets are not application data.
            if (
                not source_path.is_absolute()
                or not source_path.exists()
                or source_path == Path(source_path.anchor)
                or any(part in ("proc", "sys", "dev") for part in source_path.parts)
                or source_path.name == "docker.sock"
                or source_path == settings.destination
                or source_path in settings.destination.parents
                or source_path == config.state_dir
                or source_path in config.state_dir.parents
                or config.state_dir in source_path.parents
            ):
                raise BackupError("Unsafe, recursive or live PostgreSQL storage source")
            if service_name(item) == settings.postgres_service and mount.get("RW"):
                if pgdata != target and target not in pgdata.parents:
                    raise BackupError(
                        "External PostgreSQL writable storage is unsupported"
                    )
                continue  # pg_dump, never archive a running PGDATA directory.
            if str(source_path) in pg_sources:
                raise BackupError("Another service shares live PostgreSQL storage")
            key = (mount["Type"], str(source_path))
            if key in seen:
                continue
            seen.add(key)
            mounts.append(
                {
                    "container_id": item["Id"],
                    "service": service_name(item),
                    "target": str(target),
                    "source": str(source_path),
                    "type": mount["Type"],
                    "name": mount.get("Name"),
                    "archive": f"volumes/{len(mounts):03d}.tar",
                }
            )
    for path in files:
        if settings.destination == path or settings.destination in path.parents:
            raise BackupError("Backup configuration cannot include backup output")
    image_ids = sorted({item["Image"] for item in containers})
    images = docker.json(["image", "inspect", *image_ids])
    if {image["Id"] for image in images} != set(image_ids):
        raise BackupError("Some deployment images are unavailable locally")
    if any(
        type(image.get("Size")) is not int or image["Size"] <= 0 for image in images
    ):
        raise BackupError("Cannot size deployment images")
    for item in containers:
        if service_name(item) in settings.stateful_services and (
            type(item.get("SizeRootFs")) is not int or item["SizeRootFs"] <= 0
        ):
            raise BackupError("Cannot size stateful container filesystems")
    image_bytes = sum(image["Size"] for image in images)
    ordered = start_order(services)
    by_name = {service_name(item): item for item in containers}
    restart_ids = [
        by_name[name]["Id"]
        for name in ordered
        if by_name[name]["State"].get("Running") and name != settings.postgres_service
    ]
    return Inventory(
        containers,
        compose,
        source_compose,
        mounts,
        sorted(files),
        image_ids,
        image_bytes,
        restart_ids,
    )
