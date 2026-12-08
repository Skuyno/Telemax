"""Runner lifecycle, exclusive admission, durable state, and safety gates."""

import json
import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from telemax_maintenance import store as store_module
from telemax_maintenance.config import BackupConfig
from telemax_maintenance.errors import (
    ConfigurationError,
    OperationBusy,
    RecoveryRequired,
    StateError,
)
from telemax_maintenance.locking import deployment_lock
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.runner import HANDLERS, Runner


def test_check_persists_status_and_journal(runner):
    """A completed check is readable by a fresh runner after it exits."""
    operation = runner.start(OperationKind.CHECK, background=False)
    fresh = Runner(runner.config)
    loaded = fresh.store.get(operation.id)
    assert loaded.status == Status.SUCCEEDED
    assert loaded.started_at and loaded.finished_at
    assert loaded.worker_pid == os.getpid()
    assert not loaded.recovery_required
    events = [json.loads(line) for line in fresh.store.logs(operation.id).splitlines()]
    assert [event["stage"] for event in events] == [
        "queued",
        "starting",
        "checking",
        "checking",
        "succeeded",
    ]
    assert "Docker was not called" in events[-2]["message"]


@pytest.mark.parametrize("kind", [OperationKind.UPDATE])
def test_reserved_operations_are_not_fake_successes(runner, kind):
    """Unimplemented operations must fail before creating any state."""
    with pytest.raises(ConfigurationError, match="requires"):
        runner.start(kind)
    assert not runner.config.state_dir.exists()


def test_all_handlers_share_one_lock(runner, monkeypatch):
    """A second operation type cannot run while another handler owns the lock."""
    runner = Runner(
        replace(
            runner.config,
            backup=BackupConfig(runner.config.state_dir / "backups", (), ("app",)),
        )
    )
    monkeypatch.setitem(HANDLERS, OperationKind.BACKUP, lambda context: None)

    def attempt_second_operation(context):
        with pytest.raises(OperationBusy):
            Runner(runner.config).start(OperationKind.BACKUP, background=False)
        context.checkpoint("still_running", "Other operation was rejected")

    monkeypatch.setitem(HANDLERS, OperationKind.CHECK, attempt_second_operation)
    assert (
        runner.start(OperationKind.CHECK, background=False).status == Status.SUCCEEDED
    )
    assert (
        runner.start(OperationKind.BACKUP, background=False).status == Status.SUCCEEDED
    )


@pytest.mark.parametrize(
    "error,status",
    [
        (RuntimeError("secret-password"), Status.FAILED),
        (KeyboardInterrupt(), Status.INTERRUPTED),
    ],
)
def test_failure_requires_acknowledgement(runner, monkeypatch, error, status):
    """Failures retain their status and block new work until explicit review."""
    handler = HANDLERS[OperationKind.CHECK]
    monkeypatch.setitem(HANDLERS, OperationKind.CHECK, Mock(side_effect=error))
    operation = runner.start(OperationKind.CHECK, background=False)
    assert operation.status == status
    assert operation.recovery_required
    assert "secret-password" not in json.dumps(operation.to_dict())
    assert "secret-password" not in runner.store.logs(operation.id)
    with pytest.raises(RecoveryRequired):
        runner.start(OperationKind.CHECK, background=False)
    with pytest.raises(ConfigurationError):
        runner.acknowledge(operation.id, "another-project")
    acknowledged = runner.acknowledge(operation.id, runner.config.deployment)
    assert acknowledged.status == status
    assert acknowledged.acknowledged_at and not acknowledged.recovery_required
    monkeypatch.setitem(HANDLERS, OperationKind.CHECK, handler)
    assert (
        runner.start(OperationKind.CHECK, background=False).status == Status.SUCCEEDED
    )


def test_pending_worker_blocks_another_submission(runner, monkeypatch):
    """Queued work is exclusive even before the child acquires the OS lock."""
    monkeypatch.setattr(runner, "_spawn", lambda operation_id: Mock(pid=123))
    pending = runner.start(OperationKind.CHECK)
    assert pending.status == Status.QUEUED
    with pytest.raises(OperationBusy):
        Runner(runner.config).start(OperationKind.CHECK)
    recovered = runner.recover()
    assert [op.id for op in recovered] == [pending.id]
    assert recovered[0].status == Status.INTERRUPTED
    assert recovered[0].recovery_required
    with pytest.raises(StateError, match="no replay"):
        runner.execute_queued(pending.id)


