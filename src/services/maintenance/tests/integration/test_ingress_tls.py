"""Real HTTP/HTTPS 503 verification with disposable certificates and loopback ports."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telemax_maintenance.config import BackupConfig, Config, UpdateConfig
from telemax_maintenance.docker import Docker
from telemax_maintenance.ingress import Ingress

pytestmark = pytest.mark.skipif(
    os.environ.get("TELEMAX_DOCKER_TESTS") != "1" or sys.platform != "linux",
    reason="opt-in disposable Linux nginx TLS verification",
)


def command(*args):
    """Operate only on explicitly named fixture resources with a bounded wait."""
    result = subprocess.run(args, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def test_maintenance_retains_https_and_cannot_proxy_to_candidate():
    """Both protocols return 503 using copied TLS directives, not old error routes."""
    base = Path(os.environ["TELEMAX_TEST_ROOT"]).resolve()
    assert base.is_dir() and base != Path("/") and os.geteuid() == 0
    root = base / ("tls-" + uuid4().hex)
    root.mkdir(mode=0o700)
    operation_id = str(uuid4())
    name = "tmtls-" + uuid4().hex
    port = 61000 + int(uuid4().hex[:4], 16) % 1000
    command(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(root / "key.pem"),
        "-out",
        str(root / "cert.pem"),
        "-days",
        "1",
        "-subj",
        "/CN=localhost",
    )
    servers = []
    for listen in ("80", "443 ssl"):
        servers.append(
            "server # brace after comment\n{ listen " + listen + "; "
            "ssl_certificate /certs/cert.pem; ssl_certificate_key /certs/key.pem; "
            "error_page 503 = /hidden; location /hidden { return 200 candidate; } "
            "location / { return 200 original; } }"
        )
    (root / "default.conf").write_text("\n".join(servers))
    config = Config(
        root / "config.toml",
        "tls-fixture",
        root,
        root / "state",
        BackupConfig(root / "backups", (), ("unused",)),
        UpdateConfig.load({}),
    )
    docker = Docker(config)
    proxy = None
    try:
        command(
            "docker",
            "run",
            "--detach",
            "--pull",
            "missing",
            "--name",
            name,
            "--publish",
            f"127.0.0.1:{port}:80",
            "--publish",
            f"127.0.0.1:{port + 1}:443",
            "--mount",
            f"type=bind,src={root},dst=/certs,readonly",
            "--mount",
            f"type=bind,src={root / 'default.conf'},"
            "dst=/etc/nginx/conf.d/default.conf,readonly",
            "nginx:alpine",
        )
        docker.wait_ready(name)
        original = docker.inspect([name])[0]
        context = SimpleNamespace(
            store=SimpleNamespace(config=config),
            operation=SimpleNamespace(id=operation_id),
        )
        inventory = SimpleNamespace(container=lambda _: original)
        proxy = Ingress(context, docker, inventory, root)
        command("docker", "stop", "--time", "5", name)
        proxy.start()
        for url in ("http://127.0.0.1/", "https://127.0.0.1/"):
            response = subprocess.run(
                [
                    "docker",
                    "exec",
                    proxy.name,
                    "wget",
                    "-S",
                    "--spider",
                    "--no-check-certificate",
                    url,
                ],
                capture_output=True,
                timeout=20,
            )
            assert b"503" in response.stderr and response.returncode != 0
        payload = (root / "maintenance.conf").read_text()
        assert "candidate" not in payload and "error_page" not in payload
        assert "ssl_certificate /certs/cert.pem" in payload
    finally:
        if proxy:
            proxy.stop()
        if command(
            "docker", "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"
        ).strip():
            command("docker", "rm", "--force", name)
        shutil.rmtree(root)
