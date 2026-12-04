"""Restore frozen update data in place before traffic is reopened, or with consent."""

import json
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from telemax_maintenance.bundle import private_directory, verify_backup
from telemax_maintenance.errors import MaintenanceError
from telemax_maintenance.extraction import extract_mount
from telemax_maintenance.preparation import compose_file, write_plan
from telemax_maintenance.restore import _environment, _healthcheck


def _copy_file(source, destination):
    source, destination = Path(source), Path(destination)
    shutil.copy2(source, destination, follow_symlinks=False)
    stat = source.lstat()
    os.chown(destination, stat.st_uid, stat.st_gid, follow_symlinks=False)
    return str(destination)


def replace_payload(source: Path, payload: Path):
    """Preserve a mounted inode; copy numeric owners without following symlinks."""
    if (
        source.is_symlink()
        or not source.exists()
        or source.is_dir() != payload.is_dir()
    ):
        raise MaintenanceError("Storage shape changed during update")
    if source.is_dir():
        for child in source.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        shutil.copytree(
            payload, source, dirs_exist_ok=True, symlinks=True, copy_function=_copy_file
        )
        for original in payload.rglob("*"):
            target = source / original.relative_to(payload)
            owner = original.lstat()
            os.chown(target, owner.st_uid, owner.st_gid, follow_symlinks=False)
    else:
        with payload.open("rb") as original, source.open("wb") as target:
            shutil.copyfileobj(original, target, 1_048_576)
    stat = payload.stat()
    os.chown(source, stat.st_uid, stat.st_gid)
    os.chmod(source, stat.st_mode & 0o777)


def project_containers(config, docker):
    """Inspect only the exact configured project, never name-prefix matches."""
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
    return docker.inspect(ids) if ids else []