def test_recover_cannot_interrupt_live_worker(runner, monkeypatch):
    """Recovery requires the same exclusive lock as execution."""

    def handler(context):
        with pytest.raises(OperationBusy):
            Runner(runner.config).recover()
        assert runner.store.get(context.operation.id).status == Status.RUNNING

    monkeypatch.setitem(HANDLERS, OperationKind.CHECK, handler)
    assert (
        runner.start(OperationKind.CHECK, background=False).status == Status.SUCCEEDED
    )


def test_spawn_failure_is_visible_and_does_not_leak_details(runner, monkeypatch):
    """A failed child launch is not left looking like a running job."""
    monkeypatch.setattr(runner, "_spawn", Mock(side_effect=OSError("secret-password")))
    operation = runner.start(OperationKind.CHECK)
    assert operation.status == Status.FAILED
    assert operation.finished_at
    assert operation.recovery_required
    assert "secret-password" not in runner.store.logs(operation.id)
    with deployment_lock(runner.store.lock_path):
        pass


def test_success_cannot_be_acknowledged_or_replayed(runner):
    """Completed records cannot be repurposed to repeat an operation."""
    operation = runner.start(OperationKind.CHECK, background=False)
    with pytest.raises(StateError):
        runner.acknowledge(operation.id, runner.config.deployment)
    with pytest.raises(StateError):
        runner.execute_queued(operation.id)


def test_state_is_bound_to_one_deployment(runner):
    """Sharing a directory cannot silently redirect another project's state."""
    runner.start(OperationKind.CHECK, background=False)
    other = Runner(replace(runner.config, deployment="other-project"))
    with pytest.raises(ConfigurationError):
        other.start(OperationKind.CHECK, background=False)
    with pytest.raises(ConfigurationError):
        other.store.verify()


def test_corrupt_record_blocks_new_work(runner):
    """Corruption is reported, not skipped to allow potentially unsafe work."""
    operation = runner.start(OperationKind.CHECK, background=False)
    path = runner.store.operations_dir / f"{operation.id}.json"
    path.write_text("{truncated", encoding="utf-8")
    with pytest.raises(StateError):
        runner.start(OperationKind.CHECK, background=False)


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", None),
        ("status", "unknown"),
        ("stage", 123),
        ("created_at", "not-a-date"),
        ("finished_at", "2026-10-21T10:00:00"),
        ("worker_pid", True),
        ("acknowledged_at", {}),
    ],
)
def test_invalid_record_fields_block_new_work(runner, field, value):
    """Syntactically valid JSON with invalid field types is not accepted."""
    operation = runner.start(OperationKind.CHECK, background=False)
    path = runner.store.operations_dir / f"{operation.id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw[field] = value
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(StateError):
        runner.start(OperationKind.CHECK, background=False)


def test_failed_atomic_write_preserves_previous_record(runner, monkeypatch):
    """A partial new JSON file never replaces the previous readable state."""
    operation = runner.start(OperationKind.CHECK, background=False)

    def partial_write(data, stream, **kwargs):
        stream.write("{partial")
        raise OSError("disk full")

    monkeypatch.setattr(store_module.json, "dump", partial_write)
    operation.stage = "not_saved"
    with pytest.raises(OSError):
        runner.store.save(operation)
    assert runner.store.get(operation.id).stage == "succeeded"
    assert not list(runner.store.operations_dir.glob(".state-*"))


@pytest.mark.parametrize(
    "operation_id", ["../deployment", "../../secret", "not-a-uuid"]
)
def test_operation_id_cannot_escape_storage(runner, operation_id):
    """IDs are UUIDs, never user-provided filesystem paths."""
    with pytest.raises(StateError):
        runner.store.get(operation_id)


@pytest.mark.skipif(os.name == "nt", reason="Production directory modes are POSIX-only")
def test_state_and_logs_are_private(runner):
    """New directories and records are not readable by other OS users."""
    operation = runner.start(OperationKind.CHECK, background=False)
    for path in (runner.store.root, runner.store.operations_dir):
        assert path.stat().st_mode & 0o777 == 0o700
    for path in runner.store.operations_dir.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
    assert runner.store.get(operation.id).status == Status.SUCCEEDED


@pytest.mark.skipif(os.name == "nt", reason="Production directory modes are POSIX-only")
def test_existing_public_directory_is_rejected(runner):
    """The runner must not silently accept or chmod an unsafe existing location."""
    runner.config.state_dir.mkdir(mode=0o755)
    runner.config.state_dir.chmod(0o755)
    with pytest.raises(ConfigurationError, match="0700"):
        runner.start(OperationKind.CHECK, background=False)
