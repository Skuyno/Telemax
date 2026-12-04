"""Restore admission, isolation and failure handling without real Docker."""

import copy
import io
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telemax_maintenance import restore as restore_module
from telemax_maintenance.bundle import verify_backup
from telemax_maintenance.cli import main
from telemax_maintenance.errors import (
    BackupError,
    CommandTimeout,
    ConfigurationError,
    RecoveryRequired,
    StateError,
)
from telemax_maintenance.extraction import extract_private
from telemax_maintenance.inventory import service_name
from telemax_maintenance.models import Operation, OperationKind, Status
from test_backup import backup_setup as backup_setup
from test_backup import tar_bytes


class RestoreDocker:
    """Model a distinct target, refusing every source container mutation."""

    def __init__(self, runner, source):
        """Keep source snapshots to assert that restoration never touches them."""
        self.runner = runner
        self.source = copy.deepcopy(source.containers)
        self.targets = {}
        self.calls = []
        self.databases = {}
        self.fail = None
        self.collide = False
        self.image = "sha256:" + "f" * 64
        self.restored = []

    def local_daemon(self):
        """Keep the same explicit local-daemon prerequisite."""
        self.calls.append(("local_daemon",))

    def inspect(self, ids):
        """Source IDs cannot be used for any target operation."""
        assert not set(ids).intersection(self.source)
        return [copy.deepcopy(self.targets[item]) for item in ids]

    def json(self, args):
        """Provide pinned image platform and an accessible Docker data directory."""
        if args[0] == "info":
            return str(self.runner.config.repo_root.parent)
        assert args[:2] == ["image", "inspect"]
        return [
            {"Id": value, "Os": "linux", "Architecture": "amd64"} for value in args[2:]
        ]

    def call(self, args, *, input_file=None):
        """Interpret the small set of fixed restore commands."""
        self.calls.append(tuple(args))
        if self.fail == args[0]:
            raise BackupError("secret-output-must-not-be-logged")
        if args[0] in ("container", "network", "volume"):
            return b"collision" if self.collide else b""
        if args[0] == "image":
            assert input_file.read(1)
            return self.image.encode() if args[1] == "import" else b""
        if args[0] == "compose":
            path = Path(args[args.index("--file") + 1])
            if args[-2:] == ["config", "--quiet"]:
                return b""
            assert "--no-deps" in args and args[-1] == "db"
            plan = json.loads(path.read_text())
            self.plan = plan
            identifier = "e" * 64
            definition = plan["services"]["db"]
            self.targets[identifier] = {
                "Id": identifier,
                "Config": {
                    "Env": [
                        f"{key}={value}"
                        for key, value in definition["environment"].items()
                    ],
                    "Labels": {
                        **definition["labels"],
                        "com.docker.compose.service": "db",
                    },
                },
                "State": {"Running": True},
            }
            if self.fail == "create_timeout":
                raise CommandTimeout("uncertain daemon state")
            return b""
        if args[0] == "ps":
            assert "tmrestore-" in args[-1]
            return "\n".join(self.targets).encode()
        if args[0] in ("start", "stop"):
            assert args[-1] in self.targets
            self.targets[args[-1]]["State"]["Running"] = args[0] == "start"
            return b""
        if args[0] == "cp":
            assert args[-1].split(":")[0] in self.targets
            assert input_file.read(1)
            return b""
        pytest.fail(f"Unexpected restore command {args}")

    def postgres(self, container, arguments, *, input_file):
        """Restore actual input streams in the mock target, never the source."""
        assert container["Id"] in self.targets
        self.calls.append(tuple(arguments))
        if self.fail == arguments[0]:
            raise BackupError("secret-output-must-not-be-logged")
        payload = input_file.read()
        if arguments[0] == "psql":
            assert input_file.fileno() >= 0  # subprocess stdin requires a real FD.
            assert b"CREATE ROLE postgres;" not in payload
            assert b"ALTER ROLE postgres" in payload
            assert "--set=ON_ERROR_STOP=1" in arguments
        else:
            assert arguments == [
                "pg_restore",
                "--exit-on-error",
                "--create",
                "--dbname=postgres",
            ]
            assert payload.startswith(b"PGDMP")
            self.restored.append(payload)
            name = self.runner.config.backup.databases[len(self.restored) - 1]
            self.databases[name] = 100

    def wait_ready(self, identifier):
        """Reject health failures and stopped target services."""
        assert self.targets[identifier]["State"]["Running"]
        if self.fail == "ready":
            raise BackupError("not healthy")

    def database_sizes(self, container):
        """Only completed dump restores become visible databases."""
        return dict(self.databases)

    def wait_postgres_ready(self, container):
        """Model a fully initialized database before allowing data restoration."""
        self.wait_ready(container["Id"])


