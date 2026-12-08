"""Opt-in Linux/Docker roundtrip using disposable data, NATS and SeaweedFS.

Set TELEMAX_DOCKER_TESTS=1 and TELEMAX_TEST_ROOT to a private daemon-visible
directory. No existing deployment is selected. Cleanup uses exact project names
created by this test, never a global prune. This is a storage recovery test,
not certification of the complete Telemax application/API.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from telemax_maintenance.config import Config
from telemax_maintenance.docker import Docker
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.runner import Runner

pytestmark = pytest.mark.skipif(
    os.environ.get("TELEMAX_DOCKER_TESTS") != "1" or sys.platform != "linux",
    reason="opt-in isolated Linux Docker integration",
)

DATABASES = ("telemax_identity", "telemax_communication", "telemax_file_orchestrator")


def command(*args, input_data=None):
    """Run only explicitly constructed test resource commands with bounded waits."""
    result = subprocess.run(
        ["docker", *args],
        input=input_data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def compose(project, path, *args):
    """Operate on an exact disposable project and explicit JSON configuration."""
    return command("compose", "--project-name", project, "--file", str(path), *args)


def service_id(project, name):
    """Resolve exactly one disposable service container by Compose labels."""
    ids = (
        command(
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={name}",
        )
        .decode()
        .split()
    )
    assert len(ids) == 1
    return ids[0]


def python_in(project, code):
    """Use a helper already on the isolated network, without publishing ports."""
    return command(
        "exec",
        "--interactive",
        service_id(project, "identity"),
        "python",
        "-",
        input_data=code.encode(),
    )


SEED_STORAGE = r"""
import json, socket, urllib.request

# Filer uploads exercise both /data volume bytes and filer metadata in rootfs.
boundary = "telemax-restore-boundary"
body = ("--" + boundary + '\r\nContent-Disposition: form-data; '
        'name="file"; filename="attachment.txt"\r\n'
        'Content-Type: text/plain\r\n\r\nattachment-before-backup\r\n--'
        + boundary + '--\r\n').encode()
