"""Backup format, corruption detection and operator configuration boundaries."""

import io
import json
import os
import tarfile
from uuid import uuid4

import pytest
from telemax_maintenance.bundle import Bundle, digest, verify_backup, verify_directory
from telemax_maintenance.config import Config
from telemax_maintenance.errors import BackupError, ConfigurationError


def _finish_bundle(tmp_path):
    bundle = Bundle(tmp_path / "backups", str(uuid4()), "test")
    with bundle.writer("postgres/app.dump") as stream:
        stream.write(b"PGDMPfixture")
    with bundle.writer("data.tar") as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            info = tarfile.TarInfo("file")
            info.size = 7
            archive.addfile(info, io.BytesIO(b"payload"))
    bundle.finish({"consistency": "writers-stopped"})
    return bundle


def test_complete_bundle_manifest_matches_actual_artifacts(tmp_path):
    """Published bundles have a valid marker and exactly the recorded artifact set."""
    bundle = _finish_bundle(tmp_path)
    manifest = verify_directory(bundle.final, bundle.id, "test")
    assert manifest["restore_tested"] is False
    assert not bundle.path.exists()
    assert {item["path"] for item in manifest["files"]} == {
        "postgres/app.dump",
        "data.tar",
    }
    with pytest.raises(BackupError):
        Bundle(tmp_path / "backups", bundle.id, "test")


@pytest.mark.parametrize("problem", ["missing", "bytes", "extra", "manifest", "marker"])
def test_corrupt_complete_bundle_is_rejected(tmp_path, problem):
    """Missing, changed or unexpected content cannot pass checksum verification."""
    bundle = _finish_bundle(tmp_path)
    if problem == "missing":
        (bundle.final / "data.tar").unlink()
    elif problem == "bytes":
        (bundle.final / "postgres/app.dump").write_bytes(b"PGDMPchanged")
    elif problem == "extra":
        (bundle.final / "untracked").write_text("extra")
    elif problem == "manifest":
        (bundle.final / "manifest.json").write_text("{}")
    elif problem == "marker":
        (bundle.final / "COMPLETE.json").write_text("{}")
    with pytest.raises(BackupError):
        verify_directory(bundle.final, bundle.id, "test")


@pytest.mark.parametrize(
    "path", ["../outside", "/absolute", "C:/drive", "a\\b", "a/./b"]
)
def test_manifest_paths_cannot_escape_the_bundle(tmp_path, path):
    """Even a self-consistent marker cannot authorize an unsafe filesystem path."""
    bundle = _finish_bundle(tmp_path)
    manifest_path = bundle.final / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["path"] = path
    manifest_path.write_text(json.dumps(manifest))
    (bundle.final / "COMPLETE.json").write_text(
        json.dumps(
            {
                "backup_id": bundle.id,
                "manifest_sha256": digest(manifest_path),
            }
        )
    )
    with pytest.raises(BackupError):
        verify_directory(bundle.final, bundle.id, "test")


def test_partial_bundle_and_other_deployment_are_rejected(tmp_path):
    """No marker or a different deployment prevents treating files as a backup."""
    bundle = Bundle(tmp_path / "backups", str(uuid4()), "test")
    with bundle.writer("file") as stream:
        stream.write(b"content")
    with pytest.raises(BackupError):
        verify_directory(bundle.path, bundle.id, "test")
    bundle.finish({})
    with pytest.raises(BackupError):
        verify_directory(bundle.final, bundle.id, "other")


@pytest.mark.parametrize("contents", [b"", b"broken"])
def test_empty_or_malformed_archive_never_publishes(tmp_path, contents):
    """A tool's zero exit code does not make malformed output a complete copy."""
    bundle = Bundle(tmp_path / "backups", str(uuid4()), "test")
    with bundle.writer("data.tar") as stream:
        stream.write(contents)
    with pytest.raises(BackupError):
        bundle.finish({})
    assert not bundle.final.exists()


def test_unsafe_tar_member_is_not_extracted_or_accepted(tmp_path):
    """Structural validation never extracts archive payloads on the host."""
    bundle = Bundle(tmp_path / "backups", str(uuid4()), "test")
    with bundle.writer("data.tar") as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            info = tarfile.TarInfo("../outside")
            info.size = 7
            archive.addfile(info, io.BytesIO(b"payload"))
    with pytest.raises(BackupError):
        bundle.finish({})
    assert not (tmp_path / "outside").exists()


@pytest.mark.skipif(os.name == "nt", reason="Production permissions are POSIX-only")
def test_backup_artifacts_containing_secrets_are_private(tmp_path):
    """Dumps and archived credentials are not readable by other OS users."""
    bundle = _finish_bundle(tmp_path)
    for path in bundle.final.rglob("*"):
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)


def _configured(config_file):
    config_file.write_text(
        config_file.read_text() + "\n[backup]\n"
        'compose_files = ["deploy/docker-compose.yml"]\n'
        'databases = ["telemax_identity"]\n',
        encoding="utf-8",
    )
    return Config.load(config_file)


def test_backup_config_is_opt_in_and_preserves_base_config(config_file):
    """Existing runner configs still work; configured backup resources are explicit."""
    original = Config.load(config_file)
    assert original.backup is None
    config = _configured(config_file)
    assert config.backup.destination == config.state_dir / "backups"
    assert config.backup.databases == ("telemax_identity",)
    assert config.backup.stateful_services == ("nats", "seaweedfs")
    assert config.repo_root == original.repo_root
    with pytest.raises(BackupError):
        verify_backup(config, "../elsewhere")


@pytest.mark.parametrize(
    "setting",
    [
        'destination = "relative"',
        "minimum_free_bytes = true",
        "minimum_free_bytes = 0",
        "command_timeout_seconds = -1",
        'extra_config_files = ["missing"]',
        'postgres_service = "../other"',
        'stateful_services = ["nats", "nats"]',
        'unknown = "extra"',
    ],
)
def test_invalid_backup_settings_are_rejected(config_file, setting):
    """Bad types, duplicate resources, unsafe names and missing files fail early."""
    _configured(config_file)
    config_file.write_text(config_file.read_text() + setting + "\n", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


@pytest.mark.parametrize(
    "name", ["test_telemax_identity", "postgres", "template1", "bad/name"]
)
def test_test_and_system_databases_are_not_backup_targets(config_file, name):
    """Only explicitly selected working application databases are accepted."""
    _configured(config_file)
    config_file.write_text(
        config_file.read_text().replace(
            'databases = ["telemax_identity"]', f'databases = ["{name}"]'
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        Config.load(config_file)


def test_backup_destination_cannot_be_inside_checkout(config_file):
    """An update must not overwrite backups or archive their own output recursively."""
    config = _configured(config_file)
    config_file.write_text(
        config_file.read_text()
        + f"destination = {json.dumps(str(config.repo_root / 'backups'))}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError):
        Config.load(config_file)
