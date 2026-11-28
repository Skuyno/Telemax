"""Backup orchestration tests with real archives and no actual Docker commands."""

import copy
import io
import json
import os
import shutil
import tarfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from telemax_maintenance import backup as backup_module
from telemax_maintenance.bundle import verify_backup
from telemax_maintenance.cli import main
from telemax_maintenance.config import BackupConfig
from telemax_maintenance.errors import (
    BackupError,
    CommandTimeout,
    ConfigurationError,
    RecoveryRequired,
    StateError,
)
from telemax_maintenance.inventory import service_name
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.runner import Runner


def tar_bytes(files):
    """Create a real uncompressed tar stream, not a mocked checksum assertion."""
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w") as archive:
        for name, contents in files.items():
            info = tarfile.TarInfo(name)
            if os.name == "posix":
                info.uid, info.gid = os.getuid(), os.getgid()
            info.size = len(contents)
            archive.addfile(info, io.BytesIO(contents))
    return result.getvalue()


class FakeDocker:
    """Model current container state and strict command ordering in memory."""

    def __init__(self, config):
        """Create one actual-ID fixture per Compose service and cold data sources."""
        self.config = config
        self.calls = []
        self.fail = None
        self.extra_sessions = False
        self.corrupt_archive = False
        self.containers = {}
        self.services = {
            "db": {},
            "nats": {},
            "seaweedfs": {},
            "identity": {"depends_on": {"db": {}, "seaweedfs": {}}},
            "communication": {"depends_on": {"db": {}, "nats": {}}},
            "file-orchestrator": {"depends_on": {"communication": {}, "seaweedfs": {}}},
            "api-gateway": {
                "depends_on": {
                    "identity": {},
                    "communication": {},
                    "file-orchestrator": {},
                }
            },
            "web": {"depends_on": {"api-gateway": {}}},
            "nginx": {"depends_on": {"web": {}}},
            "administration": {"depends_on": {"identity": {}}},
        }
        self.source = {"services": copy.deepcopy(self.services)}
        for index, name in enumerate(self.services, 1):
            identifier = f"{index:064x}"
            running = name != "administration"  # Never start this stopped service.
            self.containers[identifier] = {
                "Id": identifier,
                "Image": f"sha256:{index:064x}",
                "SizeRootFs": 4096,
                "Config": {
                    "Env": [
                        "POSTGRES_USER=postgres",
                        "PGDATA=/var/lib/postgresql/data",
                    ],
                    "Labels": {
                        "com.docker.compose.project": config.deployment,
                        "com.docker.compose.service": name,
                        "com.docker.compose.project.config_files": ",".join(
                            str(path) for path in config.backup.compose_files
                        ),
                    },
                },
                "HostConfig": {
                    "PortBindings": {"80/tcp": [{}]} if name == "nginx" else {}
                },
                "State": {
                    "Running": running,
                    "Status": "running" if running else "exited",
                },
                "Mounts": [],
            }
        database_names = config.backup.databases
        for service, database in zip(
            ("identity", "communication", "file-orchestrator"),
            database_names,
            strict=True,
        ):
            path = config.repo_root / f"src/services/{service}/.env"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"POSTGRES_DB={database}\nPASSWORD=never-log-this-secret\n")
            self.source["services"][service]["env_file"] = [{"path": str(path)}]
            self.services[service]["environment"] = {"POSTGRES_DB": database}
        for service, target, name, rw in (
            ("db", "/var/lib/postgresql/data", "pgdata", True),
            ("seaweedfs", "/data", "seaweed", True),
            ("nginx", "/etc/letsencrypt", "tls", False),
        ):
            source = config.repo_root.parent / name
            source.mkdir()
            (source / "payload").write_bytes(b"data")
            self.by_service(service)["Mounts"].append(
                {
                    "Type": "volume",
                    "Driver": "local",
                    "Name": name,
                    "RW": rw,
                    "Source": str(source),
                    "Destination": target,
                }
            )
        self.sizes = {name: 4096 for name in database_names}

    def by_service(self, name):
        """Get a live mutable fixture, unlike inspect's immutable snapshots."""
        return next(
            item for item in self.containers.values() if service_name(item) == name
        )

    def local_daemon(self):
        """Record a local-daemon check without contacting a daemon."""
        self.calls.append(("local_daemon",))

    def compose(self, *args):
        """Return the same normalized config shape as the real Compose adapter."""
        return copy.deepcopy(self.source if args else {"services": self.services})

    def inspect(self, ids, *, sizes=False):
        """Return current state by actual id; never fabricate a missing container."""
        try:
            return [copy.deepcopy(self.containers[identifier]) for identifier in ids]
        except KeyError as exc:
            raise BackupError("Container was removed") from exc

    def json(self, args):
        """Provide pinned image sizes only for the expected metadata command."""
        assert args[:2] == ["image", "inspect"]
        return [{"Id": identifier, "Size": 4096} for identifier in args[2:]]

    def host_size(self, source):
        """Require real source paths but keep disk estimates deterministic."""
        assert Path(source).exists()
        return 4096

    def database_sizes(self, container):
        """Read known working databases without accepting a SQL string."""
        assert service_name(container) == "db"
        return dict(self.sizes)

    def require_no_external_sessions(self, container):
        """Verify project writers are stopped before allowing a snapshot."""
        assert all(
            not item["State"]["Running"]
            for item in self.containers.values()
            if service_name(item) != "db"
        )
        if self.extra_sessions:
            raise BackupError("External sessions remain")

    def call(self, args, *, output=None, **kwargs):
        """Apply only fixed expected Docker actions, optionally injecting a failure."""
        self.calls.append(tuple(args))
        command = args[0]
        if self.fail == command:
            raise BackupError("never-log-this-secret")
        if self.fail == "timeout" and command == "stop":
            raise CommandTimeout("timeout")
        if command == "ps":
            return "\n".join(self.containers).encode()
        if command in ("stop", "start"):
            item = self.containers[args[-1]]
            item["State"].update(
                Running=command == "start",
                Status="running" if command == "start" else "exited",
            )
            return b""
        if command == "image":
            assert args[1] == "save"
            output.write(tar_bytes({"manifest.json": b"[]"}))
        elif command == "cp":
            identifier, target = args[2].split(":", 1)
            item = self.containers[identifier]
            assert not item["State"]["Running"] or service_name(item) == "db"
            files = (
                {Path(target).name: b"# saved postgres configuration\n"}
                if service_name(item) == "db"
                else {f"{Path(target).name}/payload": b"file-data"}
            )
            output.write(b"broken" if self.corrupt_archive else tar_bytes(files))
        elif command == "export":
            item = self.containers[args[1]]
            assert not item["State"]["Running"]
            filename = (
                "filerldb2/meta"
                if service_name(item) == "seaweedfs"
                else "tmp/nats/jetstream/state"
            )
            output.write(tar_bytes({filename: b"state-in-container-layer"}))
        else:
            pytest.fail(f"Unexpected command: {args}")
        return b""

    def postgres(self, container, arguments, *, output=None, input_file=None):
        """Emit fixture dumps, asserting no project writer is still alive."""
        assert all(
            not item["State"]["Running"]
            for item in self.containers.values()
            if service_name(item) != "db"
        )
        self.calls.append(tuple(arguments))
        if self.fail == arguments[0]:
            raise BackupError("never-log-this-secret")
        if arguments[0] == "pg_dumpall":
            output.write(
                b"-- roles\nCREATE ROLE postgres;\n"
                b"ALTER ROLE postgres PASSWORD 'never-log-this-secret';\n"
            )
        elif arguments[0] == "pg_dump":
            assert "--format=custom" in arguments
            output.write(b"PGDMPfixture-data")
        elif arguments[0] == "pg_restore":
            assert arguments == ["pg_restore", "--file=/dev/null"]
            assert input_file.read(5) == b"PGDMP"
        else:
            pytest.fail(f"Unexpected PostgreSQL command: {arguments}")
        return b""

    def wait_ready(self, container_id):
        """Only a running fixture can be reported ready."""
        assert self.containers[container_id]["State"]["Running"]
        if self.fail == "ready":
            raise BackupError("service startup failed")

    def postgres_config_files(self, container):
        """Include server configuration even when it resides in live PGDATA."""
        assert service_name(container) == "db"
        return [
            "/var/lib/postgresql/data/postgresql.conf",
            "/var/lib/postgresql/data/pg_hba.conf",
            "/var/lib/postgresql/data/pg_ident.conf",
        ]


