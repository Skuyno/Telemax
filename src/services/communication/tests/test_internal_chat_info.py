"""Tests for internal, no-membership-check chat info/settings lookups.

Used by the notifications service, which acts on a background NATS event
with no logged-in user to scope a normal request by.
"""

from uuid import uuid4

from httpx import AsyncClient


async def test_get_chat_info_for_a_direct_chat(client: AsyncClient):
    """A direct chat has no title/avatar, both come back null."""
    user_a, user_b = str(uuid4()), str(uuid4())
    resp = await client.post(
        "/chats/direct", json={"peer_user_id": user_b}, headers={"X-User-Id": user_a}
    )
    chat_id = resp.json()["id"]

    info = await client.get(f"/internal/chats/{chat_id}")
    assert info.status_code == 200
    body = info.json()
    assert body["type"] == "direct"
    assert body["title"] is None
    assert body["avatar_url"] is None


async def test_get_chat_info_for_a_group_chat_includes_title(client: AsyncClient):
    """A group chat's title (and avatar_url, once set) comes through."""
    owner = str(uuid4())
    resp = await client.post(
        "/chats/group",
        json={"title": "Team Chat"},
        headers={"X-User-Id": owner},
    )
    chat_id = resp.json()["id"]

    info = await client.get(f"/internal/chats/{chat_id}")
    assert info.status_code == 200
    assert info.json()["title"] == "Team Chat"
    assert info.json()["avatar_url"] is None


async def test_get_chat_info_requires_no_membership(client: AsyncClient):
    """The internal lookup doesn't check the caller's own membership at all."""
    owner = str(uuid4())
    resp = await client.post(
        "/chats/group", json={"title": "Private"}, headers={"X-User-Id": owner}
    )
    chat_id = resp.json()["id"]

    # No X-User-Id header at all — internal endpoints don't require one.
    info = await client.get(f"/internal/chats/{chat_id}")
    assert info.status_code == 200


async def test_get_chat_info_404s_for_an_unknown_chat(client: AsyncClient):
    """A chat id that doesn't exist returns 404, not an empty success."""
    resp = await client.get(f"/internal/chats/{uuid4()}")
    assert resp.status_code == 404


async def test_get_chat_notification_settings_defaults_to_not_muted(
    client: AsyncClient,
):
    """A user who never touched settings for this chat isn't muted."""
    user_a, user_b = str(uuid4()), str(uuid4())
    resp = await client.post(
        "/chats/direct", json={"peer_user_id": user_b}, headers={"X-User-Id": user_a}
    )
    chat_id = resp.json()["id"]

    info = await client.get(f"/internal/chats/{chat_id}/settings/{user_a}")
    assert info.status_code == 200
    assert info.json()["notifications_muted"] is False


async def test_get_chat_notification_settings_reflects_a_mute(client: AsyncClient):
    """A chat the user actually muted reports notifications_muted=True."""
    user_a, user_b = str(uuid4()), str(uuid4())
    resp = await client.post(
        "/chats/direct", json={"peer_user_id": user_b}, headers={"X-User-Id": user_a}
    )
    chat_id = resp.json()["id"]
    await client.patch(
        f"/chats/{chat_id}/settings",
        json={"notifications_muted": True},
        headers={"X-User-Id": user_a},
    )

    info = await client.get(f"/internal/chats/{chat_id}/settings/{user_a}")
    assert info.json()["notifications_muted"] is True

    # The other participant never muted it — unaffected.
    other_info = await client.get(f"/internal/chats/{chat_id}/settings/{user_b}")
    assert other_info.json()["notifications_muted"] is False
