"""Superuser-only maintenance API and exact release confirmation contracts."""

from unittest.mock import AsyncMock

import pytest

from app.maintenance import service


@pytest.mark.parametrize("role,status", [("user", 403), ("admin", 403), (None, 401)])
@pytest.mark.parametrize("path", ["/releases", "/operations/latest"])
async def test_maintenance_denies_non_superusers(
    client, seed_account, monkeypatch, role, status, path
):
    """Status reads and update discovery use the same superuser restriction."""
    from uuid import uuid4

    caller = seed_account(role) if role else str(uuid4())
    control = AsyncMock()
    monkeypatch.setattr(service, "request_control", control)
    response = await client.get(
        "/admin/maintenance" + path, headers={"X-User-Id": caller}
    )
    assert response.status_code == status
    control.assert_not_awaited()


async def test_superuser_can_submit_exact_update(client, seed_account, monkeypatch):
    """The public API forwards only the selected id, commit and confirmation."""
    caller = seed_account("superuser")
    body = {
        "kind": "update",
        "release_id": 42,
        "expected_commit": "a" * 40,
        "confirm_deployment": "telemax",
    }
    control = AsyncMock(return_value={"id": "job-id", "status": "queued"})
    monkeypatch.setattr(service, "request_control", control)
    result = await client.post(
        "/admin/maintenance/operations", json=body, headers={"X-User-Id": caller}
    )
    assert result.status_code == 202
    control.assert_awaited_once_with("POST", "/operations", body)


@pytest.mark.parametrize(
    "extra",
    [
        {"path": "/etc/passwd"},
        {"repository": "attacker/repo"},
        {"command": "shell"},
        {"kind": "restore"},
        {"expected_commit": "main"},
    ],
)
async def test_maintenance_rejects_arbitrary_input(
    client, seed_account, monkeypatch, extra
):
    """Unknown host input and unpinned versions never reach the control socket."""
    caller = seed_account("superuser")
    body = {
        "kind": "update",
        "release_id": 42,
        "expected_commit": "a" * 40,
        "confirm_deployment": "telemax",
        **extra,
    }
    control = AsyncMock()
    monkeypatch.setattr(service, "request_control", control)
    response = await client.post(
        "/admin/maintenance/operations", json=body, headers={"X-User-Id": caller}
    )
    assert response.status_code == 422
    control.assert_not_awaited()
