"""Routes for Web Push subscriptions."""

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_async_db, get_current_user_id
from app.push import service as push_service
from app.push.schemas import (
    RegisterPushSubscriptionRequest,
    UnregisterPushSubscriptionRequest,
    VapidPublicKeyResponse,
)

router = APIRouter(prefix="/push")


@router.get("/vapid-public-key", tags=["Push"])
async def get_vapid_public_key(
    db: AsyncSession = Depends(get_async_db),
) -> VapidPublicKeyResponse:
    """Get this service's VAPID public key, for `pushManager.subscribe()`.

    Args:
        db: Async database session.

    Returns:
        VapidPublicKeyResponse: The public key, base64url-encoded.
    """
    public_key = await push_service.get_vapid_public_key(db)
    return VapidPublicKeyResponse(public_key=public_key)


@router.post("/subscriptions", status_code=204, tags=["Push"])
async def register_subscription(
    data: RegisterPushSubscriptionRequest,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_async_db),
) -> None:
    """Register (or refresh) the caller's Web Push subscription.

    Args:
        data: The browser's subscription details.
        user_id: User id trusted from the X-User-Id header.
        db: Async database session.
    """
    await push_service.register_subscription(db, user_id, data)


@router.delete("/subscriptions", status_code=204, tags=["Push"])
async def unregister_subscription(
    data: UnregisterPushSubscriptionRequest,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_async_db),
) -> None:
    """Remove the caller's Web Push subscription.

    Args:
        data: The endpoint to unregister.
        user_id: User id trusted from the X-User-Id header.
        db: Async database session.
    """
    await push_service.unregister_subscription(db, user_id, data.endpoint)
