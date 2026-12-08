"""Business logic for registering/unregistering Web Push subscriptions."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.push import repository as push_repository
from app.push import vapid
from app.push.schemas import RegisterPushSubscriptionRequest


async def register_subscription(
    db: AsyncSession, user_id: UUID, data: RegisterPushSubscriptionRequest
) -> None:
    """Register (or refresh) a user's Web Push subscription.

    Args:
        db: Async database session.
        user_id: Id of the user the subscription belongs to.
        data: The browser's subscription details.
    """
    await push_repository.upsert_subscription(
        db,
        user_id,
        data.endpoint,
        data.keys.p256dh,
        data.keys.auth,
        data.user_agent,
    )


async def unregister_subscription(
    db: AsyncSession, user_id: UUID, endpoint: str
) -> None:
    """Remove a user's Web Push subscription.

    Args:
        db: Async database session.
        user_id: Id of the user the subscription belongs to.
        endpoint: The push endpoint URL to remove.
    """
    await push_repository.delete_subscription(db, user_id, endpoint)


async def get_vapid_public_key(db: AsyncSession) -> str:
    """Get this service's VAPID public key.

    Args:
        db: Async database session.

    Returns:
        str: base64url-encoded uncompressed public key point.
    """
    return await vapid.get_vapid_public_key(db)
