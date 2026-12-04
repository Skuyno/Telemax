"""Frozen, backed-up application updates with explicit durable recovery gates."""

import time
from pathlib import Path

from telemax_maintenance.backup import backup, resume_services
from telemax_maintenance.bundle import digest
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import CommandTimeout, MaintenanceError, StateError
from telemax_maintenance.ingress import Ingress, ensure_ingress, stop_ingress
from telemax_maintenance.inventory import start_order
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.preparation import compose_file, prepare
from telemax_maintenance.restore import _require_host
from telemax_maintenance.rollback import project_containers, restore_data
from telemax_maintenance.runtime import select


def _save(context, **changes):
    for key, value in changes.items():
        setattr(context.operation, key, value)
    context.store.save(context.operation)


def _services(config, docker):
    return {
        item["Config"]["Labels"]["com.docker.compose.service"]: item
        for item in project_containers(config, docker)
    }


def probe(docker, container, definition):
    """Probe an internal loopback URL with a fixed command, never caller shell code."""
    docker.wait_ready(container["Id"])
    if definition is None:
        return
    url = f"http://127.0.0.1:{definition['port']}{definition['path']}"
    tool = definition["tool"]
    arguments = {
        "python": [
            "python",
            "-c",
            "import urllib.request,sys; "
            "urllib.request.urlopen(sys.argv[1],timeout=5).close()",
            url,
        ],
        "node": [
            "node",
            "-e",
            "fetch(process.argv[1],{signal:AbortSignal.timeout(5000)}).then(r=>{if(!r.ok)process.exit(1)}).catch(()=>process.exit(1))",
            url,
        ],
        "wget": ["wget", "-q", "--spider", "-T", "5", url],
    }[tool]
    deadline = time.monotonic() + docker.settings.start_timeout_seconds
    while True:
        try:
            docker.call(["exec", container["Id"], *arguments])
            return
        except CommandTimeout:
            raise
        except MaintenanceError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def start_private(context, docker, path, applications):
    """Start existing infrastructure IDs and recreate only application services."""
    config = context.store.config
    plan = docker.json(
        [
            "compose",
            "--project-name",
            config.deployment,
            "--file",
            str(path),
            "config",
            "--format",
            "json",
        ]
    )
    actual = _services(config, docker)
    for name in start_order(plan["services"]):
        if name in config.update.infrastructure:
            item = actual[name]
            if item["Image"] != plan["services"][name]["image"]:
                raise MaintenanceError("Infrastructure image changed unexpectedly")
            if not item["State"].get("Running"):
                docker.call(["start", item["Id"]])
            docker.wait_ready(item["Id"])
    private = [name for name in applications if name != config.update.nginx_service]
    for name in (name for name in start_order(plan["services"]) if name in private):
        compose_file(
            docker,
            config.deployment,
            path,
            "up",
            "--detach",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            name,
        )
        actual = _services(config, docker)
        if actual[name]["Image"] != plan["services"][name]["image"]:
            raise MaintenanceError("Unexpected application image")
        probe(docker, actual[name], config.update.probes.get(name))


def open_ingress(context, docker, path):
    """Persist the no-auto-rollback boundary before the first public start request."""
    config = context.store.config
    stop_ingress(context, docker)
    _save(context, writes_reopened=True)
    compose_file(
        docker,
        config.deployment,
        path,
        "up",
        "--detach",
        "--no-deps",
        "--no-build",
        "--pull",
        "never",
        config.update.nginx_service,
    )
    nginx = _services(config, docker)[config.update.nginx_service]
    docker.wait_ready(nginx["Id"])
    docker.call(["exec", nginx["Id"], "nginx", "-t"])
    probe(docker, nginx, config.update.probes.get(config.update.nginx_service))


def _select(context, docker, path, metadata):
    files = {
        name: item["Config"]["Labels"]["com.docker.compose.project.config_files"].split(
            ","
        )
        for name, item in _services(context.store.config, docker).items()
    }
    select(
        context.store.config,
        Path(path),
        version=metadata.get("version"),
        commit=metadata.get("commit"),
        release_id=metadata.get("release_id"),
        container_files=files,
    )


def read_intent(context):
    """Recovery accepts only this operation's checksummed private plans."""
    root = context.store.root / "deployments" / context.operation.id
    intent = context.store._read_json(root / "update.json")
    if (
        intent.get("deployment") != context.store.config.deployment
        or intent.get("operation_id") != context.operation.id
    ):
        raise StateError("Update intent belongs to another operation")
    for kind, basename in (("old", "previous.json"), ("new", "runtime.json")):
        path = Path(intent[f"{kind}_file"])
        if (
            path != root / basename
            or path.is_symlink()
            or digest(path) != intent[f"{kind}_sha256"]
        ):
            raise StateError("Invalid saved update plan")
    if digest(root / "ingress.json") != intent["ingress_sha256"]:
        raise StateError("Invalid saved ingress plan")
    return root, intent


