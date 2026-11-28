"""Consistent offline backups of the pinned local Compose deployment."""

import re
import shutil
import tarfile
from pathlib import Path

from telemax_maintenance.bundle import Bundle, private_directory
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import BackupError, CommandTimeout
from telemax_maintenance.inventory import collect, service_name
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.store import _atomic_json


def _identity_check(context, docker, resources: dict) -> None:
    """Reject replaced containers and a different target deployment."""
    if (
        resources.get("schema_version") != 1
        or resources.get("operation_id") != context.operation.id
        or resources.get("deployment") != context.store.config.deployment
    ):
        raise BackupError("Resume intent does not match the deployment")
    expected = resources.get("containers")
    if (
        not isinstance(expected, list)
        or not expected
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("Id"), str)
            and re.fullmatch(r"[0-9a-f]{64}", item["Id"])
            and isinstance(item.get("Image"), str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", item["Image"])
            and isinstance(item.get("service"), str)
            for item in expected
        )
        or len({item["Id"] for item in expected}) != len(expected)
    ):
        raise BackupError("Invalid saved container identity")
    current_ids = (
        docker.call(
            [
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={context.store.config.deployment}",
            ]
        )
        .decode()
        .split()
    )
    if set(current_ids) != {item["Id"] for item in expected}:
        raise BackupError("Deployment container set changed during maintenance")
    actual = docker.inspect([item["Id"] for item in expected])
    if len(actual) != len(expected):
        raise BackupError("Deployment containers were removed/replaced")
    by_id = {item["Id"]: item for item in expected}
    for item in actual:
        previous = by_id.get(item["Id"])
        if (
            previous is None
            or previous["Image"] != item["Image"]
            or service_name(item) != previous["service"]
            or item["Config"]["Labels"]["com.docker.compose.project"]
            != resources["deployment"]
        ):
            raise BackupError("Container identity changed during maintenance")


def _resume_path(context) -> Path:
    return context.store.root / "resources" / f"{context.operation.id}.json"


def resume_services(context, docker=None) -> None:
    """Start only original container IDs in dependency order, without Compose up."""
    docker = docker or Docker(context.store.config, context.lock_fd)
    resources = context.store._read_json(_resume_path(context))
    _identity_check(context, docker, resources)
    ids = resources.get("restart_ids")
    if (
        not isinstance(ids, list)
        or not all(isinstance(item, str) for item in ids)
        or len(ids) != len(set(ids))
    ):
        raise BackupError("Invalid restart intent")
    if not set(ids) <= {item["Id"] for item in resources["containers"]}:
        raise BackupError("Unknown restart container in recovery intent")
    context.checkpoint(
        "resuming_services", "Starting only previously running containers"
    )
    for container_id in ids:
        current = docker.inspect([container_id])[0]
        if not current["State"].get("Running"):
            docker.call(["start", container_id])
        docker.wait_ready(container_id)
    context.operation.needs_resume = False
    context.store.save(context.operation)
    context.store.event(context.operation, "Previously running services are ready")


