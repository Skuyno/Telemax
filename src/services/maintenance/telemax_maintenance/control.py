"""Host-only HTTP over a Unix socket; the public administration service checks roles."""

import json
import os
import re
import signal
import socket
import socketserver
import stat
import threading
from http.server import BaseHTTPRequestHandler
from uuid import UUID

from telemax_maintenance.errors import MaintenanceError, OperationBusy, RecoveryRequired
from telemax_maintenance.models import OperationKind
from telemax_maintenance.releases import availability


def dispatch(runner, method, path, body=None):
    """Expose a fixed, narrow protocol: no shell, path, repository or restore input."""
    if method == "GET" and path == "/releases":
        return 200, availability(runner.config)
    if method == "POST" and path == "/operations":
        if not isinstance(body, dict) or set(body) - {
            "kind",
            "release_id",
            "expected_commit",
            "confirm_deployment",
        }:
            raise MaintenanceError("Invalid operation request")
        kind = body.get("kind")
        if (
            kind not in ("backup", "update")
            or body.get("confirm_deployment") != runner.config.deployment
        ):
            raise MaintenanceError("Allowed operation and exact confirmation required")
        if kind == "backup" and set(body) != {"kind", "confirm_deployment"}:
            raise MaintenanceError("Unexpected backup parameters")
        if kind == "update" and (
            set(body) != {"kind", "release_id", "expected_commit", "confirm_deployment"}
            or not isinstance(body["expected_commit"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", body["expected_commit"])
        ):
            raise MaintenanceError("Update requires the exact displayed release commit")
        operation = runner.start(
            OperationKind(kind),
            confirmation=body["confirm_deployment"] if kind == "update" else None,
            release_id=body.get("release_id"),
            expected_commit=body.get("expected_commit"),
        )
        return 202, operation.to_dict()
    if method == "GET" and path == "/operations/latest":
        runner.store.verify()
        records = runner.store.records()
        return 200, records[-1].to_dict() if records else None
    match = re.fullmatch(r"/operations/([0-9a-f-]{36})(/logs)?", path)
    if method == "GET" and match:
        operation_id = str(UUID(match[1]))
        runner.store.verify()
        if match[2]:
            # Return structured events, not a filesystem path or raw worker stderr.
            return 200, [
                json.loads(line)
                for line in runner.store.logs(operation_id).splitlines()
            ][-500:]
        return 200, runner.store.get(operation_id).to_dict()
    return 404, {"detail": "Unknown maintenance resource"}


def handler(runner):
    """Create a stdlib HTTP handler with bounded body sizes and generic failures."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            try:
                self.connection.settimeout(20)
                body = None
                if self.command == "POST":
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 4096:
                        raise MaintenanceError("Invalid request size")
                    body = json.loads(self.rfile.read(length))
                status, result = dispatch(runner, self.command, self.path, body)
            except (OperationBusy, RecoveryRequired):
                status, result = (
                    409,
                    {"detail": "Maintenance is busy or requires operator recovery"},
                )
            except (MaintenanceError, ValueError):
                status, result = (
                    400,
                    {"detail": "Maintenance request rejected; inspect operator CLI"},
                )
            except Exception:
                status, result = 503, {"detail": "Maintenance is unavailable"}
            payload = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = handle_request
        do_POST = handle_request

    return Handler


def serve(runner):
    """Listen solely on a private socket; never unlink an unknown existing socket."""
    if os.name != "posix":
        raise MaintenanceError("The control socket requires Linux")
    runner.store.prepare()
    # Serve startup does not recover or acknowledge jobs implicitly.
    from telemax_maintenance.locking import deployment_lock

    if (runner.store.root / "deployment.json").exists():
        runner.store.verify()  # Readers can restart while a worker owns the job lock.
    else:
        with deployment_lock(runner.store.lock_path):
            runner.store.bind()
    directory = runner.config.state_dir / "control"
    directory.mkdir(mode=0o750, exist_ok=True)
    directory.chmod(0o750)
    path = directory / "maintenance.sock"

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        address_family = socket.AF_UNIX

        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(20)
            return connection, address

    with deployment_lock(runner.config.state_dir / "control.lock"):
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise MaintenanceError("Unexpected control socket owner or type")
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(0.5)
                try:
                    client.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()  # Same-owner stale socket, under the server lock.
                else:
                    raise MaintenanceError("Control socket is already active")
        with Server(str(path), handler(runner)) as server:
            identity = path.stat().st_ino
            os.chmod(path, 0o660)
            previous_handler = None
            if threading.current_thread() is threading.main_thread():

                def terminate(*_):
                    raise SystemExit(0)

                previous_handler = signal.signal(signal.SIGTERM, terminate)
            try:
                server.serve_forever(poll_interval=0.5)
            finally:
                if previous_handler is not None:
                    signal.signal(signal.SIGTERM, previous_handler)
                if path.exists() and path.stat().st_ino == identity:
                    path.unlink()
