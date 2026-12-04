"""Prepare new application images while the old deployment still serves users."""

import copy
import re
import shutil
from dataclasses import replace
from pathlib import Path

from telemax_maintenance.bundle import digest, private_directory
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import MaintenanceError
from telemax_maintenance.extraction import extract_private
from telemax_maintenance.inventory import collect
from telemax_maintenance.restore import _escape
from telemax_maintenance.runtime import installed
from telemax_maintenance.store import _atomic_json


def compose_file(docker, project: str, path: Path, *args):
    """Run an explicit private plan; no implicit working-directory Compose file."""
    return docker.call(
        [
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(path.parent),
            "--file",
            str(path),
            *args,
        ]
    )


def write_plan(path: Path, value: dict) -> None:
    """Store secrets privately and preserve literal dollars through Compose."""
    private_directory(path.parent)
    _atomic_json(path, _escape(value))


def pinned_plan(inventory) -> dict:
    """Keep runtime topology, env, volumes and network names; pin actual images."""
    plan = copy.deepcopy(inventory.compose)
    for item in inventory.containers:
        name = item["Config"]["Labels"]["com.docker.compose.service"]
        definition = plan["services"][name]
        definition.pop("build", None)
        definition.pop("env_file", None)
        definition["image"] = item["Image"]
        definition["pull_policy"] = "never"
    return plan


def compatible_topology(bootstrap, candidate, repo, source, applications):
    """Require an image-only release; normalize staged paths before comparing."""

    def normalize(value, root):
        if isinstance(value, dict):
            return {key: normalize(item, root) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item, root) for item in value]
        if isinstance(value, str) and (
            value == str(root) or value.startswith((str(root) + "/", str(root) + "\\"))
        ):
            return "@checkout" + value[len(str(root)) :].replace("\\", "/")
        return value

    plans = []
    for original, root in ((bootstrap, repo), (candidate, source)):
        plan = normalize(copy.deepcopy(original), root)
        for name in applications:
            definition = plan.get("services", {}).get(name, {})
            definition.pop("image", None)
            definition.pop("pull_policy", None)
        plans.append(plan)
    if plans[0] != plans[1]:
        raise MaintenanceError(
            "Release changes topology or environment; manual migration required"
        )


