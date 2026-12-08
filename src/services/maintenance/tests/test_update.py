"""Release identity, downtime ordering, recovery boundaries and host protocol."""

import copy
import os
import socket
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from telemax_maintenance import releases
from telemax_maintenance import update as updater
from telemax_maintenance.config import BackupConfig, UpdateConfig
from telemax_maintenance.control import dispatch, handler
from telemax_maintenance.errors import (
    CommandTimeout,
    ConfigurationError,
    MaintenanceError,
    StateError,
)
from telemax_maintenance.ingress import server_blocks
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.preparation import compatible_topology
from telemax_maintenance.runner import Runner

SHA = "a" * 40


def test_release_paths_are_remapped_without_changing_topology(tmp_path):
    """Equivalent build paths are safe; new ports/env/infra/build args are not."""
    repo, source = tmp_path / "repo", tmp_path / "staged"
    original = {
        "services": {
            "app": {
                "build": {"context": str(repo / "app")},
                "environment": {"KEY": "value"},
            },
            "db": {"image": "postgres:17"},
        }
    }
    candidate = copy.deepcopy(original)
    candidate["services"]["app"]["build"]["context"] = str(source / "app")
    compatible_topology(original, candidate, repo, source, ["app"])
    for service, key, value in (
        ("app", "ports", [{"target": 8000, "published": "8000"}]),
        ("app", "environment", {"KEY": "changed"}),
        ("app", "build", {"context": str(source / "app"), "args": {"NEW": "1"}}),
        ("db", "image", "postgres:18"),
    ):
        changed = copy.deepcopy(candidate)
        changed["services"][service][key] = value
        with pytest.raises(MaintenanceError, match="manual migration"):
            compatible_topology(original, changed, repo, source, ["app"])


@pytest.fixture
def update_runner(config, monkeypatch):
    """Configure a test-only policy and pin a fake stable release at submission."""
    config = replace(
        config,
        backup=BackupConfig(config.state_dir / "backups", (), ("app",)),
        update=UpdateConfig.load({}),
    )
    monkeypatch.setattr(
        releases, "resolve", lambda *args: {"id": 42, "commit": SHA, "version": "1.2.3"}
    )
    return Runner(config)


def submit(runner, **kwargs):
    """Request a confirmed foreground update of a pinned release."""
    return runner.start(
        OperationKind.UPDATE,
        confirmation=runner.config.deployment,
        release_id=42,
        expected_commit=SHA,
        background=False,
        **kwargs,
    )


@pytest.mark.parametrize(
    "invalid", ["draft", "prerelease", "published", "tag", "identity"]
)
def test_unstable_or_mismatched_release_is_rejected(config, monkeypatch, invalid):
    """A branch, draft or different release id must not reach the deployment queue."""
    config = replace(config, update=UpdateConfig.load({}))
    data = {
        "id": 42,
        "draft": False,
        "prerelease": False,
        "published_at": "2026-11-28",
        "tag_name": "v1.2.3",
    }
    if invalid in ("draft", "prerelease"):
        data[invalid] = True
    elif invalid == "published":
        data["published_at"] = None
    elif invalid == "tag":
        data["tag_name"] = "main"
    else:
        data["id"] = 43
    monkeypatch.setattr(releases, "github", lambda *args: data)
    with pytest.raises(MaintenanceError):
        releases.resolve(config, 42)


def test_annotated_release_resolves_to_commit(config, monkeypatch):
    """Annotated tag object ids are peeled; target_commitish is never used."""
    config = replace(config, update=UpdateConfig.load({}))
    replies = [
        {
            "id": 42,
            "draft": False,
            "prerelease": False,
            "published_at": "date",
            "tag_name": "v1.2.3",
            "target_commitish": "main",
        },
        {"object": {"type": "tag", "sha": "b" * 40}},
        {"object": {"type": "commit", "sha": SHA}},
    ]
    fetch = Mock(side_effect=replies)
    monkeypatch.setattr(releases, "github", fetch)
    assert releases.resolve(config, 42)["commit"] == SHA
    assert fetch.call_args.args[1] == "git/tags/" + "b" * 40