@pytest.fixture
def backup_setup(config, monkeypatch):
    """Wire production orchestration to in-memory Docker and an isolated disk tree."""
    settings = BackupConfig(
        destination=config.state_dir / "backups",
        compose_files=(config.repo_root / "deploy/docker-compose.yml",),
        databases=(
            "telemax_identity",
            "telemax_communication",
            "telemax_file_orchestrator",
        ),
        minimum_free_bytes=1024,
    )
    config = replace(config, backup=settings)
    docker = FakeDocker(config)
    monkeypatch.setattr(backup_module, "Docker", lambda *args: docker)
    return Runner(config), docker


def test_complete_backup_preserves_data_and_prior_availability(backup_setup):
    """A complete bundle preserves data and the original running container set."""
    runner, docker = backup_setup
    originally_running = {
        key for key, item in docker.containers.items() if item["State"]["Running"]
    }
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.SUCCEEDED, operation.error
    assert operation.backup_id == operation.id
    assert not operation.needs_resume
    assert originally_running == {
        key for key, item in docker.containers.items() if item["State"]["Running"]
    }
    assert not docker.by_service("administration")["State"]["Running"]
    assert not any(
        call[0] == "stop" and call[-1] == docker.by_service("db")["Id"]
        for call in docker.calls
    )
    manifest = verify_backup(runner.config, operation.backup_id)
    assert manifest["restore_tested"] is False
    paths = {item["path"] for item in manifest["files"]}
    assert {
        "images.tar",
        "postgres/roles.sql",
        "rootfs/nats.tar",
        "rootfs/seaweedfs.tar",
        "configuration/compose.json",
        "configuration/containers.json",
        "configuration/files.tar",
    } <= paths
    assert {f"postgres/{name}.dump" for name in runner.config.backup.databases} <= paths
    assert all("pgdata" not in item["source"] for item in manifest["mounts"])
    assert len(manifest["mounts"]) == 2
    assert len(manifest["postgres_configuration"]) == 3
    with tarfile.open(
        runner.config.backup.destination / operation.id / "rootfs/seaweedfs.tar"
    ) as archive:
        assert (
            archive.extractfile("filerldb2/meta").read() == b"state-in-container-layer"
        )
    assert "never-log-this-secret" not in runner.store.logs(operation.id)
    assert "never-log-this-secret" not in json.dumps(operation.to_dict())
    first_stop = next(
        index for index, call in enumerate(docker.calls) if call[0] == "stop"
    )
    assert docker.calls[first_stop][-1] == docker.by_service("nginx")["Id"]
    assert any(call[:2] == ("image", "save") for call in docker.calls[:first_stop])
    # Resume intent is in a separate directory and does not pollute operation listing.
    assert [item.id for item in runner.store.records()] == [operation.id]