@pytest.fixture
def restore_setup(backup_setup, monkeypatch):
    """Use a real verified bundle produced by the backup handler."""
    runner, source = backup_setup
    backup = runner.start(OperationKind.BACKUP, background=False)
    assert backup.status == Status.SUCCEEDED
    docker = RestoreDocker(runner, source)
    monkeypatch.setattr(restore_module, "Docker", lambda *args: docker)
    monkeypatch.setattr(restore_module, "_require_host", lambda: None)
    return runner, docker, backup.id


def run_restore(setup):
    """Submit a foreground restore with explicit copy and source confirmation."""
    runner, _, backup_id = setup
    return runner.start(
        OperationKind.RESTORE,
        background=False,
        backup_id=backup_id,
        confirmation=runner.config.deployment,
    )


def test_restore_recovers_into_new_stopped_storage(restore_setup):
    """Restoring all datasets must preserve the entire source deployment."""
    runner, docker, backup_id = restore_setup
    source = copy.deepcopy(docker.source)
    operation = run_restore(restore_setup)
    assert operation.status == Status.SUCCEEDED, runner.store.logs(operation.id)
    assert operation.backup_id == backup_id
    assert operation.restore_project != runner.config.deployment
    assert not operation.needs_cleanup
    assert len(docker.restored) == 3
    assert docker.source == source
    assert not any(item["State"]["Running"] for item in docker.targets.values())
    root = runner.store.root / "restores" / operation.id
    assert (root / "mounts/000/payload/payload").read_bytes() == b"file-data"
    receipt = json.loads((root / "COMPLETE.json").read_text())
    assert receipt["data_restored"] and not receipt["application_verified"]
    assert not receipt["applications_started"]
    plan = docker.plan
    assert plan["networks"] == {"default": {"internal": True}}
    for name, definition in plan["services"].items():
        assert definition["restart"] == "no"
        assert "ports" not in definition and "container_name" not in definition
        assert "build" not in definition and "env_file" not in definition
        assert definition["labels"][restore_module.OWNER_LABEL] == operation.id
        for mount in definition["volumes"]:
            assert Path(mount["source"]).is_relative_to(root)
        if name in runner.config.backup.stateful_services:
            assert definition["image"] == docker.image
    assert "secret-output" not in runner.store.logs(operation.id)
    assert verify_backup(runner.config, backup_id)["restore_tested"] is False


def test_isolated_restore_cannot_control_the_live_maintenance_runner(restore_setup):
    """A restored Administration receives neither the live socket nor its address."""
    runner, docker, backup_id = restore_setup

    def add_live_control(containers):
        admin = next(
            item for item in containers if service_name(item) == "administration"
        )
        admin["Config"]["Env"].append(
            "MAINTENANCE_SOCKET=/run/telemax-maintenance/maintenance.sock"
        )
        admin["Mounts"].append(
            {
                "Type": "bind",
                "Source": str(runner.config.state_dir / "control"),
                "Destination": "/run/telemax-maintenance",
                "RW": False,
            }
        )

    _rewrite_artifact(
        runner, backup_id, "configuration/containers.json", add_live_control
    )
    operation = run_restore(restore_setup)
    assert operation.status == Status.SUCCEEDED, runner.store.logs(operation.id)
    admin = docker.plan["services"]["administration"]
    assert "MAINTENANCE_SOCKET" not in admin["environment"]
    assert not any(
        mount["target"] == "/run/telemax-maintenance" for mount in admin["volumes"]
    )


@pytest.mark.parametrize("failure", ["pg_restore", "psql", "ready", "start", "cp"])
def test_restore_failure_stops_target_and_never_starts_apps(restore_setup, failure):
    """Every known data/config failure leaves only a stopped inspectable target."""
    runner, docker, _ = restore_setup
    docker.fail = failure
    operation = run_restore(restore_setup)
    assert operation.status == Status.FAILED
    assert not operation.needs_cleanup
    assert not any(item["State"]["Running"] for item in docker.targets.values())
    assert not (
        runner.store.root / "restores" / operation.id / "COMPLETE.json"
    ).exists()
    assert "secret-output" not in runner.store.logs(operation.id)
    with pytest.raises(RecoveryRequired):
        run_restore(restore_setup)


