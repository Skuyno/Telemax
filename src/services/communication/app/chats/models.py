"""Models for communication service."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column
from uuid6 import uuid7

from app.database import Base


class Chat(Base):
    """Chat model representing a chat in a communication service."""

    __tablename__ = "chats"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    type: Mapped[str] = mapped_column(String(16), default="direct")
    created_by: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ChatMember(Base):
    """Chat model representing a chat member in a communication service."""

    __tablename__ = "chat_members"

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(16), default="member")
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Message(Base):
    """Chat model representing a message in a communication service."""

    __tablename__ = "messages"

    __table_args__ = (
        Index("ix_messages_chat_id_created_at", "chat_id", "created_at"),
        UniqueConstraint("sender_id", "client_msg_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"))
    sender_id: Mapped[UUID]
    body: Mapped[str] = mapped_column(Text)
    client_msg_id: Mapped[UUID | None]
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_deleted: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Both set only on a forwarded message's own copy, never on the
    # original. forwarded_from_sender_id is a snapshot (not derived via a
    # join) so attribution survives the original being edited or deleted.
    forwarded_from_message_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("messages.id")
    )
    forwarded_from_sender_id: Mapped[UUID | None]
    # Set when this message is a reply to another one in the *same* chat
    # (unlike forwarded_from_message_id, which always crosses chats). Kept
    # as a live reference, not a snapshot — if the replied-to message is
    # later edited, the reply preview should reflect that; if it's deleted,
    # `is_deleted` on the referenced row still tells readers so.
    reply_to_message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id"))
    # "text" (default, a normal user message), "service" (server-authored,
    # e.g. "message pinned" — see app/pins/service.py), or "voice" (a
    # recorded voice note — see app/chats/service.py:send_message).
    # service_action/service_target_message_id are only set on a service
    # message; sender_id on one is whoever triggered the action, not a
    # real author. voice_duration_seconds is only set on a voice message.
    kind: Mapped[str] = mapped_column(String(16), default="text", server_default="text")
    service_action: Mapped[str | None] = mapped_column(String(32))
    service_target_message_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("messages.id")
    )
    voice_duration_seconds: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MessageAttachment(Base):
    """A file (from file-orchestrator) attached to a message.

    file_id isn't a real foreign key — it points to a row in
    file-orchestrator's own database, a different service entirely.
    Same treatment as sender_id/created_by: a plain UUID column, not an
    FK, since cross-service references can't be enforced at the DB level.
    """

    __tablename__ = "message_attachments"

    message_id: Mapped[UUID] = mapped_column(
        ForeignKey("messages.id"), primary_key=True
    )
    file_id: Mapped[UUID] = mapped_column(primary_key=True)


class ChatReadState(Base):
    """How far a user has read into a chat, for unread counts and receipts."""

    __tablename__ = "chat_read_states"

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    last_read_message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id"))
    last_read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DirectChat(Base):
    """Direct-chat subtype data: one chat per user pair (user_lo <= user_hi)."""

    __tablename__ = "direct_chats"
    __table_args__ = (
        CheckConstraint("user_lo <= user_hi", name="ck_direct_chats_pair_ordered"),
    )

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), unique=True)
    user_lo: Mapped[UUID] = mapped_column(primary_key=True)
    user_hi: Mapped[UUID] = mapped_column(primary_key=True)


class GroupChat(Base):
    """Group-chat subtype data stored separately from common chat fields."""

    __tablename__ = "group_chats"

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    # Same convention as users.avatar_url in identity: a same-origin
    # `/chats/{id}/avatar?v=...` route, not a direct SeaweedFS URL — the
    # `v` cache-busting suffix is what lets the frontend cache it long-term
    # while still invalidating on re-upload (the storage key is fixed per
    # chat, so a re-upload replaces the blob in place).
    avatar_url: Mapped[str | None] = mapped_column(String(512))


class NotificationsChat(Base):
    """Notifications-chat subtype data: one per-user chat, system-authored only.

    `type="notifications"` on Chat. Unlike DirectChat (keyed by an ordered
    pair) this is keyed by a single user — each user gets their own private
    copy, not a chat shared between several users, so a future targeted
    broadcast (a subset of users, not everyone) needs no schema change.
    `user_id` is unique: get-or-create relies on this the same way
    DirectChat's (user_lo, user_hi) uniqueness backs its own get-or-create.
    """

    __tablename__ = "notifications_chats"

    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id"), unique=True)
    user_id: Mapped[UUID] = mapped_column(primary_key=True, unique=True)
