"""Data access layer for Web Push subscriptions."""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.push.models import PushSubscription, VapidKeyPair


async def upsert_subscription(
    db: AsyncSession,
    user_id: UUID,
    endpoint: str,
    p256dh_key: str,
    auth_key: str,
    user_agent: str | None,
) -> None:
    """Create a subscription, or refresh its keys if the endpoint already exists.

    Args:
        db: Async database session.
        user_id: Id of the user this subscription belongs to.
        endpoint: The browser's unique push endpoint URL.
        p256dh_key: The subscription's p256dh public key (base64url).
        auth_key: The subscription's auth secret (base64url).
        user_agent: The browser's user agent string, for diagnostics.
    """
    statement = (
        pg_insert(PushSubscription)
        .values(
            user_id=user_id,
            endpoint=endpoint,
            p256dh_key=p256dh_key,
            auth_key=auth_key,
            user_agent=user_agent,
        )
        .on_conflict_do_update(
            index_elements=["endpoint"],
            set_={
                "user_id": user_id,
                "p256dh_key": p256dh_key,
                "auth_key": auth_key,
                "user_agent": user_agent,
            },
        )
    )
    await db.execute(statement)
    await db.commit()


async def delete_subscription(db: AsyncSession, user_id: UUID, endpoint: str) -> None:
    """Remove a user's subscription by endpoint. No-op if it doesn't exist.

    Args:
        db: Async database session.
        user_id: Id of the user the subscription must belong to.
        endpoint: The push endpoint URL to remove.
    """
    await db.execute(
        delete(PushSubscription).where(
            PushSubscription.user_id == user_id,
            PushSubscription.endpoint == endpoint,
        )
    )
    await db.commit()


async def delete_subscription_by_endpoint(db: AsyncSession, endpoint: str) -> None:
    """Remove a subscription by endpoint alone, regardless of owner.

    Used when a push service reports the endpoint as gone (404/410) —
    at delivery time the dispatcher only has the endpoint, not necessarily
    a trusted caller-asserted user_id.

    Args:
        db: Async database session.
        endpoint: The push endpoint URL to remove.
    """
    await db.execute(
        delete(PushSubscription).where(PushSubscription.endpoint == endpoint)
    )
    await db.commit()


async def list_subscriptions_for_user(
    db: AsyncSession, user_id: UUID
) -> list[PushSubscription]:
    """List every subscription registered for a user.

    Args:
        db: Async database session.
        user_id: Id of the user.

    Returns:
        list[PushSubscription]: All of the user's subscriptions.
    """
    result = await db.execute(
        select(PushSubscription).where(PushSubscription.user_id == user_id)
    )
    return list(result.scalars().all())


async def get_vapid_key_pair(db: AsyncSession) -> VapidKeyPair | None:
    """Get the service's VAPID key pair, if it's already been generated.

    Args:
        db: Async database session.

    Returns:
        VapidKeyPair | None: The singleton key pair row, or None on first run.
    """
    return await db.get(VapidKeyPair, 1)


async def create_vapid_key_pair(
    db: AsyncSession, private_key_pem: str, public_key_b64: str
) -> VapidKeyPair:
    """Persist a freshly generated VAPID key pair as the singleton row.

    Args:
        db: Async database session.
        private_key_pem: PEM-encoded private key.
        public_key_b64: base64url-encoded uncompressed public key point.

    Returns:
        VapidKeyPair: The created row.
    """
    row = VapidKeyPair(
        id=1, private_key_pem=private_key_pem, public_key_b64=public_key_b64
    )
    db.add(row)
    await db.commit()
    return row