def test_managed_runtime_preserves_bootstrap_env_files(backup_setup, monkeypatch):
    """Inlining env in a pinned plan must not lose the next release's inputs."""
    from telemax_maintenance.inventory import collect

    runner, docker = backup_setup
    secret = runner.config.repo_root / "service.env"
    secret.write_text("KEY=secret\n")
    docker.compose_files = (runner.config.state_dir / "runtime.json",)
    docker.expected_compose_files = lambda service: runner.config.backup.compose_files
    original = docker.compose

    def render(*args, bootstrap=False):
        value = original(*args)
        if bootstrap:
            value["services"]["identity"]["env_file"] = [{"path": str(secret)}]
        return value

    monkeypatch.setattr(docker, "compose", render)
    assert secret in collect(runner.config, docker).config_files
    secret.unlink()
    with pytest.raises(BackupError, match="bootstrap environment"):
        collect(runner.config, docker)


@pytest.mark.parametrize(
    "failure", ["pg_dump", "pg_dumpall", "pg_restore", "cp", "export"]
)
def test_snapshot_failure_resumes_services_without_publishing(backup_setup, failure):
    """Known snapshot errors restore availability but never advertise a usable copy."""
    runner, docker = backup_setup
    docker.fail = failure
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED
    assert operation.backup_id is None
    assert operation.needs_resume is False
    assert not (runner.config.backup.destination / operation.id).exists()
    assert (runner.config.backup.destination / f"{operation.id}.partial").exists()
    assert all(
        item["State"]["Running"]
        for item in docker.containers.values()
        if service_name(item) != "administration"
    )
    assert "never-log-this-secret" not in runner.store.logs(operation.id)
    with pytest.raises(BackupError):
        verify_backup(runner.config, operation.id)
    with pytest.raises(RecoveryRequired):
        runner.start(OperationKind.CHECK, background=False)


