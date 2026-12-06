"""Pydantic schemas for Web Push subscriptions."""

from pydantic import BaseModel, Field


class PushSubscriptionKeys(BaseModel):
    """The two keys a browser's PushSubscription.toJSON() carries."""

    p256dh: str
    auth: str


class RegisterPushSubscriptionRequest(BaseModel):
    """Request to register (or refresh) a Web Push subscription.

    Shaped to match `PushSubscription.toJSON()` almost exactly, so the
    frontend can forward the browser's own object with only `user_agent`
    added — see app/push/router.py and the frontend handoff spec.
    """

    endpoint: str = Field(max_length=1024)
    keys: PushSubscriptionKeys
    user_agent: str | None = Field(default=None, max_length=256)


class UnregisterPushSubscriptionRequest(BaseModel):
    """Request to remove a Web Push subscription."""

    endpoint: str = Field(max_length=1024)


class VapidPublicKeyResponse(BaseModel):
    """This service's VAPID public key, for `pushManager.subscribe()`."""

    public_key: str
