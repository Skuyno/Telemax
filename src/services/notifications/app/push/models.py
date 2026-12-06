"""Models for Web Push subscriptions and the service's VAPID key pair."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from uuid6 import uuid7

from app.database import Base


class PushSubscription(Base):
    """One browser/device's Web Push subscription for a user.

    A user can have several (one per browser/device they enabled push on).
    `endpoint` is unique — it's a long, unguessable URL issued by the
    browser's push service, one per actual subscription; re-subscribing
    the same browser produces the same endpoint, so registering again just
    updates the keys in place instead of creating a duplicate row.
    """

    __tablename__ = "push_subscriptions"
    __table_args__ = (UniqueConstraint("endpoint"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(index=True)
    endpoint: Mapped[str] = mapped_column(String(1024))
    p256dh_key: Mapped[str] = mapped_column(String(256))
    auth_key: Mapped[str] = mapped_column(String(256))
    user_agent: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class VapidKeyPair(Base):
    """This service's own VAPID key pair — one row, generated on first use.

    Self-contained on purpose: generated lazily by this service itself
    (see app/push/vapid.py) rather than provisioned through install_service's
    generic secret templating, since a VAPID key is a real ECDSA key pair,
    not a random token — install_service's `generate_secret` has no notion
    of key pairs, and keeping the public key derived from (rather than
    stored alongside) the private key rules out a mismatched pair entirely.
    """

    __tablename__ = "vapid_key_pair"

    id: Mapped[int] = mapped_column(primary_key=True)
    private_key_pem: Mapped[str] = mapped_column(Text)
    public_key_b64: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