def _space_required(config, docker, inventory, *, include_images: bool) -> int:
    size = inventory.image_bytes if include_images else 0
    for item in inventory.containers:
        if service_name(item) in config.backup.stateful_services:
            size += item["SizeRootFs"]
    size += sum(docker.host_size(mount["source"]) for mount in inventory.mounts)
    sizes = docker.database_sizes(inventory.container(config.backup.postgres_service))
    size += sum(sizes[name] for name in config.backup.databases)
    size += sum(path.stat().st_size for path in inventory.config_files)
    return (size * 12 // 10) + config.backup.minimum_free_bytes


def _check_space(config, docker, inventory, *, include_images: bool) -> None:
    required = _space_required(config, docker, inventory, include_images=include_images)
    if shutil.disk_usage(config.backup.destination).free < required:
        raise BackupError("Insufficient free space for estimated backup plus reserve")


def _require_quiet(context, docker, inventory) -> None:
    """All non-DB containers must remain stopped, even those stopped before backup."""
    ids = [
        item["Id"]
        for item in inventory.containers
        if service_name(item) != context.store.config.backup.postgres_service
    ]
    if any(item["State"].get("Running") for item in docker.inspect(ids)):
        raise BackupError("A container wrote or restarted during the snapshot")


def backup(context, *, hold=False, on_ingress_stopped=None):
    """Create and verify one bundle, restoring prior availability when safe."""
    config = context.store.config
    if config.backup is None:
        raise BackupError("Configure the backup section before running backup")
    docker = Docker(config, context.lock_fd)
    context.checkpoint(
        "backup_preflight", "Inspecting project, storage and working databases"
    )
    inventory = collect(config, docker)
    private_directory(config.backup.destination)
    _check_space(config, docker, inventory, include_images=True)
    bundle = Bundle(config.backup.destination, context.operation.id, config.deployment)
    context.checkpoint(
        "saving_images", "Saving pinned images before application downtime"
    )
    with bundle.writer("images.tar") as output:
        docker.call(["image", "save", *inventory.image_ids], output=output)

    resources = {
        "schema_version": 1,
        "operation_id": context.operation.id,
        "deployment": config.deployment,
        "restart_ids": inventory.restart_ids,
        "containers": [
            {"Id": item["Id"], "Image": item["Image"], "service": service_name(item)}
            for item in inventory.containers
        ],
    }
    private_directory(_resume_path(context).parent)
    _atomic_json(_resume_path(context), resources)
    _identity_check(context, docker, resources)
    context.operation.needs_resume = True
    context.store.save(context.operation)  # Persist BEFORE the first stop request.
    frozen = False
    failure = None
    try:
        context.checkpoint(
            "stopping_writers", "Stopping ingress, writers and storage containers"
        )
        by_id = {item["Id"]: item for item in inventory.containers}
        # Published ingress goes first; then reverse dependency order stops
        # background handlers before their backing storage.
        ingress = [
            cid
            for cid in reversed(inventory.restart_ids)
            if by_id[cid].get("HostConfig", {}).get("PortBindings")
        ]
        others = [cid for cid in reversed(inventory.restart_ids) if cid not in ingress]
        for container_id in [*ingress, *others]:
            if container_id in others and on_ingress_stopped is not None:
                on_ingress_stopped()
                on_ingress_stopped = None
            docker.call(
                [
                    "stop",
                    "--time",
                    str(config.backup.stop_timeout_seconds),
                    container_id,
                ]
            )
        _require_quiet(context, docker, inventory)
        frozen = True
        postgres = inventory.container(config.backup.postgres_service)
        docker.require_no_external_sessions(postgres)
        _check_space(config, docker, inventory, include_images=False)
        context.checkpoint(
            "dumping_databases", "Dumping working databases and PostgreSQL roles"
        )
        with bundle.writer("postgres/roles.sql") as output:
            docker.postgres(
                postgres,
                ["pg_dumpall", "--globals-only", "--no-tablespaces"],
                output=output,
            )
        for name in config.backup.databases:
            with bundle.writer(f"postgres/{name}.dump") as output:
                docker.postgres(
                    postgres,
                    ["pg_dump", "--format=custom", f"--dbname={name}"],
                    output=output,
                )
            # Render the complete dump to /dev/null; no SQL is executed and no
            # connection to a restore target is made. This reads data, not just TOC.
            with (bundle.path / f"postgres/{name}.dump").open("rb") as source:
                docker.postgres(
                    postgres, ["pg_restore", "--file=/dev/null"], input_file=source
                )

        context.checkpoint(
            "copying_storage", "Copying cold volumes and stateful container filesystems"
        )
        for mount in inventory.mounts:
            with bundle.writer(mount["archive"]) as output:
                docker.call(
                    [
                        "cp",
                        "--archive",
                        f"{mount['container_id']}:{mount['target']}",
                        "-",
                    ],
                    output=output,
                )
        for service in config.backup.stateful_services:
            with bundle.writer(f"rootfs/{service}.tar") as output:
                docker.call(
                    ["export", inventory.container(service)["Id"]], output=output
                )

        context.checkpoint(
            "copying_configuration", "Saving private runtime and source configuration"
        )
        pg_config_files = []
        for index, path in enumerate(docker.postgres_config_files(postgres)):
            relative = f"postgres/configuration/{index:03d}.tar"
            with bundle.writer(relative) as output:
                docker.call(
                    ["cp", "--archive", f"{postgres['Id']}:{path}", "-"], output=output
                )
            pg_config_files.append({"source": path, "archive": relative})
        bundle.write_json("configuration/compose.json", inventory.compose)
        bundle.write_json("configuration/containers.json", inventory.containers)
        file_mapping = []
        with bundle.writer("configuration/files.tar") as output:
            with tarfile.open(fileobj=output, mode="w", dereference=True) as archive:
                for index, path in enumerate(inventory.config_files):
                    name = f"files/{index:03d}/{path.name}"
                    archive.add(path, arcname=name, recursive=False)
                    file_mapping.append({"source": str(path), "archive_path": name})
        _require_quiet(context, docker, inventory)
        _identity_check(context, docker, resources)
        context.checkpoint(
            "verifying_backup", "Checking all artifacts before publishing the backup"
        )
        version = (config.repo_root / "VERSION").read_text(encoding="utf-8").strip()
        from telemax_maintenance.runtime import installed

        current = installed(config)
        bundle.finish(
            {
                "consistency": "application-writers-stopped",
                "checkout_version": version,
                "installed_release": {
                    key: current.get(key) for key in ("version", "commit", "release_id")
                }
                if current
                else None,
                "image_ids": inventory.image_ids,
                "databases": list(config.backup.databases),
                "stateful_services": list(config.backup.stateful_services),
                "originally_running": [
                    inventory.container(config.backup.postgres_service)["Id"],
                    *inventory.restart_ids,
                ],
                "mounts": inventory.mounts,
                "configuration_files": file_mapping,
                "postgres_configuration": pg_config_files,
            }
        )
        context.operation.backup_id = bundle.id
        context.store.save(context.operation)
        context.store.event(
            context.operation,
            "Complete backup published; restore test is still required",
        )
    except BaseException as exc:
        failure = exc

    if (
        (not hold or failure is not None)
        and frozen
        and not isinstance(failure, (CommandTimeout, KeyboardInterrupt, SystemExit))
    ):
        try:
            resume_services(context, docker)
        except BaseException as exc:
            context.store.event(
                context.operation,
                "Services require manual resume; backup is not retried",
            )
            if failure is None:
                failure = exc
    elif not hold and context.operation.needs_resume:
        context.store.event(
            context.operation, "Interrupted/uncertain stop requires manual resume"
        )
    if failure is not None:
        raise failure
    return inventory


def resume_failed(runner, operation_id: str, confirmation: str):
    """Operator-only recovery, separate from acknowledging or rerunning backup."""
    from telemax_maintenance.locking import deployment_lock
    from telemax_maintenance.runner import Context

    if confirmation != runner.config.deployment or runner.config.backup is None:
        raise BackupError(
            "Backup configuration and exact deployment confirmation are required"
        )
    runner.store.prepare()
    with deployment_lock(runner.store.lock_path) as lock_fd:
        runner.store.bind()
        operation = runner.store.get(operation_id)
        if (
            operation.kind != OperationKind.BACKUP
            or operation.status not in (Status.FAILED, Status.INTERRUPTED)
            or not operation.needs_resume
        ):
            raise BackupError(
                "Only a failed/interrupted backup needing resume is eligible"
            )
        context = Context(runner.store, operation, lock_fd)
        docker = Docker(runner.config, lock_fd)
        docker.local_daemon()
        resume_services(context, docker)
        return operation
