"""Execute a fixed handler under the deployment lock, never shell input."""

import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from telemax_maintenance.backup import backup
from telemax_maintenance.config import Config
from telemax_maintenance.errors import (
    ConfigurationError,
    OperationBusy,
    RecoveryRequired,
    StateError,
    UnsupportedOperation,
)
from telemax_maintenance.locking import deployment_lock
from telemax_maintenance.models import Operation, OperationKind, Status, utc_now
from telemax_maintenance.restore import restore, validate_request
from telemax_maintenance.store import Store
from telemax_maintenance.update import update


@dataclass
class Context:
    """A handler's journal and stage checkpoint; the runner owns its lock."""

    store: Store
    operation: Operation
    lock_fd: int | None = None

    def checkpoint(self, stage: str, message: str) -> None:
        """Persist a named stage before recording its trusted internal message."""
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", stage):
            raise ValueError("Invalid stage name")
        self.operation.stage = stage
        self.store.save(self.operation)
        self.store.event(self.operation, message)


def check(context: Context) -> None:
    """Check runner configuration and storage, not application health or Docker."""
    context.checkpoint("checking", "Checking runner configuration and state storage")
    version_path = context.store.config.repo_root / "VERSION"
    if (
        not version_path.is_file()
        or not version_path.read_text(encoding="utf-8").strip()
    ):
        raise ConfigurationError("Repository VERSION is missing or empty")
    context.store.event(context.operation, "Runner check passed; Docker was not called")


# Only internal Python code can register handlers. Reserved operations do not
# create jobs until their real implementations and tests have been added.
HANDLERS = {
    OperationKind.CHECK: check,
    OperationKind.BACKUP: backup,
    OperationKind.RESTORE: restore,
    OperationKind.UPDATE: update,
}