def restore_data(context, docker, intent, root):
    """Restore known mounts, DB dumps and stateful layers while all writers stop."""
    config = context.store.config
    manifest = verify_backup(config, context.operation.backup_id)
    bundle = config.backup.destination / context.operation.backup_id
    saved = json.loads((bundle / "configuration/containers.json").read_text())
    previous = {
        item["Config"]["Labels"]["com.docker.compose.service"]: item for item in saved
    }
    actual = project_containers(config, docker)
    by_name = {
        item["Config"]["Labels"]["com.docker.compose.service"]: item for item in actual
    }
    if set(previous) != set(by_name) or len(actual) != len(previous):
        raise MaintenanceError(
            "Deployment service set changed; manual recovery required"
        )
    postgres = by_name[config.backup.postgres_service]
    if (
        postgres["Id"] != previous[config.backup.postgres_service]["Id"]
        or postgres["Image"] != previous[config.backup.postgres_service]["Image"]
    ):
        raise MaintenanceError("PostgreSQL identity changed")
    actual_sources = {
        (mount["Type"], str(Path(mount["Source"]).resolve()))
        for item in actual
        for mount in item.get("Mounts", [])
    }
    staging = root / ("rollback-data-" + uuid4().hex)
    private_directory(staging)
    payloads = []
    for index, mount in enumerate(manifest["mounts"]):
        source = Path(mount["source"])
        resolved = source.resolve()
        if (
            (mount["type"], str(resolved)) not in actual_sources
            or resolved == Path(resolved.anchor)
            or resolved in config.state_dir.parents
            or resolved == config.state_dir
            or resolved in config.backup.destination.parents
            or resolved == config.backup.destination
            or not source.exists()
            or source.is_symlink()
        ):
            raise MaintenanceError("Unsafe or replaced rollback storage")
        payloads.append(
            (source, extract_mount(bundle / mount["archive"], staging / str(index)))
        )
    for item in actual:
        if item["Id"] != postgres["Id"]:
            docker.call(
                ["stop", "--time", str(config.backup.stop_timeout_seconds), item["Id"]]
            )
    if any(
        item["State"].get("Running")
        for item in project_containers(config, docker)
        if item["Id"] != postgres["Id"]
    ):
        raise MaintenanceError("Writers are still running")
    docker.require_no_external_sessions(postgres)
    context.checkpoint(
        "rolling_back_data", "Restoring the complete pre-update snapshot"
    )
    for source, payload in payloads:
        replace_payload(source, payload)
    roles = json.loads(
        docker.postgres(
            postgres,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=postgres",
                "-At",
                "--command=SELECT json_agg(rolname) FROM pg_roles",
            ],
        )
    )
    creates = set()
    for role in roles:
        creates.add('CREATE ROLE "' + role.replace('"', '""') + '";')
        if role.isascii() and role.replace("_", "").isalnum() and role.lower() == role:
            creates.add(f"CREATE ROLE {role};")
    with tempfile.TemporaryFile(dir=root) as sql:
        for line in (
            (bundle / "postgres/roles.sql")
            .read_text(encoding="utf-8")
            .splitlines(keepends=True)
        ):
            if line.strip() not in creates:
                sql.write(line.encode())
        sql.seek(0)
        docker.postgres(
            postgres,
            ["psql", "--no-psqlrc", "--dbname=postgres", "--set=ON_ERROR_STOP=1"],
            input_file=sql,
        )
    for name in config.backup.databases:
        docker.postgres(postgres, ["dropdb", "--if-exists", "--force", name])
        with (bundle / f"postgres/{name}.dump").open("rb") as source:
            docker.postgres(
                postgres,
                ["pg_restore", "--exit-on-error", "--create", "--dbname=postgres"],
                input_file=source,
            )
    pgdata = PurePosixPath(
        _environment(postgres).get("PGDATA", "/var/lib/postgresql/data")
    )
    docker.call(
        ["stop", "--time", str(config.backup.stop_timeout_seconds), postgres["Id"]]
    )
    for entry in manifest["postgres_configuration"]:
        destination = PurePosixPath(entry["source"])
        with tarfile.open(bundle / entry["archive"]) as archive:
            members = archive.getmembers()
            if (
                pgdata not in destination.parents
                or ".." in destination.parts
                or len(members) != 1
                or not members[0].isfile()
                or members[0].name != destination.name
            ):
                raise MaintenanceError("Unsafe PostgreSQL configuration archive")
        with (bundle / entry["archive"]).open("rb") as source:
            docker.call(
                ["cp", "--archive", "-", f"{postgres['Id']}:{destination.parent}"],
                input_file=source,
            )
    docker.call(["start", postgres["Id"]])
    docker.wait_ready(postgres["Id"])
    # previous.json is escaped for Compose: decode its resolved config before edits.
    plan = docker.json(
        [
            "compose",
            "--project-name",
            config.deployment,
            "--file",
            intent["old_file"],
            "config",
            "--format",
            "json",
        ]
    )
    for index, name in enumerate(config.backup.stateful_services):
        old = previous[name]
        image = docker.json(["image", "inspect", old["Image"]])[0]
        platform = f"{image['Os']}/{image['Architecture']}"
        tag = (
            f"telemax-rollback/{context.operation.id.replace('-', '')}-{index}:snapshot"
        )
        with (bundle / f"rootfs/{name}.tar").open("rb") as source:
            restored_image = (
                docker.call(
                    [
                        "image",
                        "import",
                        "--platform",
                        platform,
                        "-",
                        tag,
                    ],
                    input_file=source,
                )
                .decode()
                .strip()
            )
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", restored_image):
            raise MaintenanceError("Invalid restored image id")
        definition = plan["services"][name]
        definition.update(
            image=restored_image,
            entrypoint=old["Config"].get("Entrypoint") or [],
            command=old["Config"].get("Cmd") or [],
            environment=_environment(old),
        )
        for field, saved in (("user", "User"), ("working_dir", "WorkingDir")):
            if old["Config"].get(saved):
                definition[field] = old["Config"][saved]
        health = _healthcheck(old["Config"])
        if health:
            definition["healthcheck"] = health
    path = root / "rollback" / "runtime.json"
    write_plan(path, plan)
    compose_file(
        docker,
        config.deployment,
        path,
        "up",
        "--no-start",
        "--no-deps",
        "--no-build",
        "--pull",
        "never",
        "--force-recreate",
        *config.backup.stateful_services,
    )
    return path
