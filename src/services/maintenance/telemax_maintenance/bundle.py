"""Private backup bundles, structural checks and checksums; never extract archives."""

import hashlib
import json
import os
import tarfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from uuid import UUID

from telemax_maintenance.errors import BackupError
from telemax_maintenance.models import utc_now
from telemax_maintenance.store import _atomic_json


def private_directory(path: Path) -> None:
    """Create a dedicated private directory, refusing open existing permissions."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise BackupError("Backup directory must have mode 0700")


def digest(path: Path) -> str:
    """Hash in bounded memory, including large storage/image archives."""
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def validate_archive(path: Path) -> None:
    """Read every regular tar payload to detect truncation without extracting it."""
    try:
        with tarfile.open(path, mode="r|*") as archive:
            count = 0
            for member in archive:
                name = PurePosixPath(member.name)
                if name.is_absolute() or ".." in name.parts:
                    raise BackupError("Archive contains unsafe member names")
                count += 1
                if member.isfile():
                    stream = archive.extractfile(member)
                    size = 0
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        size += len(block)
                    if size != member.size:
                        raise BackupError("Archive payload is truncated")
            if not count:
                raise BackupError("Archive is empty")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BackupError("Archive validation failed") from exc


class Bundle:
    """A unique staging directory becomes visible only after complete verification."""

    def __init__(self, destination: Path, backup_id: str, deployment: str):
        """Never overwrite a previous backup, including an abandoned partial one."""
        self.id = str(UUID(backup_id))
        self.deployment = deployment
        private_directory(destination)
        self.final = destination / self.id
        self.path = destination / f"{self.id}.partial"
        if self.final.exists() or self.path.exists():
            raise BackupError(
                "Backup id already exists; partial copies are not resumed"
            )
        self.path.mkdir(mode=0o700)

    @contextmanager
    def writer(self, relative: str):
        """Stream a newly created artifact with owner-only access."""
        path = self.path / relative
        private_directory(path.parent)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

    def write_json(self, relative: str, value) -> None:
        """Store potentially secret configuration only inside the private bundle."""
        with self.writer(relative) as stream:
            stream.write(json.dumps(value, indent=2).encode("utf-8"))

    def finish(self, metadata: dict) -> Path:
        """Validate artifacts and publish only the complete bundle atomically."""
        files = []
        for path in sorted(self.path.rglob("*")):
            if path.is_symlink():
                raise BackupError("Backup artifacts must not be filesystem symlinks")
            if path.is_dir():
                continue
            relative = path.relative_to(self.path).as_posix()
            if path.stat().st_size == 0:
                raise BackupError("A backup artifact is empty")
            if path.suffix == ".tar":
                validate_archive(path)
            elif path.suffix == ".dump":
                with path.open("rb") as stream:
                    if stream.read(5) != b"PGDMP":
                        raise BackupError("Invalid PostgreSQL custom archive")
            files.append(
                {"path": relative, "size": path.stat().st_size, "sha256": digest(path)}
            )
        if not files:
            raise BackupError("No artifacts were created")
        manifest = {
            **metadata,
            "schema_version": 1,
            "backup_id": self.id,
            "deployment": self.deployment,
            "created_at": utc_now(),
            "restore_tested": False,
            "files": files,
        }
        _atomic_json(self.path / "manifest.json", manifest)
        _atomic_json(
            self.path / "COMPLETE.json",
            {
                "backup_id": self.id,
                "manifest_sha256": digest(self.path / "manifest.json"),
            },
        )
        verify_directory(self.path, self.id, self.deployment)
        self.path.rename(self.final)
        # Sync publication as well as the individual artifact writes.
        if os.name != "nt":
            descriptor = os.open(self.final.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return self.final


def verify_directory(path: Path, backup_id: str, deployment: str) -> dict:
    """Verify the completed artifact set, not successful restore capability."""
    try:
        if path.is_symlink():
            raise BackupError("Backup directory must not be a symlink")
        if any(
            (path / name).is_symlink() for name in ("COMPLETE.json", "manifest.json")
        ):
            raise BackupError("Backup metadata must not be symlinks")
        marker = json.loads((path / "COMPLETE.json").read_text(encoding="utf-8"))
        manifest_path = path / "manifest.json"
        if (
            marker["backup_id"] != backup_id
            or digest(manifest_path) != marker["manifest_sha256"]
        ):
            raise BackupError("Backup manifest checksum does not match")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            manifest["schema_version"] != 1
            or manifest["backup_id"] != backup_id
            or manifest["deployment"] != deployment
            or not manifest["files"]
        ):
            raise BackupError("Backup identity/schema does not match")
        expected = {"manifest.json", "COMPLETE.json"}
        for item in manifest["files"]:
            relative = PurePosixPath(item["path"])
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or "\\" in item["path"]
                or ":" in item["path"]
                or relative.as_posix() != item["path"]
                or relative.as_posix() in expected
            ):
                raise BackupError("Invalid or duplicate artifact path")
            expected.add(relative.as_posix())
            artifact = path.joinpath(*relative.parts)
            if (
                artifact.is_symlink()
                or any(parent.is_symlink() for parent in artifact.parents)
                or not artifact.is_file()
                or artifact.stat().st_size != item["size"]
                or digest(artifact) != item["sha256"]
            ):
                raise BackupError("Backup artifact checksum/size does not match")
        actual = {
            item.relative_to(path).as_posix()
            for item in path.rglob("*")
            if item.is_file() or item.is_symlink()
        }
        if actual != expected:
            raise BackupError("Backup artifact set does not match manifest")
        return manifest
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BackupError("Cannot verify a complete backup") from exc


def verify_backup(config, backup_id: str) -> dict:
    """Read-only CLI verification: partial directories are never accepted."""
    if config.backup is None:
        raise BackupError("Backup configuration is required")
    if not isinstance(backup_id, str):
        raise BackupError("Invalid backup id")
    try:
        backup_id = str(UUID(backup_id))
    except ValueError as exc:
        raise BackupError("Invalid backup id") from exc
    return verify_directory(
        config.backup.destination / backup_id, backup_id, config.deployment
    )
