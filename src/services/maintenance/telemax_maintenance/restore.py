"""Recover a trusted backup into a new, stopped and network-isolated project.

This is deliberately separate from production cutover. Source containers,
volumes and configuration are never overwritten; an unsuccessful target is
stopped and retained for inspection rather than retried or automatically removed.
"""

import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from uuid import UUID

from telemax_maintenance.bundle import private_directory, verify_backup
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import (
    BackupError,
    CommandTimeout,
    ConfigurationError,
    StateError,
)
from telemax_maintenance.extraction import extract_mount, extract_private
from telemax_maintenance.inventory import service_name, start_order
from telemax_maintenance.models import OperationKind, Status, utc_now
from telemax_maintenance.store import _atomic_json

OWNER_LABEL = "io.telemax.maintenance.restore"


def validate_request(config, backup_id, confirmation) -> str:
    """Require an existing complete copy and explicit source deployment identity."""
    if config.backup is None or confirmation != config.deployment:
        raise ConfigurationError(
            "Backup config and exact deployment confirmation required"
        )
    try:
        if not isinstance(backup_id, str):
            raise ValueError
        backup_id = str(UUID(backup_id))
    except ValueError as exc:
        raise ConfigurationError("Restore requires a valid --backup-id") from exc
    verify_backup(config, backup_id)
    return backup_id


def restore_path(context) -> Path:
    """Keep private recovered storage outside both the source checkout and copy."""
    return context.store.root / "restores" / context.operation.id


def _artifact(bundle: Path, manifest: dict, name: str) -> Path:
    if name not in {item["path"] for item in manifest["files"]}:
        raise BackupError("Required restore artifact is missing")
    return bundle / name


def _environment(container: dict) -> dict:
    result = {}
    for item in container["Config"].get("Env", []):
        key, separator, value = item.partition("=")
        if not separator or not key or "\0" in item:
            raise BackupError("Invalid saved container environment")
        result[key] = value
    return result


