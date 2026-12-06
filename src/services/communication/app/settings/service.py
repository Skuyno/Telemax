"""Business logic for per-chat settings.

The only touch point with the chats domain is membership validation, done
through `app.chats.repository` rather than a shared table or model, so the
two modules stay independent.
"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.chats import repository as chats_repository
from app.settings import repository as settings_repository
from app.settings.models import ChatSettings
from app.settings.schemas import ChatSettingsUpdateRequest


async def _require_membership(db: AsyncSession, chat_id: UUID, user_id: UUID) -> None:
    """Raise if the user is not a member of the chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    if not await chats_repository.is_user_in_chat(db, chat_id, user_id):
        raise HTTPException(status_code=403, detail="not a user chat")


async def _fetch_or_create(
    db: AsyncSession, chat_id: UUID, user_id: UUID
) -> ChatSettings:
    """Fetch the settings row for a chat member, creating one on first access.

    Assumes membership was already checked by the caller.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Returns:
        ChatSettings: The user's settings for the chat.
    """
    settings = await settings_repository.get_chat_settings(db, chat_id, user_id)
    if settings is None:
        settings = await settings_repository.create_default(db, chat_id, user_id)
    return settings


async def get_or_create_settings(
    db: AsyncSession, chat_id: UUID, user_id: UUID
) -> ChatSettings:
    """Get a user's settings for a chat, creating a default row on first access.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user requesting their settings.

    Returns:
        ChatSettings: The user's settings for the chat.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)
    return await _fetch_or_create(db, chat_id, user_id)


async def update_settings(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
    data: ChatSettingsUpdateRequest,
) -> ChatSettings:
    """Apply a partial update to a user's settings for a chat.

    A settings row must exist before it can be patched, so this ensures one
    (creating defaults on first write) rather than reusing the read path.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user updating their settings.
        data: Fields to update; fields left unset are unchanged.

    Returns:
        ChatSettings: The updated settings.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)
    settings = await _fetch_or_create(db, chat_id, user_id)
    patch = data.model_dump(exclude_unset=True)
    if "is_pinned" in patch:
        # Server-owned, not client-settable directly — lets multiple pinned
        # chats sort most-recently-pinned first (see list_pinned_chat_ids).
        patch["pinned_at"] = datetime.now(timezone.utc) if patch["is_pinned"] else None
    return await settings_repository.update_chat_settings(db, settings, patch)


async def list_pinned_chat_ids(db: AsyncSession, user_id: UUID) -> dict[UUID, datetime]:
    """Get the chats this user has pinned, with when each was pinned.

    Args:
        db: Async database session.
        user_id: Id of the user.

    Returns:
        dict[UUID, datetime]: `pinned_at` per pinned chat id.
    """
    return await settings_repository.list_pinned_chat_ids(db, user_id)


async def is_muted(db: AsyncSession, chat_id: UUID, user_id: UUID) -> bool:
    """Check whether a user has muted a chat, with no membership check.

    For internal, trusted callers only (e.g. the notifications service
    deciding whether to push for a message) — unlike every other function
    here, this never creates a settings row: no row simply means "not
    muted" (the column's own default), so there's nothing to create.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Returns:
        bool: True if the user has muted this chat.
    """
    settings = await settings_repository.get_chat_settings(db, chat_id, user_id)
    return settings is not None and settings.notifications_muted
