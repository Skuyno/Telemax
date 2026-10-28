"""Persistent operation records shared by the CLI and future API integration."""

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID


def utc_now() -> str:
    """Return a timezone-aware UTC timestamp for the journal."""
    return datetime.now(timezone.utc).isoformat()


class OperationKind(str, Enum):
    """Fixed operation names; reserved names are not executable placeholders."""

    CHECK = "check"
    BACKUP = "backup"
    RESTORE = "restore"
    UPDATE = "update"


class Status(str, Enum):
    """Durable operation states; failures are never automatically retried."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass
class Operation:
    """One operation, including its stage, worker and recovery acknowledgement."""

    id: str
    kind: OperationKind
    deployment: str
    status: Status
    stage: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    worker_pid: int | None = None
    error: str | None = None
    acknowledged_at: str | None = None
    backup_id: str | None = None
    needs_resume: bool = False
    restore_project: str | None = None
    needs_cleanup: bool = False

    @property
    def recovery_required(self) -> bool:
        """Keep unsuccessful work blocked until a trusted operator reviews it."""
        return (
            self.status in (Status.FAILED, Status.INTERRUPTED)
            and self.acknowledged_at is None
        )

    def to_dict(self) -> dict:
        """Serialize the record and include its derived recovery flag."""
        return {**asdict(self), "recovery_required": self.recovery_required}

    @classmethod
    def from_dict(cls, raw: dict) -> "Operation":
        """Validate record identity and enums when loading from disk."""
        raw = dict(raw)
        raw.pop("recovery_required", None)
        for name in ("id", "deployment", "stage", "created_at"):
            if not isinstance(raw[name], str) or not raw[name]:
                raise ValueError("Invalid required field")
        for name in ("created_at", "started_at", "finished_at", "acknowledged_at"):
            value = raw.get(name)
            if value is not None and (
                not isinstance(value, str)
                or datetime.fromisoformat(value).tzinfo is None
            ):
                raise ValueError("Invalid timestamp")
        pid = raw.get("worker_pid")
        if pid is not None and (type(pid) is not int or pid <= 0):
            raise ValueError("Invalid worker pid")
        if raw.get("error") is not None and not isinstance(raw["error"], str):
            raise ValueError("Invalid error field")
        if type(raw.get("needs_resume", False)) is not bool:
            raise ValueError("Invalid resume flag")
        if type(raw.get("needs_cleanup", False)) is not bool:
            raise ValueError("Invalid cleanup flag")
        project = raw.get("restore_project")
        if project is not None:
            if not isinstance(project, str) or not re.fullmatch(
                r"tmrestore-[0-9a-f]{32}", project
            ):
                raise ValueError("Invalid restore project")
        if raw.get("backup_id") is not None:
            if not isinstance(raw["backup_id"], str):
                raise ValueError("Invalid backup id")
            raw["backup_id"] = str(UUID(raw["backup_id"]))
        raw["id"] = str(UUID(raw["id"]))
        raw["kind"] = OperationKind(raw["kind"])
        raw["status"] = Status(raw["status"])
        return cls(**raw)