def test_stale_release_selection_creates_no_job(update_runner):
    """A moved tag requires a fresh administrator confirmation."""
    with pytest.raises(ConfigurationError, match="changed"):
        update_runner.start(
            OperationKind.UPDATE,
            release_id=42,
            expected_commit="c" * 40,
            confirmation=update_runner.config.deployment,
        )
    assert not update_runner.config.state_dir.exists()


def test_version_is_rechecked_after_acquiring_deployment_lock(
    update_runner, monkeypatch
):
    """Recheck installed version under the lock to prevent a delayed downgrade."""
    from telemax_maintenance import runtime

    monkeypatch.setattr(
        runtime, "installed", Mock(side_effect=[None, {"version": "9.0.0"}])
    )
    with pytest.raises(ConfigurationError, match="while checking"):
        submit(update_runner)
    assert update_runner.store.records() == []


def test_installed_runtime_checksum_is_verified(config):
    """A damaged active plan cannot silently change future backup/update targets."""
    from telemax_maintenance import runtime

    path = config.state_dir / "deployments" / str(uuid4()) / "runtime.json"
    path.parent.mkdir(mode=0o700, parents=True)
    path.write_text('{"services":{}}')
    runtime.select(config, path, version="1.0.0", commit=SHA)
    assert runtime.installed(config)["commit"] == SHA
    path.write_text('{"services":{"different":{}}}')
    with pytest.raises(StateError):
        runtime.installed(config)


@pytest.mark.skipif(os.name != "posix", reason="Numeric Unix storage ownership")
def test_rollback_replaces_payload_without_replacing_mount_inode(tmp_path):
    """New data is removed, snapshot bytes return and existing mounts keep working."""
    from telemax_maintenance.rollback import replace_payload

    live, snapshot = tmp_path / "live", tmp_path / "snapshot"
    live.mkdir()
    snapshot.mkdir()
    (live / "new-message").write_text("after update")
    (snapshot / "old-message").write_text("before update")
    (snapshot / "alias").symlink_to("old-message")
    inode = live.stat().st_ino
    replace_payload(live, snapshot)
    assert live.stat().st_ino == inode
    assert not (live / "new-message").exists()
    assert (live / "alias").read_text() == "before update"
    assert (live / "old-message").stat().st_uid == (
        snapshot / "old-message"
    ).stat().st_uid


@pytest.mark.parametrize("problem", ["missing", "stopped", "wrong_image"])
def test_recovery_does_not_clear_gate_for_a_different_deployment(monkeypatch, problem):
    """An untouched database does not prove the old application is available."""
    operation = SimpleNamespace(
        data_changed=False, needs_resume=False, needs_repair=True
    )
    store = Mock()
    store._read_json.return_value = {"services": {"app": {"image": "old-image"}}}
    context = SimpleNamespace(operation=operation, store=store)
    actual = {"app": {"Image": "old-image", "State": {"Running": True}}}
    if problem == "missing":
        actual.clear()
    elif problem == "stopped":
        actual["app"]["State"]["Running"] = False
    else:
        actual["app"]["Image"] = "different-image"
    monkeypatch.setattr(updater, "_services", lambda *args: actual)
    monkeypatch.setattr(updater, "stop_ingress", lambda *args: None)
    with pytest.raises(StateError, match="manual inspection"):
        updater.rollback(context, Mock(), {"old_file": "previous.json"}, None)
    assert operation.needs_repair
    store.save.assert_not_called()


def test_release_parameters_survive_detached_submission(update_runner, monkeypatch):
    """A worker receives the immutable selection rather than refetching main."""
    monkeypatch.setattr(
        update_runner, "_spawn", lambda _: SimpleNamespace(wait=lambda: None)
    )
    operation = update_runner.start(
        OperationKind.UPDATE,
        release_id=42,
        expected_commit=SHA,
        confirmation=update_runner.config.deployment,
    )
    saved = update_runner.store.get(operation.id)
    assert saved.release_id == 42 and saved.commit_sha == SHA
    assert saved.release_version == "1.2.3" and saved.status == Status.QUEUED