def test_timeout_requires_explicit_stop_then_acknowledgement(restore_setup):
    """A timeout cannot be acknowledged based on a potentially early inspection."""
    runner, docker, _ = restore_setup
    docker.fail = "create_timeout"
    operation = run_restore(restore_setup)
    assert operation.needs_cleanup
    with pytest.raises(StateError, match="Stop"):
        runner.acknowledge(operation.id, runner.config.deployment)
    with pytest.raises(StateError):
        restore_module.stop_failed_restore(
            runner, operation.id, runner.config.deployment
        )
    docker.fail = None
    restored = restore_module.stop_failed_restore(
        runner, operation.id, operation.restore_project
    )
    assert not restored.needs_cleanup and restored.status == Status.FAILED
    runner.acknowledge(operation.id, runner.config.deployment)


def test_restore_refuses_existing_target_resources(restore_setup):
    """Project collisions fail before image loading or any container action."""
    runner, docker, _ = restore_setup
    docker.collide = True
    operation = run_restore(restore_setup)
    assert operation.status == Status.FAILED
    assert not docker.targets
    assert not any(
        call[0] in ("image", "start", "stop", "compose") for call in docker.calls
    )


def test_stop_refuses_foreign_target_container(restore_setup):
    """Matching a project label is insufficient authority to stop a container."""
    runner, docker, _ = restore_setup
    docker.fail = "create_timeout"
    operation = run_restore(restore_setup)
    next(iter(docker.targets.values()))["Config"]["Labels"][
        restore_module.OWNER_LABEL
    ] = "foreign"
    docker.fail = None
    with pytest.raises(BackupError, match="Foreign"):
        restore_module.stop_failed_restore(
            runner, operation.id, operation.restore_project
        )
    assert runner.store.get(operation.id).needs_cleanup


@pytest.mark.parametrize(
    "backup_id,confirmation",
    [(None, None), ("bad", "telemax-test"), (str(uuid4()), "wrong")],
)
def test_restore_invalid_request_creates_no_operation(runner, backup_id, confirmation):
    """Unconfirmed or malformed restore requests fail before recording work."""
    with pytest.raises(ConfigurationError):
        runner.start(
            OperationKind.RESTORE, backup_id=backup_id, confirmation=confirmation
        )
    assert not runner.config.state_dir.exists()


def test_restore_detects_corrupt_copy_before_docker(restore_setup):
    """Even an admitted request must fail closed on artifact corruption."""
    runner, docker, backup_id = restore_setup
    (runner.config.backup.destination / backup_id / "images.tar").write_bytes(b"broken")
    with pytest.raises(BackupError):
        run_restore(restore_setup)
    assert not docker.calls


def _rewrite_artifact(runner, backup_id, name, change):
    """Keep checksums valid while testing a structurally unsupported snapshot."""
    from telemax_maintenance.bundle import digest

    root = runner.config.backup.destination / backup_id
    path = root / name
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for item in manifest["files"]:
        if item["path"] == name:
            item.update(size=path.stat().st_size, sha256=digest(path))
    manifest_path.write_text(json.dumps(manifest))
    (root / "COMPLETE.json").write_text(
        json.dumps(
            {
                "backup_id": backup_id,
                "manifest_sha256": digest(manifest_path),
            }
        )
    )


def test_restore_rebuilds_runtime_from_allowlist(restore_setup):
    """Source Compose extensions cannot accidentally escape the recovery project."""
    runner, docker, backup_id = restore_setup
    _rewrite_artifact(
        runner,
        backup_id,
        "configuration/compose.json",
        lambda data: data["services"]["identity"].update(
            {
                "network_mode": "host",
                "privileged": True,
                "ports": ["8000:8000"],
                "post_start": [{"command": "unsafe-hook"}],
                "build": "/source-checkout",
                "container_name": "source-identity",
            }
        ),
    )
    operation = run_restore(restore_setup)
    assert operation.status == Status.SUCCEEDED
    service = docker.plan["services"]["identity"]
    assert not {
        "network_mode",
        "privileged",
        "ports",
        "post_start",
        "build",
        "container_name",
    }.intersection(service)


def test_restore_space_failure_has_no_docker_side_effects(restore_setup, monkeypatch):
    """Low free space rejects the target before unpacking or loading images."""
    runner, docker, _ = restore_setup
    monkeypatch.setattr(
        restore_module.shutil, "disk_usage", lambda path: SimpleNamespace(free=1)
    )
    operation = run_restore(restore_setup)
    assert operation.status == Status.FAILED
    assert not any(
        call[0] in ("image", "compose", "start", "stop") for call in docker.calls
    )
    assert not (runner.store.root / "restores" / operation.id).exists()