def test_corrupt_tar_is_not_marked_complete(backup_setup):
    """An exit-code-zero copy with invalid bytes is still an unsuccessful backup."""
    runner, docker = backup_setup
    docker.corrupt_archive = True
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED
    assert not operation.needs_resume
    assert not (runner.config.backup.destination / operation.id).exists()


def test_not_enough_space_never_stops_services(backup_setup, monkeypatch):
    """Disk admission happens before any stop or data export command."""
    runner, docker = backup_setup
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert not any(
        call[0] in ("stop", "start", "export", "image") for call in docker.calls
    )


def test_space_is_checked_again_after_writers_stop(backup_setup, monkeypatch):
    """Growth during preparation must abort before dumps and restore availability."""
    runner, docker = backup_setup
    readings = iter([SimpleNamespace(free=10**12), SimpleNamespace(free=0)])
    monkeypatch.setattr(shutil, "disk_usage", lambda path: next(readings))
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert operation.backup_id is None
    assert not any(call[0] == "pg_dump" for call in docker.calls)


@pytest.mark.parametrize("failure", ["stop", "timeout"])
def test_uncertain_stop_requires_explicit_resume(backup_setup, failure):
    """A partial/uncertain quiesce is not automatically repeated or acknowledged."""
    runner, docker = backup_setup
    docker.fail = failure
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and operation.needs_resume
    with pytest.raises(StateError, match="Resume"):
        runner.acknowledge(operation.id, runner.config.deployment)
    docker.fail = None
    resumed = backup_module.resume_failed(
        runner, operation.id, runner.config.deployment
    )
    assert resumed.status == Status.FAILED and not resumed.needs_resume
    runner.acknowledge(operation.id, runner.config.deployment)
    assert (
        runner.start(OperationKind.CHECK, background=False).status == Status.SUCCEEDED
    )


def test_resume_failure_keeps_valid_backup_but_not_success_status(backup_setup):
    """A complete copy and successful service restart are separate outcomes."""
    runner, docker = backup_setup
    docker.fail = "ready"
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and operation.needs_resume
    assert operation.backup_id == operation.id
    verify_backup(runner.config, operation.backup_id)
    docker.fail = None
    assert not backup_module.resume_failed(
        runner, operation.id, runner.config.deployment
    ).needs_resume


def test_external_database_sessions_prevent_snapshot(backup_setup):
    """An external writer is detected after local writers stop, before dump creation."""
    runner, docker = backup_setup
    docker.extra_sessions = True
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert not any(call[0] == "pg_dump" for call in docker.calls)


def test_resume_rejects_a_changed_deployment(backup_setup):
    """Recovery must never start replacement containers or target another project."""
    runner, docker = backup_setup
    docker.fail = "stop"
    operation = runner.start(OperationKind.BACKUP, background=False)
    docker.fail = None
    docker.by_service("nginx")["Image"] = "sha256:" + "f" * 64
    with pytest.raises(BackupError, match="identity"):
        backup_module.resume_failed(runner, operation.id, runner.config.deployment)
    with pytest.raises(BackupError, match="confirmation"):
        backup_module.resume_failed(runner, operation.id, "wrong")