@pytest.fixture
def update_flow(update_runner, monkeypatch):
    """Model the orchestration boundary; real data rollback is exercised in Docker."""
    events = []
    failure = {"at": None, "error": MaintenanceError}
    inventory = SimpleNamespace(
        containers=[{"Id": "old"}], compose={"services": {}}, image_ids=["old-image"]
    )
    intent = {
        "applications": ["app", "nginx"],
        "new_file": "runtime.json",
        "old_file": "previous.json",
        "previous": {},
    }
    docker = Mock()
    monkeypatch.setattr(updater, "Docker", lambda *args: docker)
    monkeypatch.setattr(updater, "_require_host", lambda: None)

    def prepare(context, docker):
        events.append("prepare")
        if failure["at"] == "prepare":
            raise failure["error"]("not logged")
        return inventory, intent

    class Proxy:
        def __init__(self, *args):
            events.append("nginx_test")
            args[-1].mkdir(mode=0o700, parents=True)
            (args[-1] / "ingress.json").write_text("{}")

        def start(self):
            events.append("maintenance")

    def backup(context, **kwargs):
        assert kwargs["hold"]
        events.append("backup")
        kwargs["on_ingress_stopped"]()
        if failure["at"] == "backup":
            raise failure["error"]("not logged")
        context.operation.backup_id = str(uuid4())
        context.store.save(context.operation)
        return inventory

    def start(context, *args):
        events.append("private")
        assert context.store.get(context.operation.id).data_changed
        assert not context.operation.writes_reopened
        if failure["at"] == "private":
            raise failure["error"]("not logged")

    def opening(context, *args):
        events.append("open")
        context.operation.writes_reopened = True
        context.store.save(context.operation)

    def selected(context, *args):
        events.append("installed")
        assert context.store.get(context.operation.id).writes_reopened
        if failure["at"] == "installed":
            raise failure["error"]("not logged")

    def rollback(context, *args):
        events.append("rollback")
        assert not context.operation.writes_reopened
        context.operation.needs_repair = False
        context.operation.needs_resume = False
        context.operation.rolled_back = True
        context.store.save(context.operation)

    for name, value in {
        "prepare": prepare,
        "Ingress": Proxy,
        "backup": backup,
        "start_private": start,
        "open_ingress": opening,
        "_select": selected,
        "rollback": rollback,
    }.items():
        monkeypatch.setattr(updater, name, value)
    return update_runner, events, failure


def test_update_orders_backup_before_migrations_and_install_marker(update_flow):
    """Public access and installed metadata follow successful private startup."""
    runner, events, _ = update_flow
    result = submit(runner)
    assert result.status == Status.SUCCEEDED
    assert events == [
        "prepare",
        "nginx_test",
        "backup",
        "maintenance",
        "private",
        "open",
        "installed",
    ]
    assert not result.needs_repair and not result.needs_resume


@pytest.mark.parametrize("stage", ["backup", "private"])
def test_update_failure_rolls_back_before_public_writes(update_flow, stage):
    """A failed snapshot cannot migrate; a failed candidate cannot reopen ingress."""
    runner, events, failure = update_flow
    failure["at"] = stage
    result = submit(runner)
    assert result.status == Status.FAILED and result.rolled_back
    assert "rollback" in events and "open" not in events and "installed" not in events
    if stage == "backup":
        assert "private" not in events


def test_failure_after_public_start_never_automatically_restores_old_data(update_flow):
    """A potentially accepted user write must not be discarded by auto-rollback."""
    runner, events, failure = update_flow
    failure["at"] = "installed"
    result = submit(runner)
    assert result.status == Status.FAILED and result.needs_repair
    assert result.writes_reopened and "rollback" not in events
    with pytest.raises(StateError, match="Repair"):
        runner.acknowledge(result.id, runner.config.deployment)
    with pytest.raises(StateError, match="allow-data-loss"):
        updater.repair(runner, result.id, runner.config.deployment)


@pytest.mark.parametrize("exception", [CommandTimeout, KeyboardInterrupt, SystemExit])
def test_uncertain_candidate_failure_keeps_manual_recovery_gate(update_flow, exception):
    """A worker interruption never replays a restore while a Docker job may survive."""
    runner, events, failure = update_flow
    failure.update(at="private", error=exception)
    result = submit(runner)
    assert result.status in (Status.FAILED, Status.INTERRUPTED)
    assert result.needs_repair and "rollback" not in events


