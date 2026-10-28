"""Extract private restore artifacts without allowing archive links to escape."""

import os
import posixpath
import shutil
import tarfile
from pathlib import Path, PurePosixPath

from telemax_maintenance.bundle import private_directory
from telemax_maintenance.errors import BackupError


def _relative(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or ":" in name
        or "\0" in name
    ):
        raise BackupError("Unsafe archive path")
    return path


def extract_private(archive_path: Path, destination: Path) -> None:
    """Extract into a new directory, writing regular files before safe links.

    Never use extractall: a symlink created by one member must not redirect
    a subsequent write. Numeric owners are retained on the Linux root runner.
    Devices, FIFOs, duplicate paths and links outside this directory are rejected.
    """
    if destination.exists():
        raise BackupError("Restore extraction directory already exists")
    private_directory(destination.parent)
    destination.mkdir(mode=0o700)
    try:
        with tarfile.open(archive_path, "r:*") as archive:
            members = archive.getmembers()
            seen = set()
            for item in members:
                path = _relative(item.name)
                if path in seen or not (
                    item.isfile() or item.isdir() or item.issym() or item.islnk()
                ):
                    raise BackupError("Unsupported or duplicate archive member")
                seen.add(path)
                if item.issym() or item.islnk():
                    base = str(path.parent) if item.issym() else "."
                    link = item.linkname
                    resolved = posixpath.normpath(posixpath.join(base, link))
                    if (
                        not link
                        or PurePosixPath(link).is_absolute()
                        or resolved == ".."
                        or resolved.startswith("../")
                        or "\\" in link
                        or "\0" in link
                    ):
                        raise BackupError("Archive link leaves restore directory")
            # No links exist while payloads or their parent directories are written.
            for item in members:
                path = destination.joinpath(*_relative(item.name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                if item.isdir():
                    path.mkdir(exist_ok=True)
                elif item.isfile():
                    with archive.extractfile(item) as source, path.open("xb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
            # Hard links can only refer to an already extracted regular payload.
            for item in members:
                path = destination.joinpath(*_relative(item.name).parts)
                if item.islnk():
                    source = destination.joinpath(*_relative(item.linkname).parts)
                    if not source.is_file() or source.is_symlink():
                        raise BackupError("Archive hard link has no regular target")
                    os.link(source, path)
            for item in members:
                if item.issym():
                    path = destination.joinpath(*_relative(item.name).parts)
                    os.symlink(item.linkname, path)
            for item in members:
                if item.issym():
                    path = destination.joinpath(*_relative(item.name).parts)
                    if not path.resolve().is_relative_to(destination.resolve()):
                        raise BackupError(
                            "Resolved archive link leaves restore directory"
                        )
            # Permissions last: restrictive directory modes must not block extraction.
            for item in reversed(members):
                path = destination.joinpath(*_relative(item.name).parts)
                if os.name == "posix":
                    os.chown(path, item.uid, item.gid, follow_symlinks=False)
                if not item.issym():
                    os.chmod(path, item.mode & 0o777)
                    options = {"follow_symlinks": False} if os.name == "posix" else {}
                    os.utime(path, (item.mtime, item.mtime), **options)
    except (tarfile.TarError, OSError, EOFError, RuntimeError) as exc:
        raise BackupError("Cannot safely extract restore artifact") from exc


def extract_mount(archive_path: Path, destination: Path) -> Path:
    """Docker cp wraps a mount's file or directory in one top-level member."""
    extract_private(archive_path, destination)
    roots = list(destination.iterdir())
    if len(roots) != 1 or roots[0].is_symlink():
        raise BackupError("Mount archive must have one non-symlink root")
    return roots[0]