@pytest.mark.parametrize(
    "problem",
    [
        "missing_service",
        "compose_files",
        "published_db",
        "wrong_database",
        "external_db",
        "unhealthy",
        "unsafe_mount",
        "recursive_mount",
        "unknown_driver",
    ],
)
def test_inventory_mismatch_fails_before_downtime(backup_setup, problem):
    """Incomplete or unexpected resources cannot silently produce a partial backup."""
    runner, docker = backup_setup
    if problem == "missing_service":
        docker.containers.pop(docker.by_service("nats")["Id"])
    elif problem == "compose_files":
        docker.by_service("nginx")["Config"]["Labels"][
            "com.docker.compose.project.config_files"
        ] = "/wrong.yml"
    elif problem == "published_db":
        docker.by_service("db")["HostConfig"]["PortBindings"] = {"5432/tcp": [{}]}
    elif problem == "wrong_database":
        docker.services["identity"]["environment"]["POSTGRES_DB"] = (
            "unaccounted_database"
        )
    elif problem == "external_db":
        docker.services["identity"]["environment"]["POSTGRES_HOST"] = "remote"
    elif problem == "unhealthy":
        docker.by_service("identity")["State"]["Health"] = {"Status": "unhealthy"}
    elif problem == "unsafe_mount":
        docker.by_service("nginx")["Mounts"][0]["Destination"] = "/"
    elif problem == "recursive_mount":
        docker.by_service("nginx")["Mounts"][0]["Source"] = str(
            runner.config.state_dir.parent
        )
    elif problem == "unknown_driver":
        docker.by_service("nginx")["Mounts"][0]["Driver"] = "remote-plugin"
    operation = runner.start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert not any(call[0] in ("stop", "start") for call in docker.calls)


def test_unconfigured_backup_is_rejected_before_job_creation(runner):
    """A configured real backup is required, unlike reserved future operations."""
    with pytest.raises(ConfigurationError):
        runner.start(OperationKind.BACKUP)
    assert not runner.config.state_dir.exists()


def test_stateful_container_rootfs_cannot_be_omitted(backup_setup):
    """NATS without a volume still requires a cold rootfs snapshot."""
    runner, docker = backup_setup
    config = replace(
        runner.config, backup=replace(runner.config.backup, stateful_services=())
    )
    operation = Runner(config).start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert not any(call[0] == "stop" for call in docker.calls)


def test_backup_cannot_be_written_inside_live_pgdata(backup_setup):
    """Skipping raw PGDATA copying must not bypass destination recursion checks."""
    runner, docker = backup_setup
    pgdata = Path(docker.by_service("db")["Mounts"][0]["Source"])
    config = replace(
        runner.config,
        backup=replace(runner.config.backup, destination=pgdata / "backups"),
    )
    operation = Runner(config).start(OperationKind.BACKUP, background=False)
    assert operation.status == Status.FAILED and not operation.needs_resume
    assert not any(call[0] == "stop" for call in docker.calls)


def test_corrupt_resume_intent_never_starts_a_container(backup_setup):
    """Malformed recovery data must fail before sending mutation commands."""
    runner, docker = backup_setup
    docker.fail = "stop"
    operation = runner.start(OperationKind.BACKUP, background=False)
    path = runner.store.root / "resources" / f"{operation.id}.json"
    resources = json.loads(path.read_text(encoding="utf-8"))
    resources["containers"] = [{"Id": "--bad-option"}]
    path.write_text(json.dumps(resources), encoding="utf-8")
    docker.fail = None
    with pytest.raises(BackupError):
        backup_module.resume_failed(runner, operation.id, runner.config.deployment)
    assert not any(call[0] == "start" for call in docker.calls)


def test_cli_backup_verify_and_resume_contract(backup_setup, monkeypatch, capsys):
    """The CLI exposes integrity status, without claiming a tested restore."""
    runner, docker = backup_setup
    monkeypatch.setattr(
        "telemax_maintenance.cli.Config.load", lambda path: runner.config
    )
    args = ["--config", str(runner.config.path)]
    assert main([*args, "run", "backup"]) == 0
    operation = json.loads(capsys.readouterr().out)
    assert main([*args, "verify-backup", operation["id"]]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "backup_id": operation["id"],
        "integrity_verified": True,
        "restore_tested": False,
    }
    assert "never-log-this-secret" not in capsys.readouterr().out