request = urllib.request.Request("http://seaweedfs:8888/chat/attachment.txt",
    data=body, headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
with urllib.request.urlopen(request, timeout=20) as response:
    assert response.status == 201

# Tiny stdlib NATS client: persist one JetStream stream and message.
s = socket.create_connection(("nats", 4222), timeout=10)
f = s.makefile("rb")
assert f.readline().startswith(b"INFO ")
s.sendall(b'CONNECT {"verbose":false}\r\nSUB _INBOX.restore 1\r\n')
def request(subject, value):
    data = json.dumps(value).encode()
    header = f"PUB {subject} _INBOX.restore {len(data)}\r\n".encode()
    s.sendall(header + data + b"\r\n")
    while True:
        line = f.readline()
        if line.startswith(b"PING"):
            s.sendall(b"PONG\r\n")
        elif line.startswith(b"MSG "):
            payload = f.read(int(line.split()[-1]))
            assert f.read(2) == b"\r\n"
            result = json.loads(payload)
            assert "error" not in result, result
            return result
request("$JS.API.STREAM.CREATE.RESTORE_PROBE", {"name":"RESTORE_PROBE",
    "subjects":["restore.probe"], "storage":"file"})
assert request("restore.probe", {"text":"before-backup"})["seq"] == 1
s.close()
print("storage-seeded")
"""

CHECK_STORAGE = r"""
import json, time, urllib.error, urllib.request
url = "http://seaweedfs:8888/chat/attachment.txt"
# The filer's root health endpoint is ready before the volume server has
# re-registered with its master. Retry only transport/5xx failures of this GET.
deadline = time.monotonic() + 90
while True:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.read() == b"attachment-before-backup"
        break
    except (TimeoutError, urllib.error.URLError) as error:
        if isinstance(error, urllib.error.HTTPError) and error.code < 500:
            raise
        if time.monotonic() >= deadline:
            raise
        time.sleep(0.5)
url = "http://nats:8222/jsz?streams=true"
with urllib.request.urlopen(url, timeout=20) as response:
    state = json.load(response)
    assert state["messages"] == 1, state
print("storage-restored")
"""

APP_CLIENT = r"""
import base64, json, uuid, urllib.request
BASE = "http://api-gateway:8000"
AVATAR = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1kAAAAASUVORK5CYII=")
def api(method, path, data=None, token=None, headers=None):
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        BASE + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        if "application/json" in response.headers.get("Content-Type", ""):
            return json.loads(body)
        return body
def login():
    return api("POST", "/auth/login", {
        "username":"restore_alice", "password":"fixture-password"})["access_token"]
"""

APP_SEED = (
    APP_CLIENT
    + r"""
alice = api("POST", "/auth/register", {
    "username":"restore_alice", "password":"fixture-password"})["id"]
bob = api("POST", "/auth/register", {
    "username":"restore_bob", "password":"fixture-password"})["id"]
token = login()
chat = api("POST", "/chats/direct", {"peer_user_id":bob}, token)["id"]
file = api("POST", "/files?chat_id=" + chat, b"attachment-api-before", token,
    {"Content-Type":"text/plain", "X-Filename":"probe.txt"})["id"]
message = api("POST", f"/chats/{chat}/messages", {
    "body":"message-api-before", "client_msg_id":str(uuid.uuid4()),
    "attachment_file_ids":[file]}, token)["id"]
api("PUT", "/me/avatar", AVATAR, token, {"Content-Type":"image/png"})
print(json.dumps({"alice":alice, "chat":chat, "file":file, "message":message}))
"""
)


def app_probe(project, state, *, verify):
    """Exercise restored authentication, history and file APIs through Gateway."""
    script = APP_CLIENT + "\nstate = " + repr(state) + "\ntoken = login()\n"
    if verify:
        script += r"""
assert api("GET", "/me", token=token)["id"] == state["alice"]
assert api("GET", "/users/" + state["alice"] + "/avatar", token=token) == AVATAR
assert any(chat["id"] == state["chat"] for chat in api("GET", "/chats", token=token))
messages = api("GET", "/chats/" + state["chat"] + "/messages", token=token)
message = next(item for item in messages if item["id"] == state["message"])
assert message["body"] == "message-api-before"
assert message["attachment_file_ids"] == [state["file"]]
assert api("GET", "/files/" + state["file"], token=token) == b"attachment-api-before"
"""
    else:
        script += r"""
api("PATCH", "/chats/" + state["chat"] + "/messages/" + state["message"],
    {"body":"message-api-after"}, token)
api("DELETE", "/me/avatar", token=token)
"""
    python_in(project, script)


@pytest.mark.parametrize("application", [False, True], ids=["storage", "backend-api"])
def test_real_storage_roundtrip(application):
    """Recover databases, roles, attachments, filer metadata and JetStream state."""
    assert os.geteuid() == 0, "Test runner needs root to preserve numeric ownership"
    if application and os.environ.get("TELEMAX_APP_TESTS") != "1":
        pytest.skip("build the four backend probe images and set TELEMAX_APP_TESTS=1")
    base = Path(os.environ["TELEMAX_TEST_ROOT"]).resolve()
    assert base.is_dir() and base != Path("/")
    root = base / ("roundtrip-" + uuid4().hex)
    root.mkdir(mode=0o700)
    repo = root / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "VERSION").write_text("restore-integration-fixture\n")
    project = "tmtest-" + uuid4().hex
    path = repo / "deploy/docker-compose.yml"
    pgdata = root / "source-postgres"
    pgdata.mkdir()
    files = root / "source-files"
    files.mkdir()
    tls = root / "source-tls"
    (tls / "archive").mkdir(parents=True)
    (tls / "live").mkdir()
    (tls / "archive/cert.pem").write_text("fixture-certificate")
    (tls / "live/cert.pem").symlink_to("../archive/cert.pem")
    services = {
        "db": {
            "image": "postgres:17-alpine",
            "environment": {
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD": "fixture-only$$not-interpolated",
            },
            "volumes": [
                {
                    "type": "bind",
                    "source": str(pgdata),
                    "target": "/var/lib/postgresql/data",
                }
            ],
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                "interval": "1s",
                "retries": 60,
            },
        },
        "nats": {
            "image": "nats:2-alpine",
            "command": ["-js", "-m", "8222"],
            "healthcheck": {
                "test": ["CMD", "wget", "-qO-", "http://localhost:8222/healthz"],
                "interval": "1s",
                "retries": 60,
            },
        },
        "seaweedfs": {
            "image": "chrislusf/seaweedfs:latest",
            "command": [
                "server",
                "-dir=/data",
                "-filer",
                "-master.volumeSizeLimitMB=1",
            ],
            "volumes": [{"type": "bind", "source": str(files), "target": "/data"}],
            "healthcheck": {
                "test": ["CMD", "wget", "-qO-", "http://127.0.0.1:8888/"],
                "interval": "1s",
                "retries": 60,
            },
        },
    }
    for name, database in zip(
        ("identity", "communication", "file-orchestrator"), DATABASES, strict=True
    ):
        services[name] = {
            "image": "python:3.12-slim",
            "command": ["sleep", "infinity"],
            "environment": {"POSTGRES_DB": database, "POSTGRES_HOST": "db"},
            "depends_on": {"db": {"condition": "service_healthy"}},
            "volumes": [
                {
                    "type": "bind",
                    "source": str(tls),
                    "target": "/fixture-tls",
                    "read_only": True,
                }
            ],
        }
        if application:
            services[name].update(
                {
                    "image": f"telemax-maintenance-probe/{name}:local",
                    "environment": {
                        "POSTGRES_DB": database,
                        "POSTGRES_USER": "postgres",
                        "POSTGRES_PASSWORD": "fixture-only$$not-interpolated",
                        "JWT_SECRET": "fixture-restore-secret-" * 4,
                        "SUPERUSER_PASSWORD": "fixture-admin-password",
                    },
                    "healthcheck": {
                        "test": [
                            "CMD",
                            "python",
                            "-c",
                            "import urllib.request; urllib.request.urlopen('http://localhost:8000/health/db')",
                        ],
                        "interval": "2s",
                        "retries": 60,
                    },
                    "depends_on": {
                        "db": {"condition": "service_healthy"},
                        "nats": {"condition": "service_healthy"},
                        "seaweedfs": {"condition": "service_healthy"},
                    },
                }
            )
            services[name].pop("command")
    if application:
        services["api-gateway"] = {
            "image": "telemax-maintenance-probe/api-gateway:local",
            "environment": {"JWT_SECRET": "fixture-restore-secret-" * 4},
            "depends_on": {
                name: {"condition": "service_healthy"}
                for name in ("identity", "communication", "file-orchestrator")
            },
            "healthcheck": {
                "test": [
                    "CMD",
                    "python",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://localhost:8000/docs')",
                ],
                "interval": "2s",
                "retries": 60,
            },
        }
    path.write_text(
        json.dumps({"services": services, "networks": {"default": {"internal": True}}})
    )
    config_path = root / "maintenance.toml"
    config_path.write_text(
        "\n".join(
            [
                f'deployment = "{project}"',
                f'repo_root = "{repo}"',
                f'state_dir = "{root / "state"}"',
                "[backup]",
                f'destination = "{root / "backups"}"',
                'compose_files = ["deploy/docker-compose.yml"]',
                "databases = " + json.dumps(DATABASES),
                "minimum_free_bytes = 1048576",
                "start_timeout_seconds = 120",
                "stop_timeout_seconds = 2",
            ]
        )
    )
    runner = Runner(Config.load(config_path))
    adapter = Docker(runner.config)
    restore = None
    try:
        compose(
            project, path, "up", "--detach", "--wait", "--wait-timeout", "120", "db"
        )
        source_pg = adapter.inspect([service_id(project, "db")])[0]
        adapter.postgres(
            source_pg,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=postgres",
                "--set=ON_ERROR_STOP=1",
                "--command=CREATE ROLE fixture_reader LOGIN PASSWORD 'fixture-secret';",
            ],
        )
        for database, table in zip(
            DATABASES, ("users", "messages", "files"), strict=True
        ):
            adapter.postgres(source_pg, ["createdb", database])
            if application:
                continue
            adapter.postgres(
                source_pg,
                [
                    "psql",
                    "--no-psqlrc",
                    f"--dbname={database}",
                    "--set=ON_ERROR_STOP=1",
                    f"--command=CREATE TABLE {table}"
                    "(id integer PRIMARY KEY, body text); "
                    f"INSERT INTO {table} VALUES (1, 'before-backup'); "
                    f"GRANT SELECT ON {table} TO fixture_reader;",
                ],
            )
        compose(project, path, "up", "--detach", "--wait", "--wait-timeout", "120")
        assert python_in(project, SEED_STORAGE).strip() == b"storage-seeded"
        state = json.loads(python_in(project, APP_SEED)) if application else None
        backup = runner.start(OperationKind.BACKUP, background=False)
        assert backup.status == Status.SUCCEEDED, runner.store.logs(backup.id)
        # Change source after backup: target must contain the old consistent snapshot.
        if application:
            app_probe(project, state, verify=False)
        else:
            adapter.postgres(
                source_pg,
                [
                    "psql",
                    "--no-psqlrc",
                    "--dbname=telemax_communication",
                    "--command=UPDATE messages SET body='after-backup'",
                ],
            )
        restore = runner.start(
            OperationKind.RESTORE,
            background=False,
            backup_id=backup.id,
            confirmation=project,
        )
        if restore.status != Status.SUCCEEDED:
            # Fixture-only diagnostics; production journals keep raw stderr private.
            database = service_id(restore.restore_project, "db")
            logs = subprocess.run(
                ["docker", "logs", database], capture_output=True, timeout=30
            )
            pytest.fail(
                runner.store.logs(restore.id)
                + "\nPostgreSQL fixture logs:\n"
                + (logs.stdout + logs.stderr).decode(errors="replace")
            )
        target_path = root / "state/restores" / restore.id / "compose.json"
        assert not any(
            item["State"]["Running"]
            for item in adapter.inspect([service_id(restore.restore_project, "db")])
        )
        # Explicitly start only after restore completed. No test host ports exist.
        compose(
            restore.restore_project,
            target_path,
            "up",
            "--detach",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "120",
        )
        target_pg = adapter.inspect([service_id(restore.restore_project, "db")])[0]
        for database, table in zip(
            DATABASES, ("users", "messages", "files"), strict=True
        ):
            if application:
                break
            data = adapter.postgres(
                target_pg,
                [
                    "psql",
                    "--no-psqlrc",
                    f"--dbname={database}",
                    "-At",
                    f"--command=SELECT body FROM {table} WHERE id=1",
                ],
            )
            assert data.strip() == b"before-backup"
        assert (
            adapter.postgres(
                target_pg,
                [
                    "psql",
                    "--no-psqlrc",
                    "--dbname=postgres",
                    "-At",
                    "--command=SELECT rolname FROM pg_roles "
                    "WHERE rolname='fixture_reader'",
                ],
            ).strip()
            == b"fixture_reader"
        )
        check_storage = (
            CHECK_STORAGE.replace("== 1, state", ">= 1, state")
            if application
            else CHECK_STORAGE
        )
        assert (
            python_in(restore.restore_project, check_storage).strip()
            == b"storage-restored"
        )
        if application:
            app_probe(restore.restore_project, state, verify=True)
        assert (
            python_in(
                restore.restore_project,
                "from pathlib import Path\n"
                'assert Path("/fixture-tls/live/cert.pem").read_text() '
                '== "fixture-certificate"\n',
            )
            == b""
        )
        original = adapter.postgres(
            source_pg,
            [
                "psql",
                "--no-psqlrc",
                "--dbname=telemax_communication",
                "-At",
                "--command=SELECT body FROM messages "
                + (f"WHERE id='{state['message']}'" if application else "WHERE id=1"),
            ],
        )
        assert original.strip() == (
            b"message-api-after" if application else b"after-backup"
        )
        for project_name in (project, restore.restore_project):
            ids = (
                command(
                    "ps",
                    "--all",
                    "--quiet",
                    "--filter",
                    f"label=com.docker.compose.project={project_name}",
                )
                .decode()
                .split()
            )
            assert all(
                not item["HostConfig"]["PortBindings"] for item in adapter.inspect(ids)
            )
    finally:
        # These exact projects were created here; no other containers are selected.
        if restore is not None:
            target_path = root / "state/restores" / restore.id / "compose.json"
            if target_path.is_file():
                compose(restore.restore_project, target_path, "down", "--volumes")
        compose(project, path, "down", "--volumes")
