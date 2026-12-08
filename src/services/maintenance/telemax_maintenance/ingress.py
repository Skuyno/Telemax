"""Serve a maintenance response with the existing nginx image and TLS material."""

import io
import json
import os
import re
import tarfile

from telemax_maintenance.bundle import digest
from telemax_maintenance.errors import MaintenanceError
from telemax_maintenance.store import _atomic_json

LABEL = "io.telemax.maintenance.operation"


def server_blocks(text: str) -> str:
    """Copy listen/TLS settings into servers that cannot proxy or rewrite traffic.

    Comments and quoted braces are respected. Original routing, includes and
    error_page directives never participate in maintenance request handling.
    """
    lexer = re.compile(
        r"""\s+|\#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{};]|(?:\\.|[^\s{};\#"'])+"""
    )
    tokens = [
        match.group()
        for match in lexer.finditer(text)
        if not match.group().isspace() and not match.group().startswith("#")
    ]
    position = 0

    def block(nested=False):
        nonlocal position
        result, header = [], []
        while position < len(tokens):
            value = tokens[position]
            position += 1
            if value == "}":
                if not nested or header:
                    raise MaintenanceError("Unsupported nginx block syntax")
                return result
            if value == ";":
                if not header:
                    raise MaintenanceError("Unsupported empty nginx directive")
                result.append((header, None))
                header = []
            elif value == "{":
                if not header:
                    raise MaintenanceError("Unsupported nginx block")
                result.append((header, block(True)))
                header = []
            else:
                header.append(value)
        if nested or header:
            raise MaintenanceError("Incomplete nginx configuration")
        return result

    servers = []
    for header, children in block():
        if header[0] == "include":
            raise MaintenanceError(
                "External nginx server includes need manual maintenance setup"
            )
        if header != ["server"] or children is None:
            continue
        settings = [
            " ".join(parts) + ";"
            for parts, body in children
            if body is None
            and (
                parts[0] in ("listen", "server_name", "http2")
                or parts[0].startswith("ssl_")
            )
        ]
        servers.append(
            "server {\n"
            + "\n".join(settings)
            + (
                "\ndefault_type text/html; add_header Retry-After 60 always; "
                'return 503 "<html><meta charset=utf-8><title>Telemax</title>'
                "<h1>Telemax: maintenance in progress</h1>"
                '<p>Please retry shortly.</p></html>";\n}'
            )
        )
    if not servers:
        raise MaintenanceError("No nginx server blocks found")
    return "\n".join(servers)


class Ingress:
    """A separate container owns public ports while original nginx stays stopped."""

    def __init__(self, context, docker, inventory, root):
        """Copy and validate the current server configuration before downtime."""
        self.context, self.docker = context, docker
        self.name = "tmmaintenance-" + context.operation.id.replace("-", "")
        self.nginx = inventory.container(context.store.config.update.nginx_service)
        config_path = context.store.config.update.nginx_config
        raw = docker.call(["cp", f"{self.nginx['Id']}:{config_path}", "-"])
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            members = archive.getmembers()
            if (
                len(members) != 1
                or not members[0].isfile()
                or members[0].size > 1_048_576
            ):
                raise MaintenanceError("Unsupported nginx server configuration")
            text = archive.extractfile(members[0]).read().decode("utf-8")
        path = root / "maintenance.conf"
        path.write_text(
            "error_log /dev/stderr; pid /tmp/telemax-nginx.pid;\n"
            "events { worker_connections 1024; }\nhttp { access_log off;\n"
            + server_blocks(text)
            + "\n}\n",
            encoding="utf-8",
        )
        path.chmod(0o600)
        uid = int(docker.call(["exec", self.nginx["Id"], "id", "-u"]).strip())
        gid = int(docker.call(["exec", self.nginx["Id"], "id", "-g"]).strip())
        os.chown(path, uid, gid)
        self.arguments = [
            "--network",
            "none",
            "--no-healthcheck",
            "--user",
            f"{uid}:{gid}",
            "--entrypoint",
            "nginx",
            "--label",
            f"{LABEL}={context.operation.id}",
        ]
        for mount in self.nginx.get("Mounts", []):
            if mount["Destination"] == "/etc/nginx/nginx.conf":
                continue
            self.arguments += [
                "--mount",
                f"type=bind,src={mount['Source']},dst={mount['Destination']},readonly",
            ]
        self.arguments += [
            "--mount",
            f"type=bind,src={path},dst=/etc/nginx/nginx.conf,readonly",
        ]
        docker.call(
            [
                "run",
                "--rm",
                "--pull",
                "never",
                *self.arguments,
                self.nginx["Image"],
                "-t",
            ]
        )
        _atomic_json(
            root / "ingress.json",
            {
                "name": self.name,
                "nginx": self.nginx,
                "arguments": self.arguments,
                "config_sha256": digest(path),
            },
        )

    def start(self):
        """Acquire nginx's exact host bindings after the old ingress is stopped."""
        ids = (
            self.docker.call(
                ["ps", "--all", "--quiet", "--filter", f"name=^/{self.name}$"]
            )
            .decode()
            .split()
        )
        if ids:
            item = self.docker.inspect(ids)[0]
            if (
                len(ids) != 1
                or item["Config"]["Labels"].get(LABEL) != self.context.operation.id
            ):
                raise MaintenanceError("Foreign maintenance container")
            self.docker.call(["start", item["Id"]])
            self.docker.wait_ready(item["Id"])
            return
        ports = []
        for container_port, bindings in self.nginx["HostConfig"][
            "PortBindings"
        ].items():
            for binding in bindings or []:
                host = binding.get("HostIp") or "0.0.0.0"
                if ":" in host:
                    host = f"[{host}]"
                ports += ["--publish", f"{host}:{binding['HostPort']}:{container_port}"]
        if not ports:
            raise MaintenanceError("nginx has no public port bindings")
        self.docker.call(
            [
                "run",
                "--detach",
                "--pull",
                "never",
                "--name",
                self.name,
                "--restart",
                "unless-stopped",
                *ports,
                *self.arguments,
                self.nginx["Image"],
                "-g",
                "daemon off;",
            ]
        )
        self.docker.wait_ready(self.name)

    def stop(self):
        """Never remove a container unless its operation ownership is verified."""
        stop_ingress(self.context, self.docker)


def ensure_ingress(context, docker, root):
    """Recreate only the operation's saved maintenance ingress after a crash."""
    saved = json.loads((root / "ingress.json").read_text())
    if (
        saved["name"] != "tmmaintenance-" + context.operation.id.replace("-", "")
        or digest(root / "maintenance.conf") != saved["config_sha256"]
    ):
        raise MaintenanceError("Invalid maintenance ingress intent")
    proxy = Ingress.__new__(Ingress)
    proxy.context, proxy.docker = context, docker
    proxy.name, proxy.nginx, proxy.arguments = (
        saved["name"],
        saved["nginx"],
        saved["arguments"],
    )
    proxy.start()


def stop_ingress(context, docker):
    """Recoverable fixed-name removal of this operation's maintenance container."""
    name = "tmmaintenance-" + context.operation.id.replace("-", "")
    ids = (
        docker.call(
            ["ps", "--all", "--quiet", "--no-trunc", "--filter", f"name=^/{name}$"]
        )
        .decode()
        .split()
    )
    if not ids:
        return
    item = docker.inspect(ids)[0]
    if len(ids) != 1 or item["Config"]["Labels"].get(LABEL) != context.operation.id:
        raise MaintenanceError("Foreign maintenance container")
    docker.call(["stop", "--time", "10", item["Id"]])
    docker.call(["rm", item["Id"]])
