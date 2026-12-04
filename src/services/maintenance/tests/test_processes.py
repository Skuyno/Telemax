"""Real process tests for OS locking, detachment and abandoned-work recovery."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from telemax_maintenance.errors import OperationBusy, RecoveryRequired
from telemax_maintenance.locking import deployment_lock
from telemax_maintenance.models import OperationKind, Status

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def _wait_for_success(runner, operation_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        operation = runner.store.get(operation_id)
        if operation.status not in (Status.QUEUED, Status.RUNNING):
            assert operation.status == Status.SUCCEEDED, operation.to_dict()
            return operation
        time.sleep(0.05)
    pytest.fail("Detached worker did not complete")


def test_lock_is_exclusive_across_processes_and_released_on_death(runner):
    """Killing a lock owner frees the OS lock without deleting its lock file."""
    runner.store.prepare()
    code = """
import sys
from pathlib import Path
from telemax_maintenance.locking import deployment_lock
with deployment_lock(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(runner.store.lock_path)],
        cwd=PACKAGE_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "locked"
        with pytest.raises(OperationBusy), deployment_lock(runner.store.lock_path):
            pass
    finally:
        process.kill()
        process.communicate(timeout=10)
    with deployment_lock(runner.store.lock_path):
        assert runner.store.lock_path.exists()


def test_background_cli_returns_before_status_is_read(runner):
    """A real CLI invocation launches an independent worker and persists its id."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "telemax_maintenance",
            "--config",
            str(runner.config.path),
            "start",
            "check",
        ],
        cwd=PACKAGE_ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    accepted = json.loads(result.stdout)
    assert accepted["status"] == "queued"
    operation = _wait_for_success(runner, accepted["id"])
    assert accepted["worker_pid"] is None
    assert operation.worker_pid is not None


def test_worker_survives_death_of_submitting_process(runner):
    """A detached child continues after the submitting CLI dies holding the lock."""
    code = """
import json
import sys
from pathlib import Path
from telemax_maintenance.config import Config
from telemax_maintenance.models import OperationKind
from telemax_maintenance.runner import Runner
spawn = Runner._spawn
def paused_spawn(self, operation_id):
    child = spawn(self, operation_id)
    print(json.dumps({'id': operation_id, 'pid': child.pid}), flush=True)
    sys.stdin.readline()
    return child
Runner._spawn = paused_spawn
Runner(Config.load(Path(sys.argv[1]))).start(OperationKind.CHECK)
"""
    parent = subprocess.Popen(
        [sys.executable, "-c", code, str(runner.config.path)],
        cwd=PACKAGE_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        child = json.loads(parent.stdout.readline())
        assert runner.store.get(child["id"]).status == Status.QUEUED
    finally:
        parent.kill()
        parent.communicate(timeout=10)
    operation = _wait_for_success(runner, child["id"])
    assert operation.worker_pid is not None
    assert operation.worker_pid != parent.pid


def test_killed_worker_is_not_automatically_replayed(runner):
    """A killed handler requires recover + acknowledgement, never a blind retry."""
    code = """
import sys
from pathlib import Path
from telemax_maintenance.config import Config
from telemax_maintenance.models import OperationKind
from telemax_maintenance.runner import HANDLERS, Runner
def wait(context):
    context.checkpoint('waiting', 'Waiting in test handler')
    print(context.operation.id, flush=True)
    sys.stdin.readline()
HANDLERS[OperationKind.CHECK] = wait
Runner(Config.load(Path(sys.argv[1]))).start(OperationKind.CHECK, background=False)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(runner.config.path)],
        cwd=PACKAGE_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        operation_id = process.stdout.readline().strip()
        assert runner.store.get(operation_id).status == Status.RUNNING
        with pytest.raises(OperationBusy):
            runner.recover()
    finally:
        process.kill()
        process.communicate(timeout=10)
    with pytest.raises(OperationBusy):
        runner.start(OperationKind.CHECK, background=False)
    assert runner.recover()[0].status == Status.INTERRUPTED
    with pytest.raises(RecoveryRequired):
        runner.start(OperationKind.CHECK, background=False)
    runner.acknowledge(operation_id, runner.config.deployment)
    assert (
        runner.start(OperationKind.CHECK, background=False).status == Status.SUCCEEDED
    )


@pytest.mark.skipif(
    os.name != "posix", reason="Production flock inheritance is POSIX-only"
)
def test_command_child_keeps_lock_after_worker_death(runner, tmp_path):
    """Recovery stays blocked while an orphaned command still owns the inherited fd."""
    runner.store.prepare()
    done = tmp_path / "command-done"
    code = """
import subprocess, sys
from pathlib import Path
from telemax_maintenance.locking import deployment_lock
child_code = (
    "import sys,time; from pathlib import Path; p=Path(sys.argv[1]); "
    "exec(chr(10).join(['while not p.exists():', ' time.sleep(0.02)']))"
)
with deployment_lock(Path(sys.argv[1])) as descriptor:
    child = subprocess.Popen([sys.executable, '-c', child_code, sys.argv[2]],
        pass_fds=(descriptor,), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('command-started', flush=True)
    sys.stdin.readline()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(runner.store.lock_path), str(done)],
        cwd=PACKAGE_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "command-started"
        process.kill()
        process.communicate(timeout=10)
        with pytest.raises(OperationBusy), deployment_lock(runner.store.lock_path):
            pass
    finally:
        done.touch()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
    deadline = time.monotonic() + 10
    while True:
        try:
            with deployment_lock(runner.store.lock_path):
                break
        except OperationBusy:
            if time.monotonic() >= deadline:
                pytest.fail("Command did not release inherited lock")
            time.sleep(0.02)
