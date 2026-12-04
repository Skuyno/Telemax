"""A healthy initdb server must not release restoration before final startup."""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
from telemax_maintenance.config import BackupConfig, Config
from telemax_maintenance.docker import Docker

pytestmark = pytest.mark.skipif(
    os.environ.get("TELEMAX_DOCKER_TESTS") != "1" or sys.platform != "linux",
    reason="opt-in isolated Linux PostgreSQL startup verification",
)


def command(*args):
    """Use exact fixture names and dummy credentials only."""
    result = subprocess.run(args, capture_output=True, timeout=90)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def test_postgres_initialization_must_finish_before_restore():
    """Pause initdb while pg_isready over the Unix socket already reports ready."""
    base = Path(os.environ["TELEMAX_TEST_ROOT"]).resolve()
    assert base.is_dir() and base != Path("/") and os.geteuid() == 0
    name = "tmpgready-" + uuid4().hex
    root = base / name
    root.mkdir(mode=0o700)
    gate = root / "gate"
    gate.mkdir(mode=0o777)
    gate.chmod(0o777)  # Only this container's postgres user needs to write here.
    script = root / "hold.sh"
    script.write_text(
        "#!/bin/sh\nset -e\ntouch /fixture/initializing\n"
        "while [ ! -f /fixture/continue ]; do sleep 0.1; done\n"
    )
    script.chmod(0o755)
    docker = Docker(
        Config(
            root / "config.toml",
            name,
            root,
            root / "state",
            BackupConfig(root / "backups", (), ("unused",), start_timeout_seconds=45),
        )
    )
    completed = threading.Event()
    errors = []
    worker = None
    try:
        command(
            "docker",
            "run",
            "--detach",
            "--pull",
            "missing",
            "--name",
            name,
            "--env",
            "POSTGRES_PASSWORD=fixture-only",
            "--tmpfs",
            "/var/lib/postgresql/data:rw",
            "--mount",
            f"type=bind,src={gate},dst=/fixture",
            "--mount",
            f"type=bind,src={script},dst=/docker-entrypoint-initdb.d/hold.sh,readonly",
            "--health-cmd",
            "pg_isready -U postgres",
            "--health-interval",
            "1s",
            "postgres:17-alpine",
        )
        docker.wait_ready(name)
        deadline = time.monotonic() + 30
        while not (gate / "initializing").is_file() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (gate / "initializing").is_file()
        temporary = subprocess.run(
            ["docker", "exec", name, "pg_isready", "--host=127.0.0.1", "--timeout=1"],
            capture_output=True,
            timeout=10,
        )
        assert temporary.returncode != 0  # Healthy, but only the temp socket exists.
        container = docker.inspect([name])[0]

        def wait():
            try:
                docker.wait_postgres_ready(container)
            except Exception as error:
                errors.append(error)
            finally:
                completed.set()

        worker = threading.Thread(target=wait, daemon=True)
        worker.start()
        assert not completed.wait(0.75), "Readiness accepted initdb's temporary server"
        (gate / "continue").touch()
        assert completed.wait(35), "Final PostgreSQL server did not become ready"
        assert not errors
        command("docker", "exec", name, "pg_isready", "--host=127.0.0.1")
    finally:
        (gate / "continue").touch()
        if worker:
            worker.join(timeout=45)
        ids = (
            command("docker", "ps", "--all", "--quiet", "--filter", f"name=^/{name}$")
            .decode()
            .split()
        )
        if ids:
            command("docker", "rm", "--force", *ids)
        shutil.rmtree(root)