class Runner:
    """One operation per deployment, usable by CLI and future trusted callers."""

    def __init__(self, config: Config):
        """Bind the runner to an explicit operator-owned configuration."""
        self.config = config
        self.store = Store(config)

    def _new(self, kind: OperationKind) -> Operation:
        records = self.store.records()
        if any(op.status in (Status.QUEUED, Status.RUNNING) for op in records):
            raise OperationBusy("An operation is queued/running; inspect or recover it")
        if any(op.recovery_required for op in records):
            raise RecoveryRequired(
                "Review and acknowledge unsuccessful operations first"
            )
        operation = Operation(
            str(uuid4()),
            kind,
            self.config.deployment,
            Status.QUEUED,
            "queued",
            utc_now(),
        )
        self.store.save(operation)
        self.store.event(operation, "Operation accepted")
        return operation

    def start(
        self,
        kind: OperationKind,
        *,
        background: bool = True,
        backup_id: str | None = None,
        confirmation: str | None = None,
        release_id: int | None = None,
        expected_commit: str | None = None,
    ) -> Operation:
        """Start a supported operation, detached by default, with no automatic retry."""
        if kind not in HANDLERS:
            raise UnsupportedOperation(
                f"Operation '{kind.value}' is not implemented yet"
            )
        if kind == OperationKind.BACKUP and self.config.backup is None:
            raise ConfigurationError(
                "Configure the backup section before running backup"
            )
        release = None
        if kind == OperationKind.UPDATE:
            from telemax_maintenance.releases import resolve, version_tuple
            from telemax_maintenance.runtime import installed

            if (
                self.config.update is None
                or confirmation != self.config.deployment
                or type(release_id) is not int
                or release_id <= 0
                or backup_id is not None
            ):
                raise ConfigurationError(
                    "Update requires policy, release id and deployment confirmation"
                )
            release = resolve(self.config, release_id)
            if (
                not release
                or expected_commit is not None
                and release["commit"] != expected_commit
            ):
                raise ConfigurationError(
                    "Selected release changed; check releases again"
                )
            current = installed(self.config)
            if (
                current
                and current.get("version")
                and version_tuple(release["version"])
                <= version_tuple(current["version"])
            ):
                raise ConfigurationError("Only a newer release can be installed")
        elif release_id is not None or expected_commit is not None:
            raise ConfigurationError("Release options are only valid for update")
        if kind == OperationKind.RESTORE:
            backup_id = validate_request(self.config, backup_id, confirmation)
        elif kind != OperationKind.UPDATE and (
            backup_id is not None or confirmation is not None
        ):
            raise ConfigurationError("Restore options are only valid for restore")
        self.store.prepare()
        with deployment_lock(self.store.lock_path) as lock_fd:
            self.store.bind()
            if release:
                current = installed(self.config)
                if (
                    current
                    and current.get("version")
                    and version_tuple(release["version"])
                    <= version_tuple(current["version"])
                ):
                    raise ConfigurationError(
                        "A newer release was installed while checking updates"
                    )
            operation = self._new(kind)
            if release:
                operation.release_id = release["id"]
                operation.commit_sha = release["commit"]
                operation.release_version = release["version"]
                self.store.save(operation)
            if kind == OperationKind.RESTORE:
                operation.backup_id = backup_id
                operation.restore_project = "tmrestore-" + operation.id.replace("-", "")
                self.store.save(operation)
            if not background:
                return self._execute(operation, lock_fd)
            try:
                process = self._spawn(operation.id)
            except OSError:
                self._finish(operation, Status.FAILED, "Cannot start worker process")
            else:
                # Reap children in long-lived future callers too. A Windows
                # venv launcher may have a different pid from the real worker;
                # only the worker itself records its actual pid when starting.
                threading.Thread(target=process.wait, daemon=True).start()
            return operation

    def _spawn(self, operation_id: str) -> subprocess.Popen:
        options = (
            {
                "creationflags": subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP
            }
            if os.name == "nt"
            else {"start_new_session": True}
        )
        # No shell, application environment dump, browser socket, or inherited
        # terminal descriptors. Diagnostics stay in the private state directory.
        descriptor = os.open(
            self.store.root / "worker.log",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        with os.fdopen(descriptor, "a", encoding="utf-8") as output:
            return subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "telemax_maintenance.worker",
                    "--config",
                    str(self.config.path),
                    "--operation-id",
                    operation_id,
                ],
                cwd=Path(__file__).resolve().parent.parent,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                close_fds=True,
                **options,
            )

    def execute_queued(self, operation_id: str) -> Operation:
        """Execute exactly the newly queued job; never resume a running/old job."""
        self.store.prepare()
        # A freshly spawned worker waits for its submitting parent to release
        # the lock. Status transitions under this lock prevent duplicate runs;
        # neither stale nor reused process ids are used as proof of ownership.
        with deployment_lock(self.store.lock_path, blocking=True) as lock_fd:
            self.store.bind()
            operation = self.store.get(operation_id)
            if operation.status != Status.QUEUED:
                raise StateError("Only a queued operation may start; no replay allowed")
            if operation.kind not in HANDLERS:
                raise UnsupportedOperation("Operation has no implementation")
            return self._execute(operation, lock_fd)

    def _execute(self, operation: Operation, lock_fd: int | None = None) -> Operation:
        operation.status = Status.RUNNING
        operation.stage = "starting"
        operation.worker_pid = os.getpid()
        operation.started_at = utc_now()
        self.store.save(operation)
        self.store.event(operation, "Worker started")
        try:
            HANDLERS[operation.kind](Context(self.store, operation, lock_fd))
        except (KeyboardInterrupt, SystemExit):
            self._finish(operation, Status.INTERRUPTED, "Worker was interrupted")
        except Exception as exc:
            # Exception messages may contain secrets or subprocess parameters.
            self._finish(
                operation, Status.FAILED, f"{type(exc).__name__}: operation failed"
            )
        else:
            self._finish(operation, Status.SUCCEEDED)
        return operation

    def _finish(
        self, operation: Operation, status: Status, error: str | None = None
    ) -> None:
        if status == Status.SUCCEEDED and (
            operation.needs_resume or operation.needs_cleanup or operation.needs_repair
        ):
            status, error = Status.FAILED, "Services require operator recovery"
        operation.status = status
        operation.stage = status.value
        operation.finished_at = utc_now()
        operation.error = error
        self.store.save(operation)
        self.store.event(operation, error or "Operation succeeded")

    def recover(self) -> list[Operation]:
        """Mark abandoned work interrupted, without resuming or acknowledging it."""
        self.store.prepare()
        with deployment_lock(self.store.lock_path):
            self.store.bind()
            interrupted = []
            for operation in self.store.records():
                if operation.status in (Status.QUEUED, Status.RUNNING):
                    self._finish(
                        operation, Status.INTERRUPTED, "Operator marked abandoned work"
                    )
                    interrupted.append(operation)
            return interrupted

    def acknowledge(self, operation_id: str, confirmation: str) -> Operation:
        """Release the safety gate after manual inspection, without claiming success."""
        if confirmation != self.config.deployment:
            raise ConfigurationError("Deployment confirmation does not match")
        self.store.prepare()
        with deployment_lock(self.store.lock_path):
            self.store.bind()
            operation = self.store.get(operation_id)
            if not operation.recovery_required:
                raise StateError("Operation does not need acknowledgement")
            if operation.needs_repair:
                raise StateError("Repair the update before acknowledgement")
            if operation.needs_resume:
                raise StateError("Resume the recorded services before acknowledgement")
            if operation.needs_cleanup:
                raise StateError("Stop the restore project before acknowledgement")
            operation.acknowledged_at = utc_now()
            self.store.save(operation)
            self.store.event(operation, "Operator acknowledged unsuccessful work")
            return operation