def rollback(context, docker, intent, root):
    """Return to the old snapshot; caller has checked the traffic-loss boundary."""
    if not context.operation.data_changed:
        stop_ingress(context, docker)
        if context.operation.needs_resume:
            resume_services(context, docker)
        else:
            actual = _services(context.store.config, docker)
            original = context.store._read_json(Path(intent["old_file"]))["services"]
            if set(actual) != set(original) or any(
                not actual[name]["State"].get("Running")
                or actual[name]["Image"] != definition["image"]
                for name, definition in original.items()
            ):
                raise StateError("Original services require manual inspection")
    else:
        _save(context, rollback_started=True)
        ensure_ingress(context, docker, root)
        path = restore_data(context, docker, intent, root)
        start_private(context, docker, path, intent["applications"])
        open_ingress(context, docker, path)
        _select(context, docker, path, intent["previous"] or {})
    _save(context, needs_repair=False, needs_resume=False, rolled_back=True)
    context.store.event(
        context.operation, "Previous deployment restored; update remains unsuccessful"
    )


def update(context):
    """Prepare online, freeze, back up, migrate privately and reopen after checks."""
    config = context.store.config
    _require_host()
    docker = Docker(config, context.lock_fd)
    inventory, intent = prepare(context, docker)
    root = config.state_dir / "deployments" / context.operation.id
    ingress = Ingress(context, docker, inventory, root)
    intent["ingress_sha256"] = digest(root / "ingress.json")
    from telemax_maintenance.store import _atomic_json

    _atomic_json(root / "update.json", intent)
    _save(context, needs_repair=True)
    try:
        frozen = backup(context, hold=True, on_ingress_stopped=ingress.start)
        if {item["Id"] for item in frozen.containers} != {
            item["Id"] for item in inventory.containers
        } or frozen.compose != inventory.compose:
            raise MaintenanceError("Deployment changed while preparing release")
        # Retain exact old images even if an operator later prunes dangling images.
        for index, image in enumerate(inventory.image_ids):
            slug = context.operation.id.replace("-", "")
            tag = f"telemax-before/{slug}-{index}:snapshot"
            docker.call(
                [
                    "image",
                    "tag",
                    image,
                    tag,
                ]
            )
        context.checkpoint(
            "installing_release",
            "Starting candidate apps and migrations behind maintenance ingress",
        )
        _save(context, data_changed=True)
        start_private(context, docker, Path(intent["new_file"]), intent["applications"])
        context.checkpoint(
            "opening_release", "Application checks passed; reopening public ingress"
        )
        open_ingress(context, docker, Path(intent["new_file"]))
        _select(
            context,
            docker,
            intent["new_file"],
            {
                "version": context.operation.release_version,
                "commit": context.operation.commit_sha,
                "release_id": context.operation.release_id,
            },
        )
        _save(context, needs_repair=False, needs_resume=False)
        context.store.event(context.operation, "Release installed and verified")
    except BaseException as failure:
        if not context.operation.writes_reopened and not isinstance(
            failure, (CommandTimeout, KeyboardInterrupt, SystemExit)
        ):
            try:
                rollback(context, docker, intent, root)
            except BaseException as rollback_error:
                context.store.event(
                    context.operation,
                    "Automatic rollback failed ("
                    + type(rollback_error).__name__
                    + "); maintenance and recovery gate remain",
                )
        elif context.operation.data_changed:
            # Never restore old data after a possibly successful public start.
            try:
                nginx = _services(config, docker).get(config.update.nginx_service)
                if nginx:
                    docker.call(["stop", "--time", "10", nginx["Id"]])
                ingress.start()
            except BaseException:
                context.store.event(
                    context.operation,
                    "Inspect ingress manually; data rollback was not attempted",
                )
        raise


def repair(
    runner, operation_id, confirmation, *, allow_data_loss=False, keep_current=False
):
    """Operator recovery under the same lock; no automatic replay after a crash."""
    from telemax_maintenance.locking import deployment_lock
    from telemax_maintenance.runner import Context

    if confirmation != runner.config.deployment or runner.config.update is None:
        raise MaintenanceError(
            "Exact deployment confirmation and update policy required"
        )
    runner.store.prepare()
    with deployment_lock(runner.store.lock_path) as lock_fd:
        runner.store.bind()
        operation = runner.store.get(operation_id)
        if (
            operation.kind != OperationKind.UPDATE
            or operation.status not in (Status.FAILED, Status.INTERRUPTED)
            or not operation.needs_repair
        ):
            raise StateError("Only an unsuccessful update needing repair is eligible")
        if keep_current and (
            not operation.data_changed or operation.rollback_started or allow_data_loss
        ):
            raise StateError(
                "Current release cannot be accepted after a data rollback started"
            )
        if operation.writes_reopened and not allow_data_loss and not keep_current:
            raise StateError(
                "Traffic may have accepted new writes; --allow-data-loss is required"
            )
        context = Context(runner.store, operation, lock_fd)
        root, intent = read_intent(context)
        docker = Docker(runner.config, lock_fd)
        docker.local_daemon()
        if keep_current:
            start_private(
                context, docker, Path(intent["new_file"]), intent["applications"]
            )
            open_ingress(context, docker, Path(intent["new_file"]))
            _select(
                context,
                docker,
                intent["new_file"],
                {
                    "version": operation.release_version,
                    "commit": operation.commit_sha,
                    "release_id": operation.release_id,
                },
            )
            _save(context, needs_repair=False, needs_resume=False)
            runner.store.event(
                operation,
                "Operator verified the current release; no data rollback performed",
            )
        else:
            rollback(context, docker, intent, root)
        return operation
