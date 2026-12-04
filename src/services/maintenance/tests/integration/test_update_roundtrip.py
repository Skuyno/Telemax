"""Real disposable updates and DB/file rollback; GitHub metadata is simulated.

The selected commit is still fetched with real git from a local fixture repository.
No published release, installed checkout, existing project or production volume is
modified. Only randomly named fixtures with their own loopback port are selected.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from telemax_maintenance import releases
from telemax_maintenance import update as updater
from telemax_maintenance.config import Config
from telemax_maintenance.docker import Docker
from telemax_maintenance.errors import MaintenanceError, StateError
from telemax_maintenance.ingress import Ingress
from telemax_maintenance.inventory import collect
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.runner import Runner
from telemax_maintenance.runtime import installed

pytestmark = pytest.mark.skipif(
    os.environ.get("TELEMAX_DOCKER_TESTS") != "1" or sys.platform != "linux",
    reason="opt-in Linux Docker update integration",
)


def run(*args, **kwargs):
    """Run a bounded fixture command, with errors limited to dummy test data."""
    result = subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, **kwargs
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def compose(project, path, *args):
    """Select the exact generated source or installed Compose file."""
    return run(
        "docker", "compose", "--project-name", project, "--file", str(path), *args
    )


def container(project, service):
    """Resolve fixture ids by exact project and service labels."""
    ids = (
        run(
            "docker",
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        )
        .decode()
        .split()
    )
    assert len(ids) == 1
    return ids[0]


def write(path, value):
    """Create fixture source files without touching the working repository."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