def test_preparation_failure_leaves_deployment_running(update_flow):
    """Release/download/build failure occurs before stop or backup intent."""
    runner, events, failure = update_flow
    failure["at"] = "prepare"
    result = submit(runner)
    assert result.status == Status.FAILED and not result.needs_repair
    assert events == ["prepare"]


def test_nginx_injection_ignores_comments_and_quoted_server_text():
    """Only actual server blocks receive the maintenance response."""
    source = (
        '# server { ignored\nserver { listen 80; set $x "server {"; }\n'
        "server { listen 443 ssl; }"
    )
    result = server_blocks(source)
    assert result.count("return 503") == 2
    assert "ignored" not in result and "set $x" not in result
    with pytest.raises(MaintenanceError):
        server_blocks("# server { nothing else")


def test_maintenance_cannot_inherit_proxy_error_handlers():
    """Comments and custom error redirects cannot expose the private candidate."""
    source = (
        "server # comment before brace\n{ listen 80; "
        "error_page 503 = /app; location /app { proxy_pass http://app; } }"
    )
    result = server_blocks(source)
    assert "listen 80;" in result and "return 503" in result
    assert "proxy_pass" not in result and "error_page" not in result
    with pytest.raises(MaintenanceError):
        server_blocks("include /etc/nginx/other-servers.conf; server { listen 80; }")


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "restore"},
        {"kind": "shell", "command": "id"},
        {"kind": "backup", "confirm_deployment": "wrong"},
        {
            "kind": "update",
            "confirm_deployment": "telemax-test",
            "release_id": 42,
            "expected_commit": "main",
        },
    ],
)
def test_control_rejects_unsafe_requests_before_start(update_runner, body):
    """Public callers cannot inject repositories, host paths, commands or restores."""
    with pytest.raises(MaintenanceError):
        dispatch(update_runner, "POST", "/operations", copy.deepcopy(body))
    assert not update_runner.config.state_dir.exists()


@pytest.mark.skipif(os.name != "posix", reason="Unix socket protocol")
def test_control_http_status_over_real_unix_socket(runner, tmp_path):
    """Exercise HTTP encoding and routing without a TCP listener or Docker."""
    import socketserver

    runner.store.prepare()
    from telemax_maintenance.locking import deployment_lock

    with deployment_lock(runner.store.lock_path):
        runner.store.bind()
    path = tmp_path / "control.sock"
    with socketserver.UnixStreamServer(str(path), handler(runner)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(path))
                client.sendall(b"GET /operations/latest HTTP/1.0\r\n\r\n")
                response = client.makefile("rb").read()
            assert b"200 OK" in response and response.endswith(b"null")
        finally:
            server.shutdown()
            worker.join(timeout=3)


@pytest.mark.skipif(os.name != "posix", reason="Unix socket lifecycle and SIGTERM")
def test_control_can_restart_while_a_worker_owns_deployment_lock(runner):
    """A server restart must retain status access and safely clean its own socket."""
    import subprocess
    import sys
    import time
    from pathlib import Path

    from telemax_maintenance.locking import deployment_lock

    runner.store.prepare()
    with deployment_lock(runner.store.lock_path):
        runner.store.bind()
    path = runner.config.state_dir / "control/maintenance.sock"
    command = [
        sys.executable,
        "-m",
        "telemax_maintenance",
        "--config",
        str(runner.config.path),
        "serve",
    ]
    source = Path(__file__).resolve().parents[1]
    for stale in (False, True):
        if stale:
            with socket.socket(socket.AF_UNIX) as client:
                client.bind(
                    str(path)
                )  # Closed same-owner socket from a killed process.
        with deployment_lock(runner.store.lock_path):
            process = subprocess.Popen(
                command, cwd=source, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            try:
                deadline = time.monotonic() + 8
                while True:
                    try:
                        with socket.socket(socket.AF_UNIX) as client:
                            client.connect(str(path))
                            client.sendall(b"GET /operations/latest HTTP/1.0\r\n\r\n")
                            response = client.makefile("rb").read()
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            pytest.fail(
                                "Control server did not start while job lock was held"
                            )
                        time.sleep(0.05)
                assert b"200 OK" in response and response.endswith(b"null")
            finally:
                process.terminate()
                process.communicate(timeout=8)
        assert process.returncode == 0
        assert not path.exists()
