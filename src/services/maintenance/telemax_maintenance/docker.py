"""Fixed Docker/du calls with streamed artifacts and no secret output in logs."""

import json
import os
import subprocess
import time
from pathlib import PurePosixPath
from typing import BinaryIO

from telemax_maintenance.config import Config
from telemax_maintenance.errors import BackupError, CommandTimeout


class Docker:
    """Fixed-argv Linux daemon adapter shared by backup and deployment handlers."""

    def __init__(self, config: Config, lock_fd: int | None = None):
        """Use only the trusted config and optionally inherit the operation lock."""
        if os.name != "posix" or config.backup is None:
            raise BackupError("Backup requires Linux and a backup configuration")
        self.config = config
        self.settings = config.backup
        self.lock_fd = lock_fd

    def call(
        self,
        args: list[str],
        *,
        output: BinaryIO | None = None,
        input_file: BinaryIO | None = None,
        executable: str = "docker",
    ) -> bytes:
        """Execute an argv list, suppressing potentially sensitive stderr on failure."""
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("COMPOSE_")
        }
        if executable == "git":
            environment["GIT_TERMINAL_PROMPT"] = "0"
        options = {"pass_fds": (self.lock_fd,)} if self.lock_fd is not None else {}
        try:
            result = subprocess.run(
                [executable, *args],
                cwd=self.config.repo_root,
                stdin=input_file if input_file is not None else subprocess.DEVNULL,
                stdout=output if output is not None else subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                shell=False,
                timeout=self.settings.command_timeout_seconds,
                check=False,
                **options,
            )
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeout("Command timed out; inspect before resuming") from exc
        except OSError as exc:
            raise BackupError("Required local command could not be started") from exc
        if result.returncode:
            raise BackupError("Local command failed; raw output was not logged")
        return result.stdout if output is None else b""

    def json(self, args: list[str]):
        """Decode command metadata in memory; it can contain application secrets."""
        try:
            return json.loads(self.call(args))
        except (ValueError, UnicodeError) as exc:
            raise BackupError("Invalid Docker metadata") from exc

    def local_daemon(self) -> None:
        """Reject remote daemons: bind-mount source sizing uses local host paths."""
        # Docker gives DOCKER_CONTEXT precedence over DOCKER_HOST. Inspect the
        # selected context rather than accepting a shadowed local host variable.
        host = (
            os.environ.get("DOCKER_HOST")
            if not os.environ.get("DOCKER_CONTEXT")
            else None
        ) or self.json(
            [
                "context",
                "inspect",
                "--format",
                "{{json .Endpoints.docker.Host}}",
            ]
        )
        if not isinstance(host, str) or not host.startswith("unix://"):
            raise BackupError("Backup supports only a local Unix Docker socket")
        if self.json(["info", "--format", "{{json .OSType}} "]) != "linux":
            raise BackupError("A Linux Docker daemon is required")

    def compose(self, *args: str, bootstrap=False):
        """Render the exact explicitly configured Compose files and project."""
        command = [
            "compose",
            "--project-name",
            self.config.deployment,
            "--project-directory",
            str(self.config.repo_root / "deploy"),
        ]
        env_file = self.config.repo_root / "deploy" / ".env"
        if env_file.is_file():
            command += ["--env-file", str(env_file)]
        for path in self.settings.compose_files if bootstrap else self.compose_files:
            command += ["--file", str(path)]
        return self.json([*command, "config", "--format", "json", *args])

    @property
    def compose_files(self):
        """Follow the installed runtime plan after the first managed deployment."""
        from telemax_maintenance.runtime import installed

        current = installed(self.config)
        return (current["compose_file"],) if current else self.settings.compose_files

    def expected_compose_files(self, service):
        """Infrastructure containers retain their original identity across updates."""
        from telemax_maintenance.runtime import installed

        current = installed(self.config)
        return (
            current.get("container_files", {}).get(service, self.compose_files)
            if current
            else self.compose_files
        )

    def inspect(self, ids: list[str], *, sizes: bool = False) -> list[dict]:
        """Read immutable IDs and current state rather than guessing container names."""
        return self.json(["container", "inspect", *(["--size"] if sizes else []), *ids])

    def host_size(self, source: str) -> int:
        """Estimate uncompressed archive bytes, including sparse file logical sizes."""
        try:
            size = int(self.call(["-sb", "--", source], executable="du").split()[0])
            if size < 0:
                raise ValueError
            return size
        except (ValueError, IndexError) as exc:
            raise BackupError("Could not size a storage source") from exc

    def postgres(self, container: dict, arguments: list[str], **kwargs) -> bytes:
        """Call a PostgreSQL client over its local socket without password argv."""
        environment = dict(
            item.split("=", 1) for item in container["Config"]["Env"] if "=" in item
        )
        username = environment.get("POSTGRES_USER", "postgres")
        if not username or "\0" in username:
            raise BackupError("Invalid PostgreSQL owner")
        return self.call(
            [
                "exec",
                *(["--interactive"] if kwargs.get("input_file") else []),
                container["Id"],
                arguments[0],
                f"--username={username}",
                "--no-password",
                "--host=/var/run/postgresql",
                *arguments[1:],
            ],
            **kwargs,
        )

    def database_sizes(self, container: dict) -> dict[str, int]:
        """Inspect database names and sizes without interpolating SQL identifiers."""
        data = self.postgres(
            container,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=postgres",
                "--tuples-only",
                "--no-align",
                "--command=SELECT coalesce("
                "json_object_agg(datname, pg_database_size(oid)), "
                "'{}'::json) FROM pg_database WHERE NOT datistemplate",
            ],
        )
        try:
            result = json.loads(data)
            if not isinstance(result, dict) or not all(
                isinstance(key, str) and type(size) is int and size >= 0
                for key, size in result.items()
            ):
                raise ValueError
            return result
        except (ValueError, UnicodeError) as exc:
            raise BackupError("Cannot inspect PostgreSQL databases") from exc

    def require_no_external_sessions(self, container: dict) -> None:
        """Fail closed if clients remain after all project writers have stopped."""
        result = self.postgres(
            container,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=postgres",
                "--tuples-only",
                "--no-align",
                "--command=SELECT count(*) FROM pg_stat_activity "
                "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()",
            ],
        )
        if result.strip() != b"0":
            raise BackupError("PostgreSQL still has external client sessions")

    def postgres_config_files(self, container: dict) -> list[str]:
        """Discover server config and included authentication/configuration files."""
        result = self.postgres(
            container,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=postgres",
                "--tuples-only",
                "--no-align",
                "--command=SELECT coalesce(json_agg(path), '[]'::json) FROM ("
                "SELECT sourcefile AS path FROM pg_file_settings "
                "UNION SELECT file_name FROM pg_hba_file_rules "
                "UNION SELECT file_name FROM pg_ident_file_mappings "
                "UNION SELECT current_setting('config_file') "
                "UNION SELECT current_setting('hba_file') "
                "UNION SELECT current_setting('ident_file')) files "
                "WHERE path IS NOT NULL",
            ],
        )
        try:
            paths = json.loads(result)
            if (
                not isinstance(paths, list)
                or not paths
                or not all(
                    isinstance(path, str)
                    and PurePosixPath(path).is_absolute()
                    and ".." not in PurePosixPath(path).parts
                    and "\0" not in path
                    for path in paths
                )
            ):
                raise ValueError
            return sorted(set(paths))
        except (ValueError, UnicodeError) as exc:
            raise BackupError("Cannot inspect PostgreSQL configuration files") from exc

    def wait_ready(self, container_id: str) -> None:
        """Wait for running/healthy without ever recreating a container."""
        deadline = time.monotonic() + self.settings.start_timeout_seconds
        while time.monotonic() < deadline:
            state = self.inspect([container_id])[0]["State"]
            if state.get("Running") and state.get("Health", {}).get("Status") in (
                None,
                "healthy",
            ):
                return
            if state.get("Dead") or state.get("Restarting"):
                break
            time.sleep(0.25)
        raise BackupError("A service did not become running/healthy")

    def wait_postgres_ready(self, container: dict) -> None:
        """Exclude initdb's temporary socket-only server before restoring SQL."""
        environment = dict(
            item.split("=", 1) for item in container["Config"]["Env"] if "=" in item
        )
        username = environment.get("POSTGRES_USER", "postgres")
        port = environment.get("PGPORT") or "5432"
        if (
            not username
            or "\0" in username
            or not port.isascii()
            or not port.isdecimal()
            or not 1 <= int(port) <= 65535
        ):
            raise BackupError("Invalid PostgreSQL readiness configuration")
        deadline = time.monotonic() + self.settings.start_timeout_seconds
        self.wait_ready(container["Id"])
        while time.monotonic() < deadline:
            try:
                self.call(
                    [
                        "exec",
                        container["Id"],
                        "pg_isready",
                        "--host=127.0.0.1",
                        f"--port={port}",
                        f"--username={username}",
                        "--dbname=postgres",
                        "--timeout=1",
                    ]
                )
                return
            except CommandTimeout:
                raise
            except BackupError:
                time.sleep(0.25)
        raise BackupError("PostgreSQL initialization did not complete")