@pytest.mark.parametrize(
    "scenario", ["success", "migration_failure", "after_open_failure", "accept_current"]
)
def test_managed_update_and_recovery(scenario, monkeypatch):
    """Assert maintenance gating, immutable images and full data rollback."""
    base = Path(os.environ["TELEMAX_TEST_ROOT"]).resolve()
    assert base.is_dir() and base != Path("/") and os.geteuid() == 0
    root = base / ("update-" + uuid4().hex)
    root.mkdir(mode=0o700)
    repo = root / "repo"
    project = "tmupdate-" + uuid4().hex
    port = 49152 + int(uuid4().hex[:4], 16) % 10000
    path = repo / "deploy/docker-compose.yml"
    write(repo / "VERSION", "0.1.0\n")
    write(
        repo / "app/Dockerfile",
        "FROM postgres:17-alpine\nRUN apk add --no-cache busybox-extras\n"
        "COPY start.sh /start.sh\nCOPY index.html /www/index.html\n"
        'ENTRYPOINT []\nCMD ["sh", "/start.sh"]\n',
    )
    old_script = (
        "set -e\npsql -h db -U postgres -d telemax_fixture -v ON_ERROR_STOP=1 -c "
        '"CREATE TABLE IF NOT EXISTS messages(id integer PRIMARY KEY, body text); '
        "INSERT INTO messages VALUES (1, 'old') ON CONFLICT DO NOTHING;\"\n"
        "exec httpd -f -p 8000 -h /www\n"
    )
    write(repo / "app/start.sh", old_script)
    write(repo / "app/index.html", "old-version\n")
    write(
        repo / "nginx/Dockerfile",
        "FROM nginx:alpine\nCOPY default.conf /etc/nginx/conf.d/default.conf\n",
    )
    write(
        repo / "nginx/default.conf",
        "server { listen 80; resolver 127.0.0.11 valid=1s; location / { "
        "set $up app:8000; proxy_pass http://$up; } }\n",
    )
    for directory in ("pg", "files", "app-empty", "store-empty"):
        (root / directory).mkdir()
    (root / "files/probe").write_text("old-file")

    def volumes(source, target):
        return {"type": "bind", "source": str(root / source), "target": target}

    services = {
        "db": {
            "image": "postgres:17-alpine",
            "environment": {
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD": "fixture-only",
                "POSTGRES_DB": "telemax_fixture",
            },
            "volumes": [volumes("pg", "/var/lib/postgresql/data")],
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                "interval": "1s",
                "retries": 60,
            },
        },
        "store": {
            "image": "postgres:17-alpine",
            "entrypoint": ["sh", "-c"],
            "command": ["exec sleep 86400"],
            "volumes": [
                volumes("files", "/data"),
                volumes("store-empty", "/var/lib/postgresql/data"),
            ],
        },
        "app": {
            "build": {"context": "../app"},
            "env_file": ["../service.env"],
            "image": f"{project}/app:old",
            "environment": {
                "POSTGRES_DB": "telemax_fixture",
                "POSTGRES_HOST": "db",
                "PGPASSWORD": "fixture-only",
            },
            "volumes": [
                volumes("files", "/data"),
                volumes("app-empty", "/var/lib/postgresql/data"),
            ],
            "depends_on": {"db": {"condition": "service_healthy"}},
            "healthcheck": {
                "test": ["CMD", "wget", "-qO-", "http://127.0.0.1:8000/"],
                "interval": "1s",
                "retries": 10,
            },
        },
        "nginx": {
            "build": {"context": "../nginx"},
            "image": f"{project}/nginx:old",
            "depends_on": {"app": {"condition": "service_healthy"}},
            "ports": [
                {
                    "target": 80,
                    "published": str(port),
                    "host_ip": "127.0.0.1",
                    "protocol": "tcp",
                }
            ],
        },
    }
    write(path, json.dumps({"services": services}))
    write(repo / "service.env", "DEPLOYMENT_ONLY=operator-value\n")
    config_path = root / "maintenance.toml"
    write(
        config_path,
        "\n".join(
            [
                f'deployment = "{project}"',
                f'repo_root = "{repo}"',
                f'state_dir = "{root / "state"}"',
                "[backup]",
                f'destination = "{root / "backups"}"',
                'compose_files = ["deploy/docker-compose.yml"]',
                'databases = ["telemax_fixture"]',
                'stateful_services = ["store"]',
                "minimum_free_bytes = 1048576",
                "stop_timeout_seconds = 2",
                "start_timeout_seconds = 15",
                "[update]",
                'infrastructure = ["db", "store"]',
                "minimum_free_bytes = 1048576",
                "[update.probes.app]",
                'tool = "wget"',
                "port = 8000",
                'path = "/"',
                "[update.probes.nginx]",
                'tool = "wget"',
                "port = 80",
                'path = "/"',
            ]
        ),
    )
    runner = Runner(Config.load(config_path))
    docker = Docker(runner.config)
    operation = None
    operation_ids = []
    proxy_names = []
    try:
        compose(project, path, "build")
        compose(project, path, "up", "--detach", "--wait", "--wait-timeout", "90")
        pgid = container(project, "db")
        pg = docker.inspect([pgid])[0]
        assert (
            run(
                "docker",
                "exec",
                container(project, "nginx"),
                "wget",
                "-qO-",
                "http://127.0.0.1/",
            ).strip()
            == b"old-version"
        )
        candidate = root / "candidate"
        shutil.copytree(repo, candidate)
        (candidate / "service.env").unlink()  # Host secrets are never in a release.
        write(candidate / "VERSION", "0.2.0\n")
        migration = (
            "set -e\npsql -h db -U postgres -d telemax_fixture -v ON_ERROR_STOP=1 -c "
            '"ALTER TABLE messages ADD COLUMN IF NOT EXISTS '
            "revision integer DEFAULT 2; "
            "UPDATE messages SET body='new' WHERE id=1;\"\n"
            "echo new-file > /data/probe\n"
        )
        migration += (
            "exit 7\n"
            if scenario == "migration_failure"
            else "exec httpd -f -p 8000 -h /www\n"
        )
        write(candidate / "app/start.sh", migration)
        write(candidate / "app/index.html", "new-version\n")
        run("git", "init", str(candidate))
        run("git", "-C", str(candidate), "add", ".")
        run(
            "git",
            "-C",
            str(candidate),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "fixture release",
        )
        sha = run("git", "-C", str(candidate), "rev-parse", "HEAD").decode().strip()
        monkeypatch.setattr(
            releases,
            "resolve",
            lambda *args: {"id": 99, "commit": sha, "version": "0.2.0"},
        )
        real_call = Docker.call

        def local_fetch(self, args, **kwargs):
            if kwargs.get("executable") == "git" and "fetch" in args:
                args = [
                    str(candidate)
                    if value == "https://github.com/Skuyno/Telemax.git"
                    else value
                    for value in args
                ]
            return real_call(self, args, **kwargs)

        monkeypatch.setattr(Docker, "call", local_fetch)
        real_start = Ingress.start

        def maintenance_checked(self):
            real_start(self)
            proxy_names.append(self.name)
            response = subprocess.run(
                [
                    "docker",
                    "exec",
                    self.name,
                    "wget",
                    "--spider",
                    "-S",
                    "http://127.0.0.1/",
                ],
                capture_output=True,
                timeout=15,
            )
            assert b"503" in response.stderr
            assert docker.inspect([self.name])[0]["HostConfig"]["PortBindings"][
                "80/tcp"
            ][0]["HostPort"] == str(port)

        monkeypatch.setattr(Ingress, "start", maintenance_checked)
        real_select = updater._select
        if scenario in ("after_open_failure", "accept_current"):

            def fail_marker(*args):
                raise MaintenanceError(
                    "Simulate a failure after public nginx was started"
                )

            monkeypatch.setattr(updater, "_select", fail_marker)
        operation = runner.start(
            OperationKind.UPDATE,
            release_id=99,
            expected_commit=sha,
            confirmation=project,
            background=False,
        )
        operation_ids.append(operation.id)
        assert proxy_names, runner.store.logs(operation.id)
        if scenario in ("after_open_failure", "accept_current"):
            assert operation.status == Status.FAILED and operation.needs_repair
            assert operation.writes_reopened and not operation.rolled_back
            with pytest.raises(StateError, match="allow-data-loss"):
                updater.repair(runner, operation.id, project)
            assert (root / "files/probe").read_text().strip() == "new-file"
            monkeypatch.setattr(updater, "_select", real_select)
            operation = updater.repair(
                runner,
                operation.id,
                project,
                allow_data_loss=scenario == "after_open_failure",
                keep_current=scenario == "accept_current",
            )
        if scenario in ("success", "accept_current"):
            expected_status = (
                Status.SUCCEEDED if scenario == "success" else Status.FAILED
            )
            assert operation.status == expected_status, runner.store.logs(operation.id)
            assert not operation.needs_repair and not operation.rolled_back
            assert installed(runner.config)["commit"] == sha
            expected_body, expected_file, expected_http = (
                b"new",
                "new-file",
                b"new-version",
            )
        else:
            assert operation.status == Status.FAILED and operation.rolled_back, (
                runner.store.logs(operation.id)
            )
            assert not operation.needs_repair
            expected_body, expected_file, expected_http = (
                b"old",
                "old-file",
                b"old-version",
            )
        assert container(project, "db") == pgid
        assert (
            docker.postgres(
                pg,
                [
                    "psql",
                    "--no-psqlrc",
                    "--dbname=telemax_fixture",
                    "-At",
                    "--command=SELECT body FROM messages WHERE id=1",
                ],
            ).strip()
            == expected_body
        )
        assert (root / "files/probe").read_text().strip() == expected_file
        assert (
            run(
                "docker",
                "exec",
                container(project, "nginx"),
                "wget",
                "-qO-",
                "http://127.0.0.1/",
            ).strip()
            == expected_http
        )
        next_inventory = collect(runner.config, docker)
        assert repo / "service.env" in next_inventory.config_files
        if scenario == "success":
            write(candidate / "VERSION", "0.3.0\n")
            run("git", "-C", str(candidate), "add", "VERSION")
            run(
                "git",
                "-C",
                str(candidate),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "second fixture release",
            )
            next_sha = (
                run("git", "-C", str(candidate), "rev-parse", "HEAD").decode().strip()
            )
            monkeypatch.setattr(
                releases,
                "resolve",
                lambda *args: {"id": 100, "commit": next_sha, "version": "0.3.0"},
            )
            operation = runner.start(
                OperationKind.UPDATE,
                release_id=100,
                expected_commit=next_sha,
                confirmation=project,
                background=False,
            )
            operation_ids.append(operation.id)
            assert operation.status == Status.SUCCEEDED, runner.store.logs(operation.id)
            assert installed(runner.config)["commit"] == next_sha
            assert container(project, "db") == pgid
            assert repo / "service.env" in collect(runner.config, docker).config_files
    finally:
        for name in set(proxy_names):
            ids = (
                run("docker", "ps", "--all", "--quiet", "--filter", f"name=^/{name}$")
                .decode()
                .split()
            )
            if ids:
                run("docker", "rm", "--force", *ids)
        active = installed(runner.config)
        compose(
            project, active["compose_file"] if active else path, "down", "--volumes"
        )
        # Keep no old/candidate/snapshot fixture tags or data between parametrizations.
        for operation_id in operation_ids:
            suffix = operation_id.replace("-", "")
            for pattern in (
                f"{project}/*",
                f"telemax-release/{suffix}-*",
                f"telemax-before/{suffix}-*",
                f"telemax-rollback/{suffix}-*",
            ):
                tags = (
                    run(
                        "docker",
                        "image",
                        "ls",
                        "--format",
                        "{{.Repository}}:{{.Tag}}",
                        "--filter",
                        f"reference={pattern}",
                    )
                    .decode()
                    .split()
                )
                if tags:
                    run("docker", "image", "rm", *tags)
        shutil.rmtree(root)