def _escape(value):
    """Compose must not interpolate snapshot passwords/commands using host env."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [_escape(item) for item in value]
    if isinstance(value, dict):
        return {key: _escape(item) for key, item in value.items()}
    return value


def _healthcheck(config: dict) -> dict | None:
    saved = config.get("Healthcheck")
    if not saved:
        return None
    result = {"test": saved["Test"]}
    for original, field in (
        ("Interval", "interval"),
        ("Timeout", "timeout"),
        ("StartPeriod", "start_period"),
        ("StartInterval", "start_interval"),
    ):
        if saved.get(original):
            result[field] = f"{saved[original]}ns"
    if saved.get("Retries"):
        result["retries"] = saved["Retries"]
    return result


def _plan(context, bundle, manifest) -> tuple[dict, dict, str]:
    """Validate inventory and build a new Compose file from an explicit allowlist.

    Runtime configuration comes from inspected containers, including image defaults.
    No original ports, networks, lifecycle hooks, builds, privileges, host paths,
    named volumes, Docker sockets, restart policies or external resources survive.
    """
    config = context.store.config
    containers = json.loads(
        _artifact(bundle, manifest, "configuration/containers.json").read_text()
    )
    original = json.loads(
        _artifact(bundle, manifest, "configuration/compose.json").read_text()
    )
    by_service = {}
    for item in containers:
        name = service_name(item)
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", name)
            or name in by_service
            or item["Config"]["Labels"]["com.docker.compose.project"]
            != config.deployment
            or item["Image"] not in manifest["image_ids"]
        ):
            raise BackupError("Invalid saved deployment inventory")
        by_service[name] = item
    if set(by_service) != set(original["services"]):
        raise BackupError("Saved Compose and container inventory differ")
    if set(manifest["databases"]) != set(config.backup.databases) or set(
        manifest["stateful_services"]
    ) != set(config.backup.stateful_services):
        raise BackupError("Restore storage/database configuration differs from backup")
    postgres = by_service[config.backup.postgres_service]
    pgdata = PurePosixPath(
        _environment(postgres).get("PGDATA", "/var/lib/postgresql/data")
    )
    if not pgdata.is_absolute() or ".." in pgdata.parts or pgdata == PurePosixPath("/"):
        raise BackupError("Invalid PGDATA")
    for entry in manifest["postgres_configuration"]:
        path = PurePosixPath(entry["source"])
        if ".." in path.parts or pgdata not in path.parents:
            raise BackupError(
                "Only PostgreSQL configuration inside PGDATA is supported"
            )
        _artifact(bundle, manifest, entry["archive"])
    if not manifest["postgres_configuration"]:
        raise BackupError("PostgreSQL configuration is missing")
    for name in config.backup.stateful_services:
        _artifact(bundle, manifest, f"rootfs/{name}.tar")
    for name in config.backup.databases:
        _artifact(bundle, manifest, f"postgres/{name}.dump")
    _artifact(bundle, manifest, "postgres/roles.sql")
    _artifact(bundle, manifest, "images.tar")

    # Identical original storage sources remain shared in the isolated target.
    mounts = {}
    for entry in manifest["mounts"]:
        key = (entry["type"], entry["source"])
        if key in mounts:
            raise BackupError("Duplicate storage source")
        _artifact(bundle, manifest, entry["archive"])
        mounts[key] = entry
    root = restore_path(context)
    services = {}
    pg_mounts = 0
    for name, item in by_service.items():
        saved = item["Config"]
        service = {
            "image": item["Image"],
            "pull_policy": "never",
            "restart": "no",
            "environment": _environment(item),
            "entrypoint": saved.get("Entrypoint") or [],
            "command": saved.get("Cmd") or [],
            "hostname": name,
            "labels": {OWNER_LABEL: context.operation.id},
            "networks": ["default"],
            "volumes": [],
        }
        for field, original_field in (
            ("user", "User"),
            ("working_dir", "WorkingDir"),
            ("stop_signal", "StopSignal"),
        ):
            if saved.get(original_field):
                service[field] = saved[original_field]
        health = _healthcheck(saved)
        if health:
            service["healthcheck"] = health
        for mount in item.get("Mounts", []):
            target = PurePosixPath(mount["Destination"])
            if name == "administration" and str(target) == "/run/telemax-maintenance":
                service["environment"].pop("MAINTENANCE_SOCKET", None)
                continue  # An isolated restored app must not control the live host.
            if (
                not target.is_absolute()
                or ".." in target.parts
                or target == PurePosixPath("/")
            ):
                raise BackupError("Invalid mount destination")
            if name == config.backup.postgres_service and mount.get("RW"):
                if target != pgdata and target not in pgdata.parents:
                    raise BackupError("Unsupported PostgreSQL writable mount")
                pg_mounts += 1
                source = root / "postgres"
            elif (
                name == config.backup.postgres_service
                and str(target) == "/docker-entrypoint-initdb.d"
            ):
                continue  # Restore roles and DBs, never rerun installation scripts.
            else:
                key = (mount["Type"], mount["Source"])
                if key not in mounts:
                    raise BackupError("A saved mount has no snapshot")
                source = root / "mounts" / f"{list(mounts).index(key):03d}" / "payload"
            service["volumes"].append(
                {
                    "type": "bind",
                    "source": str(source),
                    "target": str(target),
                    "read_only": not mount.get("RW", False),
                    "bind": {"create_host_path": False},
                }
            )
        services[name] = service
    if pg_mounts != 1:
        raise BackupError("Restore requires one explicit PGDATA mount")
    services[config.backup.postgres_service]["environment"]["POSTGRES_DB"] = "postgres"
    # Keep dependencies only for later manual startup, without source resource names.
    for name, service in services.items():
        dependencies = original["services"][name].get("depends_on", {})
        if dependencies:
            service["depends_on"] = dependencies
    start_order(services)
    plan = {
        "name": context.operation.restore_project,
        "services": services,
        "networks": {"default": {"internal": True}},
    }
    return plan, by_service, str(pgdata)


def _compose(context, docker, *args):
    return docker.call(
        [
            "compose",
            "--project-name",
            context.operation.restore_project,
            "--project-directory",
            str(restore_path(context)),
            "--file",
            str(restore_path(context) / "compose.json"),
            *args,
        ]
    )


def _target_containers(context, docker) -> list[dict]:
    ids = (
        docker.call(
            [
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={context.operation.restore_project}",
            ]
        )
        .decode()
        .split()
    )
    if not ids:
        return []
    items = docker.inspect(ids)
    if any(
        item["Config"]["Labels"].get(OWNER_LABEL) != context.operation.id
        for item in items
    ):
        raise BackupError("Foreign container in restore target; refusing to stop it")
    return items


def stop_target(context, docker) -> None:
    """Stop and verify only containers carrying this operation's ownership label."""
    for item in _target_containers(context, docker):
        if item["State"].get("Running") or item["State"].get("Restarting"):
            docker.call(
                [
                    "stop",
                    "--time",
                    str(context.store.config.backup.stop_timeout_seconds),
                    item["Id"],
                ]
            )
    if any(
        item["State"].get("Running") or item["State"].get("Restarting")
        for item in _target_containers(context, docker)
    ):
        raise BackupError("Restore target is still running")
    context.operation.needs_cleanup = False
    context.store.save(context.operation)


