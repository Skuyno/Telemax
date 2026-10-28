"""Private, atomic operation records and append-only event journals."""

import json
import os
import tempfile
import time
from pathlib import Path
from uuid import UUID

from telemax_maintenance.config import Config
from telemax_maintenance.errors import ConfigurationError, StateError
from telemax_maintenance.models import Operation, utc_now


def _atomic_json(path: Path, data: dict) -> None:
    """Replace a JSON file only after the complete new contents reach disk."""
    descriptor, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Windows can briefly deny replacement/opening while a status reader
        # or antivirus owns a handle. Retry file IO, never the operation itself.
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Store:
    """Deployment-bound state; all mutations require the deployment lock."""

    def __init__(self, config: Config):
        """Keep state separate from the application checkout and its volumes."""
        self.config = config
        self.root = config.state_dir
        self.operations_dir = self.root / "operations"
        self.lock_path = self.root / "deployment.lock"

    def prepare(self) -> None:
        """Create private directories without silently changing existing modes."""
        for path in (self.root, self.operations_dir):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name != "nt" and path.stat().st_mode & 0o077:
                raise ConfigurationError(f"Directory must have mode 0700: {path}")

    def bind(self) -> None:
        """Bind an empty state directory to one deployment while holding its lock."""
        path = self.root / "deployment.json"
        expected = {
            "schema_version": 1,
            "deployment": self.config.deployment,
            "repo_root": str(self.config.repo_root),
        }
        if path.exists():
            self.verify()
        elif any(self.operations_dir.iterdir()):
            raise StateError("Operation records exist without deployment identity")
        else:
            _atomic_json(path, expected)

    def verify(self) -> None:
        """Check deployment identity without acquiring a lock or modifying state."""
        expected = {
            "schema_version": 1,
            "deployment": self.config.deployment,
            "repo_root": str(self.config.repo_root),
        }
        if self._read_json(self.root / "deployment.json") != expected:
            raise ConfigurationError("State directory belongs to another deployment")

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            for attempt in range(5):
                try:
                    contents = path.read_text(encoding="utf-8")
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
            raw = json.loads(contents)
            if not isinstance(raw, dict):
                raise ValueError
            return raw
        except (OSError, ValueError) as exc:
            raise StateError(f"Cannot read state file: {path.name}") from exc

    def _path(self, operation_id: str, suffix: str = ".json") -> Path:
        if not isinstance(operation_id, str):
            raise StateError("Invalid operation id")
        try:
            normalized = str(UUID(operation_id))
        except ValueError as exc:
            raise StateError("Invalid operation id") from exc
        return self.operations_dir / f"{normalized}{suffix}"

    def get(self, operation_id: str) -> Operation:
        """Load a record without requiring the worker lock."""
        path = self._path(operation_id)
        try:
            operation = Operation.from_dict(self._read_json(path))
        except (KeyError, TypeError, ValueError) as exc:
            raise StateError("Invalid operation record") from exc
        if operation.id != path.stem or operation.deployment != self.config.deployment:
            raise StateError("Operation identity does not match its deployment")
        return operation

    def records(self) -> list[Operation]:
        """List records oldest first; corrupt state blocks further operations."""
        return sorted(
            (self.get(path.stem) for path in self.operations_dir.glob("*.json")),
            key=lambda operation: (operation.created_at, operation.id),
        )

    def save(self, operation: Operation) -> None:
        """Persist a record atomically while the caller holds the lock."""
        _atomic_json(self._path(operation.id), operation.to_dict())

    def event(self, operation: Operation, message: str) -> None:
        """Append a trusted internal message, never an exception's raw contents."""
        path = self._path(operation.id, ".jsonl")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {"at": utc_now(), "stage": operation.stage, "message": message}
                )
                + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())

    def logs(self, operation_id: str) -> str:
        """Read an operation's journal without blocking a running worker."""
        self.get(operation_id)
        try:
            return self._path(operation_id, ".jsonl").read_text(encoding="utf-8")
        except OSError as exc:
            raise StateError("Cannot read operation journal") from exc