def prepare(context, docker):
    """Fetch exact SHA, overlay private server config and build without downtime."""
    config, operation = context.store.config, context.operation
    settings = config.update
    context.checkpoint("update_preflight", "Inspecting installed topology and storage")
    inventory = collect(config, docker)
    networks = set()
    for item in inventory.containers:
        mode = item.get("HostConfig", {}).get("NetworkMode", "")
        if mode == "host" or mode.startswith("container:"):
            raise MaintenanceError(
                "Managed updates require private project bridge networks"
            )
        networks.update(item.get("NetworkSettings", {}).get("Networks", {}))
    if networks:
        for network in docker.json(["network", "inspect", *sorted(networks)]):
            options = network.get("Options") or {}
            if (
                network.get("Driver") != "bridge"
                or (network.get("Labels") or {}).get("com.docker.compose.project")
                != config.deployment
                or any(
                    options.get("com.docker.network.bridge.gateway_mode_" + family)
                    not in (None, "nat")
                    for family in ("ipv4", "ipv6")
                )
                or options.get("com.docker.network.bridge.trusted_host_interfaces")
            ):
                raise MaintenanceError(
                    "External or directly routed networks bypass maintenance ingress"
                )
    services = inventory.compose["services"]
    if (
        not set(settings.infrastructure) <= set(services)
        or settings.nginx_service not in services
    ):
        raise MaintenanceError("Configured update infrastructure or ingress is missing")
    applications = sorted(set(services) - set(settings.infrastructure))
    if settings.nginx_service not in applications:
        raise MaintenanceError("nginx must be an application service")
    if any(not item["State"]["Running"] for item in inventory.containers):
        raise MaintenanceError("All deployment services must be running before update")
    for item in inventory.containers:
        name = item["Config"]["Labels"]["com.docker.compose.service"]
        if name != settings.nginx_service and item.get("HostConfig", {}).get(
            "PortBindings"
        ):
            raise MaintenanceError(
                "Only nginx may publish host ports for managed updates"
            )
        if name in applications and name != settings.nginx_service:
            health = item["Config"].get("Healthcheck", {}).get("Test", [])
            if name not in settings.probes and (not health or health == ["NONE"]):
                raise MaintenanceError(
                    "Every application needs a healthcheck or HTTP probe"
                )
        if name in applications:
            for mount in item.get("Mounts", []):
                if (
                    mount["Type"] == "bind"
                    and Path(mount["Source"]).is_dir()
                    and Path(mount["Source"]).resolve().is_relative_to(config.repo_root)
                ):
                    raise MaintenanceError(
                        "Source-code bind mounts require a manual deployment"
                    )
    current = installed(config)
    root = config.state_dir / "deployments" / operation.id
    private_directory(root.parent)
    if root.exists():
        raise MaintenanceError("Prepared operation cannot be replayed")
    if shutil.disk_usage(root.parent).free < settings.minimum_free_bytes:
        raise MaintenanceError("Insufficient free space for release preparation")
    docker_root = docker.json(["info", "--format", "{{json .DockerRootDir}}"])
    if shutil.disk_usage(docker_root).free < settings.minimum_free_bytes:
        raise MaintenanceError("Insufficient Docker storage for release preparation")
    root.mkdir(mode=0o700)
    context.checkpoint("fetching_release", "Fetching the selected immutable commit")
    repository = root / "git"
    docker.call(["init", "--bare", str(repository)], executable="git")
    docker.call(
        [
            "--git-dir",
            str(repository),
            "-c",
            "credential.helper=",
            "fetch",
            "--no-tags",
            "--depth=1",
            f"https://github.com/{settings.repository}.git",
            operation.commit_sha,
        ],
        executable="git",
    )
    sha = (
        docker.call(
            ["--git-dir", str(repository), "rev-parse", "FETCH_HEAD^{commit}"],
            executable="git",
        )
        .decode()
        .strip()
    )
    if sha != operation.commit_sha:
        raise MaintenanceError("Fetched commit differs from selected release")
    archive = root / "source.tar"
    with archive.open("xb") as target:
        docker.call(
            ["--git-dir", str(repository), "archive", "--format=tar", sha],
            executable="git",
            output=target,
        )
    source = root / "source"
    extract_private(archive, source)
    if (source / "VERSION").read_text(
        encoding="utf-8"
    ).strip() != operation.release_version:
        raise MaintenanceError("Release tag and VERSION do not match")
    # Copy only operator-owned files from the checkout, never overwrite host files.
    for path in inventory.config_files:
        if path.resolve().is_relative_to(config.repo_root):
            relative = path.resolve().relative_to(config.repo_root)
            if (
                relative.as_posix() == "VERSION"
                or path in config.backup.compose_files
                and relative.as_posix() == "deploy/docker-compose.yml"
            ):
                continue
            target = source / relative
            if not target.resolve().is_relative_to(source.resolve()):
                raise MaintenanceError("Server config would leave staged checkout")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            target.chmod(0o600)
    # Build using installed Compose build definitions with contexts remapped to SHA.
    # v1 updates code/images only; topology/env changes require a reviewed migration.
    if any(
        not path.is_relative_to(config.repo_root)
        for path in config.backup.compose_files
    ):
        raise MaintenanceError("Bootstrap Compose files must be inside the checkout")
    bootstrap = docker.compose(bootstrap=True)
    candidate_config = replace(
        config,
        repo_root=source,
        state_dir=root / "candidate-bootstrap",
        backup=replace(
            config.backup,
            compose_files=tuple(
                source / path.relative_to(config.repo_root)
                for path in config.backup.compose_files
            ),
        ),
    )
    candidate_bootstrap = Docker(candidate_config, context.lock_fd).compose()
    compatible_topology(
        bootstrap, candidate_bootstrap, config.repo_root, source, applications
    )
    build_plan = {"services": {}}
    for name in applications:
        definition = copy.deepcopy(bootstrap["services"][name].get("build"))
        if not isinstance(definition, dict) or set(definition) - {
            "context",
            "dockerfile",
            "args",
            "target",
            "labels",
            "network",
            "no_cache",
            "pull",
        }:
            raise MaintenanceError("Unsupported application build definition")
        if not isinstance(definition, dict):
            raise MaintenanceError(
                "Each application needs a local Docker build definition"
            )
        original_context = Path(definition["context"]).resolve()
        if not original_context.is_relative_to(config.repo_root):
            raise MaintenanceError("External build contexts are unsupported")
        definition["context"] = str(
            source / original_context.relative_to(config.repo_root)
        )
        definition["labels"] = {
            **definition.get("labels", {}),
            "org.opencontainers.image.revision": operation.commit_sha,
        }
        dockerfile = Path(definition.get("dockerfile", "Dockerfile"))
        if dockerfile.is_absolute() or ".." in dockerfile.parts:
            raise MaintenanceError("Unsafe Dockerfile path")
        tag = f"telemax-release/{operation.id.replace('-', '')}-{name}:candidate"
        build_plan["services"][name] = {"build": definition, "image": tag}
    build_file = root / "build.json"
    write_plan(build_file, build_plan)
    context.checkpoint(
        "building_release",
        "Building application images while current services stay online",
    )
    compose_file(docker, config.deployment, build_file, "build", *applications)
    candidate = pinned_plan(inventory)
    for name in applications:
        tag = build_plan["services"][name]["image"]
        image = docker.json(["image", "inspect", tag])[0]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image["Id"]):
            raise MaintenanceError("Cannot pin candidate image")
        old_image = docker.json(
            ["image", "inspect", inventory.container(name)["Image"]]
        )[0]
        if image.get("Config", {}).get("Volumes", {}) != old_image.get(
            "Config", {}
        ).get("Volumes", {}):
            raise MaintenanceError("New image declares different persistent storage")
        candidate["services"][name]["image"] = image["Id"]
    old_file, new_file = root / "previous.json", root / "runtime.json"
    write_plan(old_file, pinned_plan(inventory))
    write_plan(new_file, candidate)
    compose_file(docker, config.deployment, new_file, "config", "--quiet")
    intent = {
        "deployment": config.deployment,
        "operation_id": operation.id,
        "applications": applications,
        "previous": current,
        "old_file": str(old_file),
        "new_file": str(new_file),
        "old_sha256": digest(old_file),
        "new_sha256": digest(new_file),
    }
    _atomic_json(root / "update.json", intent)
    return inventory, intent
