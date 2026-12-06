"""Tests for the Web Push subscription HTTP endpoints."""

from uuid import uuid4

from httpx import AsyncClient


async def test_vapid_public_key_is_stable_across_calls(client: AsyncClient):
    """The VAPID public key is generated once and stays the same afterward."""
    first = await client.get(
        "/push/vapid-public-key", headers={"X-User-Id": str(uuid4())}
    )
    second = await client.get(
        "/push/vapid-public-key", headers={"X-User-Id": str(uuid4())}
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["public_key"] == second.json()["public_key"]
    # A P-256 uncompressed point is 65 bytes -> 87 base64url chars (no padding).
    assert len(first.json()["public_key"]) == 87


async def test_register_subscription(client: AsyncClient, db_session_maker):
    """Registering a subscription persists it for the calling user."""
    user_id = str(uuid4())
    resp = await client.post(
        "/push/subscriptions",
        json={
            "endpoint": "https://push.example.com/abc123",
            "keys": {"p256dh": "p256dh-value", "auth": "auth-value"},
            "user_agent": "Mozilla/5.0",
        },
        headers={"X-User-Id": user_id},
    )
    assert resp.status_code == 204

    from sqlalchemy import select

    from app.push.models import PushSubscription

    async with db_session_maker() as db:
        result = await db.execute(
            select(PushSubscription).where(PushSubscription.user_id == user_id)
        )
        rows = result.scalars().all()
    assert len(rows) == 1
    assert rows[0].endpoint == "https://push.example.com/abc123"
    assert rows[0].p256dh_key == "p256dh-value"


async def test_registering_same_endpoint_again_updates_keys_not_duplicates(
    client: AsyncClient, db_session_maker
):
    """Re-subscribing the same browser endpoint upserts, never duplicates."""
    user_id = str(uuid4())
    payload = {
        "endpoint": "https://push.example.com/same",
        "keys": {"p256dh": "old-key", "auth": "old-auth"},
    }
    await client.post(
        "/push/subscriptions", json=payload, headers={"X-User-Id": user_id}
    )
    payload["keys"] = {"p256dh": "new-key", "auth": "new-auth"}
    await client.post(
        "/push/subscriptions", json=payload, headers={"X-User-Id": user_id}
    )

    from sqlalchemy import select

    from app.push.models import PushSubscription

    async with db_session_maker() as db:
        result = await db.execute(
            select(PushSubscription).where(
                PushSubscription.endpoint == "https://push.example.com/same"
            )
        )
        rows = result.scalars().all()
    assert len(rows) == 1
    assert rows[0].p256dh_key == "new-key"


async def test_unregister_subscription_removes_it(
    client: AsyncClient, db_session_maker
):
    """Unregistering by endpoint removes the subscription."""
    user_id = str(uuid4())
    endpoint = "https://push.example.com/gone"
    await client.post(
        "/push/subscriptions",
        json={"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}},
        headers={"X-User-Id": user_id},
    )
    resp = await client.request(
        "DELETE",
        "/push/subscriptions",
        json={"endpoint": endpoint},
        headers={"X-User-Id": user_id},
    )
    assert resp.status_code == 204

    from sqlalchemy import select

    from app.push.models import PushSubscription

    async with db_session_maker() as db:
        result = await db.execute(
            select(PushSubscription).where(PushSubscription.endpoint == endpoint)
        )
        assert result.scalars().all() == []


async def test_unregister_unknown_endpoint_is_a_no_op(client: AsyncClient):
    """Unregistering an endpoint nobody registered just succeeds quietly."""
    resp = await client.request(
        "DELETE",
        "/push/subscriptions",
        json={"endpoint": "https://push.example.com/never-existed"},
        headers={"X-User-Id": str(uuid4())},
    )
    assert resp.status_code == 204


async def test_unregister_scoped_to_caller(client: AsyncClient, db_session_maker):
    """A user can't unregister another user's subscription."""
    owner_id = str(uuid4())
    endpoint = "https://push.example.com/owned"
    await client.post(
        "/push/subscriptions",
        json={"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}},
        headers={"X-User-Id": owner_id},
    )

    other_id = str(uuid4())
    resp = await client.request(
        "DELETE",
        "/push/subscriptions",
        json={"endpoint": endpoint},
        headers={"X-User-Id": other_id},
    )
    assert resp.status_code == 204  # no-op, not an error

    from sqlalchemy import select

    from app.push.models import PushSubscription

    async with db_session_maker() as db:
        result = await db.execute(
            select(PushSubscription).where(PushSubscription.endpoint == endpoint)
        )
        assert len(result.scalars().all()) == 1