def test_queued_restore_keeps_copy_identity(restore_setup, monkeypatch):
    """A detached worker uses persisted parameters rather than defaults/latest copy."""
    runner, _, backup_id = restore_setup
    process = SimpleNamespace(wait=lambda: None)
    monkeypatch.setattr(runner, "_spawn", lambda operation_id: process)
    queued = runner.start(
        OperationKind.RESTORE,
        backup_id=backup_id,
        confirmation=runner.config.deployment,
    )
    assert queued.status == Status.QUEUED
    fresh = runner.store.get(queued.id)
    assert (
        fresh.backup_id == backup_id and fresh.restore_project == queued.restore_project
    )
    done = runner.execute_queued(queued.id)
    assert done.status == Status.SUCCEEDED


def test_compose_values_are_literal_and_options_not_reused():
    """Snapshot dollars must survive Compose interpolation byte-for-byte."""
    assert restore_module._escape({"password": "$var${SECRET}$$"}) == {
        "password": "$$var$${SECRET}$$$$"
    }


def test_cli_restore_requires_parameters(config_file, capsys):
    """Bare restore never launches a worker or reports successful acceptance."""
    assert main(["--config", str(config_file), "run", "restore"]) == 1
    assert "confirmation" in capsys.readouterr().err


def test_operation_restore_fields_roundtrip(restore_setup):
    """Background workers receive the exact copy and generated target identity."""
    operation = run_restore(restore_setup)
    assert Operation.from_dict(operation.to_dict()) == operation
    raw = operation.to_dict()
    raw["restore_project"] = "source-project"
    with pytest.raises(ValueError):
        Operation.from_dict(raw)


def test_globals_only_skips_exact_bootstrap_create(tmp_path):
    """Role quoting must not remove other roles or password/privilege statements."""
    path = tmp_path / "roles.sql"
    path.write_text(
        'CREATE ROLE "A""B";\nALTER ROLE "A""B" LOGIN;\nCREATE ROLE other;\n'
    )
    result = restore_module._roles(path, 'A"B')
    assert result == b'ALTER ROLE "A""B" LOGIN;\nCREATE ROLE other;\n'


@pytest.mark.parametrize(
    "kind", ["escape", "absolute", "symlink", "hardlink", "device", "duplicate"]
)
def test_extraction_rejects_unsafe_members(tmp_path, kind):
    """Corrupt archives must never create files outside the new restore tree."""
    path = tmp_path / "bad.tar"
    with tarfile.open(path, "w") as archive:
        item = tarfile.TarInfo("payload")
        if kind == "escape":
            item.name = "../outside"
        elif kind == "absolute":
            item.name = "/outside"
        elif kind in ("symlink", "hardlink"):
            item.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
            item.linkname = "../outside"
        elif kind == "device":
            item.type = tarfile.CHRTYPE
        archive.addfile(item)
        if kind == "duplicate":
            archive.addfile(item)
    with pytest.raises(BackupError):
        extract_private(path, tmp_path / "new")
    assert not (tmp_path / "outside").exists()


def test_extraction_keeps_payload_and_rejects_replay(tmp_path):
    """A new private tree receives bytes; an existing directory is never reused."""
    path = tmp_path / "safe.tar"
    path.write_bytes(tar_bytes({"dir/message": b"private-message"}))
    extract_private(path, tmp_path / "new")
    assert (tmp_path / "new/dir/message").read_bytes() == b"private-message"
    with pytest.raises(BackupError, match="already exists"):
        extract_private(path, tmp_path / "new")


@pytest.mark.skipif(os.name != "posix", reason="POSIX links and numeric ownership")
def test_extraction_allows_internal_tls_links(tmp_path):
    """Let's Encrypt's relative live-to-archive links remain inside the new tree."""
    path = tmp_path / "tls.tar"
    with tarfile.open(path, "w") as archive:
        item = tarfile.TarInfo("tls/archive/cert.pem")
        item.uid, item.gid = os.getuid(), os.getgid()
        item.size = 4
        archive.addfile(item, io.BytesIO(b"cert"))
        item = tarfile.TarInfo("tls/live/cert.pem")
        item.uid, item.gid = os.getuid(), os.getgid()
        item.type = tarfile.SYMTYPE
        item.linkname = "../archive/cert.pem"
        archive.addfile(item)
    extract_private(path, tmp_path / "new")
    assert (tmp_path / "new/tls/live/cert.pem").read_bytes() == b"cert"