def _roles(source: Path, username: str) -> bytes:
    """Skip only initdb's bootstrap CREATE; keep its ALTER and all other roles."""
    if not username or any(char in username for char in "\r\n\0"):
        raise BackupError("Unsupported bootstrap role name")
    quoted = '"' + username.replace('"', '""') + '"'
    spellings = {quoted}
    if re.fullmatch(r"[a-z_][a-z0-9_]*", username):
        spellings.add(username)
    statements = {f"CREATE ROLE {name};" for name in spellings}
    lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    if sum(line.strip() in statements for line in lines) != 1:
        raise BackupError("Cannot identify bootstrap role in globals dump")
    return "".join(line for line in lines if line.strip() not in statements).encode()


def _require_host() -> None:
    """Preserving archive numeric ownership requires root on the Linux host."""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise BackupError("Restore requires a root Linux host runner")


def restore(context) -> None:
    """Recover data completely before permitting any application to start."""
    config = context.store.config
    _require_host()
    context.checkpoint("restore_preflight", "Verifying copy and isolated target")
    manifest = verify_backup(config, context.operation.backup_id)
    bundle = config.backup.destination / context.operation.backup_id
    plan, original, pgdata = _plan(context, bundle, manifest)
    docker = Docker(config, context.lock_fd)
    docker.local_daemon()
    project = context.operation.restore_project
    if project == config.deployment or not project:
        raise BackupError("Restore target must differ from source")
    # Reject even stale/empty resources. Never adopt another project's name.
    for resource in ("container", "network", "volume"):
        if docker.call(
            [
                resource,
                "ls",
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        ).strip():
            raise BackupError("Restore target already has Docker resources")
    root = restore_path(context)
    private_directory(root.parent)
    if root.exists():
        raise BackupError("Restore directory already exists; no automatic retry")
    # Expanded tars and image loading need room beyond their stored archive bytes.
    expanded = sum(item["size"] for item in manifest["files"])
    for item in manifest["files"]:
        if item["path"].endswith(".tar"):
            with tarfile.open(bundle / item["path"], "r:*") as archive:
                expanded += sum(member.size for member in archive if member.isfile())
    if (
        shutil.disk_usage(root.parent).free
        < expanded * 2 + config.backup.minimum_free_bytes
    ):
        raise BackupError("Insufficient restore workspace space")
    docker_root = docker.json(["info", "--format", "{{json .DockerRootDir}}"])
    if (
        shutil.disk_usage(docker_root).free
        < expanded * 2 + config.backup.minimum_free_bytes
    ):
        raise BackupError("Insufficient Docker storage space")
    root.mkdir(mode=0o700)
    context.checkpoint(
        "extracting_restore", "Recovering private configuration and new storage"
    )
    extract_private(bundle / "configuration/files.tar", root / "configuration")
    for index, entry in enumerate(manifest["mounts"]):
        directory = root / "mounts" / f"{index:03d}"
        extracted = extract_mount(bundle / entry["archive"], directory / "archive")
        extracted.rename(directory / "payload")
    private_directory(root / "postgres")
    # Loading images affects the cache only; no running container is replaced.
    context.checkpoint(
        "loading_restore_images", "Loading saved image IDs and stateful filesystems"
    )
    with (bundle / "images.tar").open("rb") as source:
        docker.call(["image", "load", "--quiet"], input_file=source)
    images = docker.json(["image", "inspect", *manifest["image_ids"]])
    if {item["Id"] for item in images} != set(manifest["image_ids"]):
        raise BackupError("Saved images could not be loaded by ID")
    image_info = {item["Id"]: item for item in images}
    for index, name in enumerate(manifest["stateful_services"]):
        info = image_info[original[name]["Image"]]
        platform = f"{info['Os']}/{info['Architecture']}"
        if info.get("Variant"):
            platform += "/" + info["Variant"]
        with (bundle / f"rootfs/{name}.tar").open("rb") as source:
            tag = (
                "telemax-restore/"
                + context.operation.id.replace("-", "")
                + f"-{index:03d}:snapshot"
            )
            image = (
                docker.call(
                    ["image", "import", "--platform", platform, "-", tag],
                    input_file=source,
                )
                .decode()
                .strip()
            )
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise BackupError("Invalid recovered filesystem image ID")
        plan["services"][name]["image"] = image
    _atomic_json(root / "compose.json", _escape(plan))
    _atomic_json(
        root / "intent.json",
        {
            "operation_id": context.operation.id,
            "backup_id": context.operation.backup_id,
            "source_deployment": config.deployment,
            "restore_project": project,
        },
    )
    # Fail on a malformed plan before creating any container.
    _compose(context, docker, "config", "--quiet")
    context.operation.needs_cleanup = True
    context.store.save(context.operation)  # Durable BEFORE the first target creation.
    try:
        context.checkpoint(
            "restoring_databases", "Creating only the isolated PostgreSQL service"
        )
        postgres_name = config.backup.postgres_service
        _compose(
            context,
            docker,
            "up",
            "--detach",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            postgres_name,
        )
        targets = _target_containers(context, docker)
        if len(targets) != 1 or service_name(targets[0]) != postgres_name:
            raise BackupError("Unexpected container in restore target")
        postgres = targets[0]
        docker.wait_postgres_ready(postgres)
        with tempfile.TemporaryFile(dir=root) as source:
            source.write(
                _roles(
                    bundle / "postgres/roles.sql",
                    _environment(postgres).get("POSTGRES_USER", "postgres"),
                )
            )
            source.seek(0)
            docker.postgres(
                postgres,
                ["psql", "--no-psqlrc", "--dbname=postgres", "--set=ON_ERROR_STOP=1"],
                input_file=source,
            )
        for name in config.backup.databases:
            with (bundle / f"postgres/{name}.dump").open("rb") as source:
                docker.postgres(
                    postgres,
                    ["pg_restore", "--exit-on-error", "--create", "--dbname=postgres"],
                    input_file=source,
                )
        if not set(config.backup.databases) <= docker.database_sizes(postgres).keys():
            raise BackupError("Restored database is missing")
        context.checkpoint(
            "restoring_pg_configuration",
            "Applying saved database config after data restore",
        )
        stop_target(context, docker)
        context.operation.needs_cleanup = True
        context.store.save(context.operation)
        pg_mount = next(
            mount
            for mount in plan["services"][postgres_name]["volumes"]
            if PurePosixPath(mount["target"]) == PurePosixPath(pgdata)
            or PurePosixPath(mount["target"]) in PurePosixPath(pgdata).parents
        )
        for entry in manifest["postgres_configuration"]:
            # Validate single-file shape and basename before docker cp to PGDATA.
            with tarfile.open(bundle / entry["archive"], "r:*") as archive:
                members = archive.getmembers()
                if (
                    len(members) != 1
                    or not members[0].isfile()
                    or members[0].name != PurePosixPath(entry["source"]).name
                ):
                    raise BackupError("Invalid PostgreSQL configuration archive")
            relative_parent = PurePosixPath(entry["source"]).parent.relative_to(
                PurePosixPath(pg_mount["target"])
            )
            directory = Path(pg_mount["source"]).joinpath(*relative_parent.parts)
            if not directory.resolve().is_relative_to(root.resolve()):
                raise BackupError("Database configuration directory leaves target")
            directory.mkdir(parents=True, exist_ok=True)
            with (bundle / entry["archive"]).open("rb") as source:
                docker.call(
                    [
                        "cp",
                        "--archive",
                        "-",
                        f"{postgres['Id']}:{PurePosixPath(entry['source']).parent}",
                    ],
                    input_file=source,
                )
        # Actually boot the recovered configuration, not just check a dump's TOC.
        docker.call(["start", postgres["Id"]])
        docker.wait_postgres_ready(postgres)
        if not set(config.backup.databases) <= docker.database_sizes(postgres).keys():
            raise BackupError("Recovered configuration cannot access all databases")
        stop_target(context, docker)
        _atomic_json(
            root / "COMPLETE.json",
            {
                "operation_id": context.operation.id,
                "backup_id": context.operation.backup_id,
                "restore_project": project,
                "completed_at": utc_now(),
                "data_restored": True,
                "applications_started": False,
                "application_verified": False,
            },
        )
        context.store.event(
            context.operation,
            "Data restored; target stopped; application verification required",
        )
    except BaseException as failure:
        # A timed-out call may still be acting in Docker. Keep the cleanup gate
        # unless stopping and a fresh inspection both finish successfully.
        try:
            stop_target(context, docker)
        except BaseException:
            context.store.event(
                context.operation,
                "Restore target needs operator stop; source was not changed",
            )
        if isinstance(failure, (CommandTimeout, KeyboardInterrupt, SystemExit)):
            context.operation.needs_cleanup = True
            context.store.save(context.operation)
        raise


def stop_failed_restore(runner, operation_id: str, confirmation: str):
    """Recovery after a dead worker; never resume partial data or remove resources."""
    from telemax_maintenance.locking import deployment_lock
    from telemax_maintenance.runner import Context

    runner.store.prepare()
    with deployment_lock(runner.store.lock_path) as lock_fd:
        runner.store.bind()
        operation = runner.store.get(operation_id)
        if (
            operation.kind != OperationKind.RESTORE
            or operation.status not in (Status.FAILED, Status.INTERRUPTED)
            or not operation.needs_cleanup
            or not operation.restore_project
            or confirmation != operation.restore_project
        ):
            raise StateError(
                "Failed restore and exact target project confirmation required"
            )
        context = Context(runner.store, operation, lock_fd)
        docker = Docker(runner.config, lock_fd)
        docker.local_daemon()
        stop_target(context, docker)
        runner.store.event(
            operation, "Operator stopped failed restore target; no data was replayed"
        )
        return operation
