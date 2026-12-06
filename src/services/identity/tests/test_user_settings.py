"""Tests for user settings — self-service and the internal lookup."""

from uuid import uuid4

from httpx import AsyncClient

from app.users import repository as users_repository
from app.users.security import hash_password


async def _create_account(db_session_maker, username: str | None = None):
    """Insert a plain user account directly, bypassing the API."""
    async with db_session_maker() as db:
        user = await users_repository.create_user(
            db,
            username=username or f"user-{uuid4().hex[:8]}",
            password_hash=hash_password("irrelevant-password1"),
            role="user",
        )
        return user.id


async def test_get_my_settings_creates_defaults_on_first_access(
    client: AsyncClient, db_session_maker
):
    """A user's settings default to notifications/calls enabled."""
    user_id = await _create_account(db_session_maker)

    resp = await client.get("/me/settings", headers={"X-User-Id": str(user_id)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["notifications_enabled"] is True
    assert body["accept_calls"] is True


async def test_update_my_settings_persists(client: AsyncClient, db_session_maker):
    """Patching notifications_enabled actually sticks."""
    user_id = await _create_account(db_session_maker)

    resp = await client.patch(
        "/me/settings",
        json={"notifications_enabled": False},
        headers={"X-User-Id": str(user_id)},
    )
    assert resp.status_code == 200
    assert resp.json()["notifications_enabled"] is False

    resp = await client.get("/me/settings", headers={"X-User-Id": str(user_id)})
    assert resp.json()["notifications_enabled"] is False


async def test_internal_get_user_settings_reflects_the_users_own_choice(
    client: AsyncClient, db_session_maker
):
    """The internal lookup (used by the notifications service) sees the real value."""
    user_id = await _create_account(db_session_maker)
    await client.patch(
        "/me/settings",
        json={"notifications_enabled": False},
        headers={"X-User-Id": str(user_id)},
    )

    resp = await client.get(f"/internal/users/{user_id}/settings")
    assert resp.status_code == 200
    assert resp.json()["notifications_enabled"] is False


async def test_internal_get_user_settings_creates_defaults_for_a_user_with_none(
    client: AsyncClient, db_session_maker
):
    """A user who never touched /me/settings still gets a sensible default."""
    user_id = await _create_account(db_session_maker)

    resp = await client.get(f"/internal/users/{user_id}/settings")
    assert resp.status_code == 200
    assert resp.json()["notifications_enabled"] is True
