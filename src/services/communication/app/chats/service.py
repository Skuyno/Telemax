"""Business logic for chats."""

from collections.abc import AsyncIterator
from typing import Sequence
from uuid import UUID, uuid4, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.chats import repository as chats_repository
from app.chats import storage as chats_storage
from app.chats.models import Chat, ChatMember, Message
from app.chats.schemas import (
    AddGroupMembersRequest,
    CreateDirectChatRequest,
    CreateGroupChatRequest,
    ForwardMessageRequest,
    SendMessageRequest,
    UpdateGroupChatRequest,
)
from app.config import settings
from app.events import nats_client

_ACCOUNTS_PAGE_SIZE = 200

SUBJECT_MESSAGE_CREATED = "chat.message.created"
SUBJECT_MESSAGE_UPDATED = "chat.message.updated"
SUBJECT_MESSAGE_DELETED = "chat.message.deleted"
SUBJECT_MESSAGE_READ = "chat.message.read"
SUBJECT_TYPING = "chat.message.typing"
SUBJECT_CHAT_SYNC_REQUIRED = "chat.sync_required"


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


async def require_membership(db: AsyncSession, chat_id: UUID, user_id: UUID) -> None:
    """Public wrapper around `_require_membership`, for other routers/modules.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)


async def _get_recipient_ids(
    db: AsyncSession, chat_id: UUID, exclude_user_id: UUID | None = None
) -> list[str]:
    """List chat member ids as strings, optionally excluding one user.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        exclude_user_id: If given, this user's id is left out of the result.

    Returns:
        list[str]: Member ids as strings, suitable for a NATS event payload.
    """
    members = await chats_repository.list_chat_members(db, chat_id)
    return [str(m.user_id) for m in members if m.user_id != exclude_user_id]


async def _publish_chat_sync_required(
    db: AsyncSession,
    chat_id: UUID,
    reason: str,
    extra_recipient_ids: Sequence[UUID] = (),
) -> None:
    """Tell affected users to reload chat-related data.

    Args:
        db: Async database session.
        chat_id: Id of the changed chat.
        reason: Short machine-readable reason for the refresh.
        extra_recipient_ids: Users no longer present in the chat who still
            need the event, such as a removed member.
    """
    recipient_ids = set(await _get_recipient_ids(db, chat_id))
    recipient_ids.update(str(user_id) for user_id in extra_recipient_ids)

    await nats_client.publish(
        SUBJECT_CHAT_SYNC_REQUIRED,
        {
            "chat_id": str(chat_id),
            "reason": reason,
            "recipient_ids": sorted(recipient_ids),
        },
    )


async def _validate_attachments(chat_id: UUID, file_ids: Sequence[UUID]) -> None:
    """Verify a set of file ids are ready and belong to this chat.

    Delegates to file-orchestrator, the source of truth for files — this
    service only stores the association, not the files themselves.

    Args:
        chat_id: Id of the chat the message is being sent to.
        file_ids: Ids of files the client wants to attach.

    Raises:
        HTTPException: 400 if any file id isn't a ready, valid attachment
            for this chat.
    """
    if not file_ids:
        return

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{settings.file_orchestrator_url}/internal/files/validate",
            json={"chat_id": str(chat_id), "file_ids": [str(fid) for fid in file_ids]},
        )
    response.raise_for_status()
    valid_ids = {UUID(fid) for fid in response.json()["valid_file_ids"]}

    if not set(file_ids).issubset(valid_ids):
        raise HTTPException(status_code=400, detail="invalid attachment file id")


async def _require_existing_users(user_ids: Sequence[UUID]) -> None:
    """Raise if any of the supplied user ids do not exist."""
    if not user_ids:
        return

    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.identity_url}/users",
            params=[("ids", str(user_id)) for user_id in user_ids],
        )

    response.raise_for_status()

    existing_ids = {UUID(user["id"]) for user in response.json()}
    if existing_ids != set(user_ids):
        raise HTTPException(
            status_code=404,
            detail="one or more users not found",
        )


async def get_or_create_direct_chat(
    db: AsyncSession, user_id: UUID, data: CreateDirectChatRequest
) -> tuple[Chat, bool]:
    """Get an existing direct chat with the peer or create a new one.

    Args:
        db: Async database session.
        user_id: Id of the user making the request.
        data: Request body with the peer's user id.

    Returns:
        tuple[Chat, bool]: The chat and True if it was created,
        False if it already existed.
    """
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{settings.identity_url}/internal/users/{data.peer_user_id}"
        )
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="peer user not found")

    try:
        return (
            await chats_repository.create_direct_chat(
                db, creator_id=user_id, peer_id=data.peer_user_id
            ),
            True,
        )
    except IntegrityError:
        chat = await chats_repository.get_direct_chat(
            db, user_a=user_id, user_b=data.peer_user_id
        )
        if chat is None:
            raise
        return chat, False


async def list_user_chats(
    db: AsyncSession, user_id: UUID
) -> Sequence[tuple[Chat, str | None, str | None]]:
    """List a user's chats together with optional group titles/avatars.

    Args:
        db: Async database session.
        user_id: Id of the user to look up chats for.

    Returns:
        Sequence[tuple[Chat, str | None, str | None]]: Chats paired with
            their group title and avatar_url; direct chats have neither.
    """
    return await chats_repository.list_user_chats(db, user_id)


async def get_chat_with_group_info(
    db: AsyncSession, chat_id: UUID
) -> tuple[Chat, str | None, str | None] | None:
    """Get a chat with its group title/avatar, with no membership check.

    Args:
        db: Async database session.
        chat_id: Id of the chat.

    Returns:
        tuple[Chat, str | None, str | None] | None: The chat paired with
            its group title and avatar_url, or None if it doesn't exist.
    """
    return await chats_repository.get_chat_with_group_info(db, chat_id)


async def get_last_messages(
    db: AsyncSession, chat_ids: Sequence[UUID]
) -> dict[UUID, Message]:
    """Look up the most recent message for each of the given chats.

    Args:
        db: Async database session.
        chat_ids: Chats to look up the last message for.

    Returns:
        dict[UUID, Message]: Latest message per chat id.
    """
    return await chats_repository.get_last_messages(db, chat_ids)


async def list_chat_members(
    db: AsyncSession, chat_id: UUID, user_id: UUID
) -> Sequence[ChatMember]:
    """Get members of a chat, verifying the user's access.

    Args:
        db: Async database session.
        chat_id: Id of the chat to look up.
        user_id: Id of the user requesting the members.

    Returns:
        Sequence[ChatMember]: A list of chat members.

    Raises:
        HTTPException: 403 if the user is not a member of the chat,
        or 404 if the chat does not exist.
    """
    await _require_membership(db, chat_id, user_id)
    return await chats_repository.list_chat_members(db, chat_id)


def build_message_created_payload(
    msg: Message, recipient_ids: Sequence[str], attachment_file_ids: Sequence[UUID]
) -> dict:
    """Build the `chat.message.created` NATS event payload for a message.

    Shared by send_message, forward_messages, and pin-triggered service
    messages (app/pins/service.py) so ws-gateway always sees the same
    shape regardless of what created the message.

    Args:
        msg: The message row.
        recipient_ids: Ids (as strings) of who should receive the event.
        attachment_file_ids: Ids of the message's attached files.

    Returns:
        dict: The event payload.
    """
    return {
        "id": str(msg.id),
        "chat_id": str(msg.chat_id),
        "sender_id": str(msg.sender_id),
        "recipient_ids": list(recipient_ids),
        "body": msg.body,
        "attachment_file_ids": [str(fid) for fid in attachment_file_ids],
        "created_at": msg.created_at.isoformat(),
        "kind": msg.kind,
        "service_action": msg.service_action,
        "service_target_message_id": (
            str(msg.service_target_message_id)
            if msg.service_target_message_id
            else None
        ),
        "forwarded_from_message_id": (
            str(msg.forwarded_from_message_id)
            if msg.forwarded_from_message_id
            else None
        ),
        "forwarded_from_sender_id": (
            str(msg.forwarded_from_sender_id)
            if msg.forwarded_from_sender_id
            else None
        ),
        "reply_to_message_id": (
            str(msg.reply_to_message_id) if msg.reply_to_message_id else None
        ),
        "voice_duration_seconds": msg.voice_duration_seconds,
    }


_MAX_VOICE_DURATION_SECONDS = 600


def _validate_voice_fields(data: SendMessageRequest) -> None:
    """Check that `kind` and the voice-only fields are a consistent combination.

    Args:
        data: The message payload to validate.

    Raises:
        HTTPException: 400 if `kind="voice"` without exactly one attachment
            or a sane `voice_duration_seconds`, or if `voice_duration_seconds`
            is given for a plain text message.
    """
    if data.kind == "voice":
        if len(data.attachment_file_ids) != 1:
            raise HTTPException(
                status_code=400,
                detail="a voice message must have exactly one attachment",
            )
        if (
            data.voice_duration_seconds is None
            or data.voice_duration_seconds > _MAX_VOICE_DURATION_SECONDS
        ):
            raise HTTPException(
                status_code=400,
                detail="voice_duration_seconds is required and must be "
                f"at most {_MAX_VOICE_DURATION_SECONDS} seconds",
            )
    elif data.voice_duration_seconds is not None:
        raise HTTPException(
            status_code=400,
            detail="voice_duration_seconds is only valid for kind=\"voice\"",
        )


async def send_message(
    db: AsyncSession, chat_id: UUID, user_id: UUID, data: SendMessageRequest
) -> Message:
    """Validate access and save a new message to the database.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the sender.
        data: Message payload.

    Returns:
        Message: The created of existing message.

    Raises:
        HTTPException: 403 if the sender is not a member of the chat, or if
            the chat is a personal "Уведомления" chat (read-only for
            everyone — the only way a message lands there is a broadcast,
            see broadcast_message below, never this endpoint); 400 if
            `reply_to_message_id` names a service message (replies to
            server-authored messages aren't meaningful), or if `kind`/
            `voice_duration_seconds`/attachment count are an inconsistent
            combination for a voice message. 404 if `reply_to_message_id`
            doesn't name an existing, non-deleted message in this same chat.
    """
    await _require_membership(db, chat_id, user_id)

    chat = await chats_repository.get_chat(db, chat_id)
    if chat is not None and chat.type == "notifications":
        raise HTTPException(status_code=403, detail="this chat is read-only")

    _validate_voice_fields(data)

    if data.reply_to_message_id is not None:
        replied_to = await chats_repository.get_message(
            db, chat_id, data.reply_to_message_id
        )
        if replied_to is None or replied_to.is_deleted:
            raise HTTPException(status_code=404, detail="replied-to message not found")
        if replied_to.kind == "service":
            raise HTTPException(
                status_code=400, detail="cannot reply to a service message"
            )

    await _validate_attachments(chat_id, data.attachment_file_ids)

    msg, created = await chats_repository.create_message(
        db,
        chat_id,
        user_id,
        data.body,
        data.client_msg_id,
        reply_to_message_id=data.reply_to_message_id,
        kind=data.kind,
        voice_duration_seconds=data.voice_duration_seconds,
    )

    if msg.chat_id != chat_id or msg.body != data.body:
        raise HTTPException(
            status_code=409,
            detail="client_msg_id already used for a different chat or message body",
        )

    # Only on first creation: a retried request with the same client_msg_id
    # returns the existing row, and re-inserting the same attachment links
    # would violate their composite primary key.
    if created:
        await chats_repository.add_attachments(db, msg.id, data.attachment_file_ids)

    # Single commit for both: neither create_message nor add_attachments
    # commits on its own, so a crash here loses the whole message, never
    # just its attachments.
    await db.commit()

    recipient_ids = await _get_recipient_ids(db, chat_id)

    await nats_client.publish(
        SUBJECT_MESSAGE_CREATED,
        build_message_created_payload(msg, recipient_ids, data.attachment_file_ids),
    )

    return msg


_FORWARD_CLIENT_MSG_ID_NAMESPACE = UUID("8f3b1c2d-7e4a-4b5a-9c6d-1a2b3c4d5e6f")


def _forwarded_client_msg_id(
    batch_client_msg_id: UUID, source_message_id: UUID
) -> UUID:
    """Derive one forwarded message's own client_msg_id from the batch key.

    Deterministic (same inputs always produce the same id), so retrying an
    entire forward request with the same batch `client_msg_id` hits the
    existing `(sender_id, client_msg_id)` uniqueness check per message and
    is naturally idempotent — no separate batch-idempotency table needed.
    """
    return uuid5(
        _FORWARD_CLIENT_MSG_ID_NAMESPACE,
        f"{batch_client_msg_id}:{source_message_id}",
    )


async def forward_messages(
    db: AsyncSession, chat_id: UUID, user_id: UUID, data: ForwardMessageRequest
) -> list[Message]:
    """Copy one or more existing messages (and their attachments) into another chat.

    Every new message is its own independent row, not a live reference —
    if an original is later edited or deleted, its copy is unaffected.
    `forwarded_from_sender_id` is snapshotted at forward time for the same
    reason, rather than resolved via a join at read time.

    Args:
        db: Async database session.
        chat_id: Id of the chat to forward into.
        user_id: Id of the user forwarding the messages.
        data: The source messages to copy, and a batch idempotency key.

    Returns:
        list[Message]: The newly created (or, on a retried request,
        already-existing) forwarded messages, in the same order the
        originals were sent in.

    Raises:
        HTTPException: 403 if the user isn't a member of either chat, or
            the target chat is read-only; 400 if any source message is
            itself a service message; 404 if any source message doesn't
            exist in the source chat, was deleted, or wasn't found at all
            (all-or-nothing — nothing is forwarded if any id is invalid).
    """
    await _require_membership(db, chat_id, user_id)
    await _require_membership(db, data.source_chat_id, user_id)

    chat = await chats_repository.get_chat(db, chat_id)
    if chat is not None and chat.type == "notifications":
        raise HTTPException(status_code=403, detail="this chat is read-only")

    sources_by_id = {
        m.id: m
        for m in await chats_repository.get_messages_by_ids(
            db, data.source_message_ids
        )
        if m.chat_id == data.source_chat_id
    }
    missing = set(data.source_message_ids) - set(sources_by_id)
    if missing:
        raise HTTPException(status_code=404, detail="message not found")

    # Validate the whole batch before creating anything — all-or-nothing.
    for source in sources_by_id.values():
        if source.is_deleted:
            raise HTTPException(status_code=404, detail="message not found")
        if source.kind == "service":
            raise HTTPException(
                status_code=400, detail="cannot forward a service message"
            )

    sources = sorted(sources_by_id.values(), key=lambda m: m.created_at)

    forwarded: list[Message] = []
    for source in sources:
        attachment_ids = await chats_repository.get_attachment_ids(db, source.id)
        client_msg_id = _forwarded_client_msg_id(data.client_msg_id, source.id)

        msg, created = await chats_repository.create_message(
            db,
            chat_id,
            user_id,
            source.body,
            client_msg_id,
            forwarded_from_message_id=source.id,
            forwarded_from_sender_id=source.sender_id,
            kind=source.kind,
            voice_duration_seconds=source.voice_duration_seconds,
        )

        if created:
            await chats_repository.add_attachments(db, msg.id, attachment_ids)
        await db.commit()

        recipient_ids = await _get_recipient_ids(db, chat_id)
        await nats_client.publish(
            SUBJECT_MESSAGE_CREATED,
            build_message_created_payload(msg, recipient_ids, attachment_ids),
        )
        forwarded.append(msg)

    return forwarded


async def get_chat_messages(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
    limit: int,
    before_msg_id: UUID | None,
) -> list[Message]:
    """Get the message history of a chat, verifying user access.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user requesting the history.
        limit: Max number of messages to return.
        before_msg_id: Optional cursor for pagination.

    Returns:
        list[Message]: Paginated list of messages from newest to oldest.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)
    return await chats_repository.get_chat_messages(db, chat_id, limit, before_msg_id)


async def list_chat_peer_ids(
    db: AsyncSession,
    user_id: UUID,
) -> Sequence[UUID]:
    """Return IDs of users who share a chat with the given user.

    Args:
        db: Async database session.
        user_id: ID of the user whose chat peers should be found.

    Returns:
        Sequence[UUID]: Unique IDs of the user's chat peers.
    """
    return await chats_repository.list_chat_peer_ids(db, user_id)


async def _get_owned_message(
    db: AsyncSession, chat_id: UUID, message_id: UUID, user_id: UUID
) -> Message:
    """Fetch a message and verify the user is its sender.

    Args:
        db: Async database session.
        chat_id: Id of the chat the message belongs to.
        message_id: Id of the message.
        user_id: Id of the user who must be the sender.

    Returns:
        Message: The message.

    Raises:
        HTTPException: 404 if the message doesn't exist in this chat,
            403 if the user isn't its sender or it's already deleted.
    """
    message = await chats_repository.get_message(db, chat_id, message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="message not found")
    if message.sender_id != user_id:
        raise HTTPException(status_code=403, detail="not the sender of this message")
    if message.is_deleted:
        raise HTTPException(status_code=403, detail="message already deleted")
    return message


async def edit_message(
    db: AsyncSession, chat_id: UUID, message_id: UUID, user_id: UUID, body: str
) -> Message:
    """Edit a message's text; only the original sender may do this.

    Args:
        db: Async database session.
        chat_id: Id of the chat the message belongs to.
        message_id: Id of the message to edit.
        user_id: Id of the user requesting the edit.
        body: New text content.

    Returns:
        Message: The updated message.

    Raises:
        HTTPException: 400 if the message is a service or voice message
            (neither can be edited — a voice message has no text body to
            replace), 403 if the caller isn't the chat member/sender, 404
            if the message doesn't exist.
    """
    await _require_membership(db, chat_id, user_id)
    message = await _get_owned_message(db, chat_id, message_id, user_id)
    if message.kind in ("service", "voice"):
        raise HTTPException(
            status_code=400, detail=f"cannot edit a {message.kind} message"
        )
    message = await chats_repository.update_message_body(db, message, body)

    recipient_ids = await _get_recipient_ids(db, chat_id, exclude_user_id=user_id)
    attachment_ids = await chats_repository.get_attachment_ids(db, message.id)
    await nats_client.publish(
        SUBJECT_MESSAGE_UPDATED,
        {
            "id": str(message.id),
            "chat_id": str(message.chat_id),
            "sender_id": str(message.sender_id),
            "recipient_ids": recipient_ids,
            "body": message.body,
            "edited_at": message.edited_at.isoformat() if message.edited_at else None,
            "created_at": message.created_at.isoformat(),
            # Attachments can't actually change via edit (no endpoint for
            # that) — included anyway so WS clients can replace the whole
            # message on update without losing what it's attached to.
            "attachment_file_ids": [str(fid) for fid in attachment_ids],
        },
    )
    return message


async def delete_message(
    db: AsyncSession, chat_id: UUID, message_id: UUID, user_id: UUID
) -> Message:
    """Soft-delete a message; only the original sender may do this.

    Args:
        db: Async database session.
        chat_id: Id of the chat the message belongs to.
        message_id: Id of the message to delete.
        user_id: Id of the user requesting the deletion.

    Returns:
        Message: The deleted message (body cleared, `is_deleted` set).

    Raises:
        HTTPException: 403 if the caller isn't the chat member/sender,
            404 if the message doesn't exist.
    """
    await _require_membership(db, chat_id, user_id)
    message = await _get_owned_message(db, chat_id, message_id, user_id)
    attachment_ids = await chats_repository.get_attachment_ids(db, message_id)
    message = await chats_repository.soft_delete_message(db, message)

    recipient_ids = await _get_recipient_ids(db, chat_id, exclude_user_id=user_id)
    await nats_client.publish(
        SUBJECT_MESSAGE_DELETED,
        {
            "id": str(message.id),
            "chat_id": str(message.chat_id),
            "sender_id": str(message.sender_id),
            "recipient_ids": recipient_ids,
            # file-orchestrator subscribes to the same subject to delete the
            # underlying blobs; ws-gateway ignores this field.
            "attachment_file_ids": [str(fid) for fid in attachment_ids],
        },
    )
    return message


async def delete_messages(
    db: AsyncSession, chat_id: UUID, user_id: UUID, message_ids: Sequence[UUID]
) -> None:
    """Soft-delete several of the caller's own messages in one chat at once.

    All-or-nothing: every id must belong to this chat, be owned by the
    caller, and not already be deleted — checked up front, before any
    deletion happens, so a bad id in the batch leaves everything untouched.

    Args:
        db: Async database session.
        chat_id: Id of the chat the messages belong to.
        user_id: Id of the user requesting the deletion.
        message_ids: Ids of the messages to delete.

    Raises:
        HTTPException: 403 if the caller isn't a member, or isn't the
            sender of one of the messages; 404 if any message doesn't
            exist in this chat or is already deleted.
    """
    await _require_membership(db, chat_id, user_id)

    messages_by_id = {
        m.id: m
        for m in await chats_repository.get_messages_by_ids(db, message_ids)
        if m.chat_id == chat_id
    }
    missing = set(message_ids) - set(messages_by_id)
    if missing:
        raise HTTPException(status_code=404, detail="message not found")

    for message in messages_by_id.values():
        if message.is_deleted:
            raise HTTPException(status_code=404, detail="message not found")
        if message.sender_id != user_id:
            raise HTTPException(
                status_code=403, detail="not the sender of this message"
            )

    messages = list(messages_by_id.values())
    attachment_ids_by_message = await chats_repository.get_attachment_ids_bulk(
        db, [m.id for m in messages]
    )
    await chats_repository.soft_delete_messages(db, messages)

    recipient_ids = await _get_recipient_ids(db, chat_id, exclude_user_id=user_id)
    for message in messages:
        await nats_client.publish(
            SUBJECT_MESSAGE_DELETED,
            {
                "id": str(message.id),
                "chat_id": str(message.chat_id),
                "sender_id": str(message.sender_id),
                "recipient_ids": recipient_ids,
                "attachment_file_ids": [
                    str(fid) for fid in attachment_ids_by_message.get(message.id, [])
                ],
            },
        )


async def search_messages(
    db: AsyncSession, chat_id: UUID, user_id: UUID, query: str, limit: int
) -> list[Message]:
    """Search a chat's messages by a case-insensitive substring.

    Args:
        db: Async database session.
        chat_id: Id of the chat to search within.
        user_id: Id of the user performing the search.
        query: Substring to match against message text.
        limit: Maximum number of rows to return.

    Returns:
        list[Message]: Matching messages, newest first.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)
    return await chats_repository.search_messages(db, chat_id, query, limit)


async def send_typing(db: AsyncSession, chat_id: UUID, user_id: UUID) -> None:
    """Notify other chat members that a user is typing.

    Purely ephemeral — nothing is persisted, this just publishes an event
    for `ws-gateway` to relay to whoever is currently connected.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user who is typing.

    Raises:
        HTTPException: 403 if the user is not a member of the chat.
    """
    await _require_membership(db, chat_id, user_id)
    recipient_ids = await _get_recipient_ids(db, chat_id, exclude_user_id=user_id)
    await nats_client.publish(
        SUBJECT_TYPING,
        {
            "chat_id": str(chat_id),
            "user_id": str(user_id),
            "recipient_ids": recipient_ids,
        },
    )


async def mark_chat_read(
    db: AsyncSession, chat_id: UUID, user_id: UUID, last_read_message_id: UUID
) -> None:
    """Mark a chat read up to (and including) a given message.

    Notifies the other chat members so their UI can flip read receipts on
    their own sent messages (the "double checkmark" effect).

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user marking it read.
        last_read_message_id: Id of the last message read.

    Raises:
        HTTPException: 403 if the user is not a member of the chat, 404 if
            the message doesn't exist in this chat.
    """
    await _require_membership(db, chat_id, user_id)
    message = await chats_repository.get_message(db, chat_id, last_read_message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="message not found")

    await chats_repository.set_read_state(
        db, chat_id, user_id, last_read_message_id, message.created_at
    )

    recipient_ids = await _get_recipient_ids(db, chat_id, exclude_user_id=user_id)
    await nats_client.publish(
        SUBJECT_MESSAGE_READ,
        {
            "chat_id": str(chat_id),
            "user_id": str(user_id),
            "last_read_message_id": str(last_read_message_id),
            "recipient_ids": recipient_ids,
        },
    )


async def get_messages_by_ids(
    db: AsyncSession, message_ids: Sequence[UUID]
) -> list[Message]:
    """Fetch messages by id, in no particular order.

    Args:
        db: Async database session.
        message_ids: Ids of messages to fetch.

    Returns:
        list[Message]: Matching messages; ids with no matching row are
            simply absent.
    """
    return await chats_repository.get_messages_by_ids(db, message_ids)


async def get_attachment_ids(db: AsyncSession, message_id: UUID) -> list[UUID]:
    """Get the attachment file ids for a single message.

    Args:
        db: Async database session.
        message_id: Id of the message.

    Returns:
        list[UUID]: Ids of attached files.
    """
    return await chats_repository.get_attachment_ids(db, message_id)


async def get_attachment_ids_bulk(
    db: AsyncSession, message_ids: Sequence[UUID]
) -> dict[UUID, list[UUID]]:
    """Get attachment file ids for a batch of messages.

    Args:
        db: Async database session.
        message_ids: Ids of messages to look up attachments for.

    Returns:
        dict[UUID, list[UUID]]: Attachment file ids per message id.
    """
    return await chats_repository.get_attachment_ids_bulk(db, message_ids)


async def get_unread_counts(
    db: AsyncSession, user_id: UUID, chat_ids: Sequence[UUID]
) -> dict[UUID, int]:
    """Get unread message counts for a batch of chats.

    Args:
        db: Async database session.
        user_id: Id of the user to count unread messages for.
        chat_ids: Chats to compute unread counts for.

    Returns:
        dict[UUID, int]: Unread count per chat id; chats with none are absent.
    """
    return await chats_repository.count_unread_bulk(db, user_id, chat_ids)


async def create_group_chat(
    db: AsyncSession,
    creator_id: UUID,
    data: CreateGroupChatRequest,
) -> Chat:
    """Validate participants and create a group chat.

    Args:
        db: Async database session.
        creator_id: User creating the group.
        data: Group title and invited user ids.

    Returns:
        Chat: The newly created group chat.

    Raises:
        HTTPException: 400 if the group title is blank.
        HTTPException: 404 if one or more requested users do not exist.
    """
    title = data.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="group title must not be blank")

    member_ids = sorted(set(data.member_ids) - {creator_id}, key=str)
    await _require_existing_users(member_ids)

    chat = await chats_repository.create_group_chat(
        db,
        creator_id=creator_id,
        title=title,
        member_ids=member_ids,
    )
    await _publish_chat_sync_required(db, chat.id, "created")
    return chat


async def add_group_members(
    db: AsyncSession,
    chat_id: UUID,
    actor_id: UUID,
    data: AddGroupMembersRequest,
) -> None:
    """Add users to a group chat on behalf of its owner.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        actor_id: Id of the user performing the operation.
        data: User ids to add.

    Raises:
        HTTPException: 403 if the actor is not the group owner.
        HTTPException: 404 if one or more requested users do not exist.
        HTTPException: 409 if the chat is not a group chat.
    """
    context = await chats_repository.get_chat_and_member(db, chat_id, actor_id)
    if context is None:
        raise HTTPException(status_code=403, detail="not a user chat")

    chat, actor_membership = context
    if chat.type != "group":
        raise HTTPException(
            status_code=409,
            detail="members can only be added to group chats",
        )

    if actor_membership.role != "owner":
        raise HTTPException(
            status_code=403,
            detail="only the group owner can add members",
        )

    user_ids = sorted(set(data.user_ids) - {actor_id}, key=str)
    await _require_existing_users(user_ids)
    await chats_repository.add_chat_members(db, chat_id, user_ids)
    await _publish_chat_sync_required(db, chat_id, "members_added")


async def remove_group_member(
    db: AsyncSession,
    chat_id: UUID,
    actor_id: UUID,
    member_id: UUID,
) -> None:
    """Remove a member from a group or let a member leave it.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        actor_id: Id of the user performing the operation.
        member_id: Id of the member to remove.

    Raises:
        HTTPException: 403 if the actor cannot remove the requested member.
        HTTPException: 409 if the chat is not a group or the owner would
            be removed.
    """
    actor_context = await chats_repository.get_chat_and_member(
        db,
        chat_id,
        actor_id,
    )
    if actor_context is None:
        if actor_id == member_id:
            return

        raise HTTPException(status_code=403, detail="not a user chat")

    chat, actor_membership = actor_context

    if chat.type != "group":
        raise HTTPException(
            status_code=409,
            detail="members can only be removed from group chats",
        )

    if actor_id == member_id:
        if actor_membership.role == "owner":
            raise HTTPException(
                status_code=409,
                detail="group owner cannot leave the group",
            )

        await chats_repository.remove_chat_member(db, chat_id, member_id)
        await _publish_chat_sync_required(
            db,
            chat_id,
            "member_removed",
            extra_recipient_ids=[member_id],
        )
        return

    if actor_membership.role != "owner":
        raise HTTPException(
            status_code=403,
            detail="only the group owner can remove other members",
        )

    target_context = await chats_repository.get_chat_and_member(
        db,
        chat_id,
        member_id,
    )
    if target_context is None:
        return

    _, target_membership = target_context
    if target_membership.role == "owner":
        raise HTTPException(
            status_code=409,
            detail="group owner cannot be removed",
        )

    await chats_repository.remove_chat_member(db, chat_id, member_id)
    await _publish_chat_sync_required(
        db,
        chat_id,
        "member_removed",
        extra_recipient_ids=[member_id],
    )


async def _require_group_owner(db: AsyncSession, chat_id: UUID, actor_id: UUID) -> None:
    """Raise unless the actor is this group chat's owner.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        actor_id: Id of the user performing the operation.

    Raises:
        HTTPException: 403 if the actor isn't a member, or isn't the group
            owner; 409 if the chat isn't a group chat.
    """
    context = await chats_repository.get_chat_and_member(db, chat_id, actor_id)
    if context is None:
        raise HTTPException(status_code=403, detail="not a user chat")

    chat, actor_membership = context
    if chat.type != "group":
        raise HTTPException(status_code=409, detail="only group chats have an owner")

    if actor_membership.role != "owner":
        raise HTTPException(
            status_code=403, detail="only the group owner can do this"
        )


async def update_group_chat(
    db: AsyncSession,
    chat_id: UUID,
    actor_id: UUID,
    data: UpdateGroupChatRequest,
) -> None:
    """Update a group chat on behalf of its owner.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        actor_id: Id of the user performing the operation.
        data: Group fields to update.

    Raises:
        HTTPException: 400 if the title is blank.
        HTTPException: 403 if the actor is not the group owner.
        HTTPException: 404 if the group subtype row does not exist.
        HTTPException: 409 if the chat is not a group chat.
    """
    await _require_group_owner(db, chat_id, actor_id)

    title = data.title.strip()
    if not title:
        raise HTTPException(
            status_code=400,
            detail="group title must not be blank",
        )

    updated = await chats_repository.update_group_title(db, chat_id, title)
    if not updated:
        raise HTTPException(status_code=404, detail="group chat not found")

    await _publish_chat_sync_required(db, chat_id, "updated")


_ALLOWED_AVATAR_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


async def upload_group_avatar(
    db: AsyncSession,
    chat_id: UUID,
    actor_id: UUID,
    content_type: str,
    declared_size: int | None,
    body: AsyncIterator[bytes],
) -> None:
    """Stream a new group avatar into storage, replacing any existing one.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        actor_id: Id of the user uploading the avatar (must be the owner).
        content_type: MIME type of the uploaded image.
        declared_size: Client-declared Content-Length, if any.
        body: Async byte chunk iterator for the request body.

    Raises:
        HTTPException: 403 if the actor isn't the group owner, 409 if the
            chat isn't a group chat, 415 for an unsupported content type,
            413 if the image exceeds `max_avatar_size_bytes`.
    """
    await _require_group_owner(db, chat_id, actor_id)

    if content_type not in _ALLOWED_AVATAR_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail="unsupported image type")
    if declared_size is not None and declared_size > settings.max_avatar_size_bytes:
        raise HTTPException(status_code=413, detail="avatar exceeds allowed size")

    limit = settings.max_avatar_size_bytes

    async def _bounded_body() -> AsyncIterator[bytes]:
        received = 0
        async for chunk in body:
            received += len(chunk)
            if received > limit:
                raise HTTPException(
                    status_code=413, detail="avatar exceeds allowed size"
                )
            yield chunk

    await chats_storage.put_avatar(str(chat_id), content_type, _bounded_body())

    # Cache-busting suffix: the storage key is fixed per chat, so without
    # this a browser (or CDN) that cached the previous image by URL would
    # keep showing it after a re-upload — same convention as identity's
    # user avatars.
    avatar_url = f"/chats/{chat_id}/avatar?v={uuid4().hex}"
    await chats_repository.update_group_avatar_url(db, chat_id, avatar_url)
    await _publish_chat_sync_required(db, chat_id, "updated")


async def remove_group_avatar(db: AsyncSession, chat_id: UUID, actor_id: UUID) -> None:
    """Delete a group chat's avatar blob and clear its avatar_url.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        actor_id: Id of the user removing the avatar (must be the owner).

    Raises:
        HTTPException: 403 if the actor isn't the group owner, 409 if the
            chat isn't a group chat.
    """
    await _require_group_owner(db, chat_id, actor_id)
    await chats_storage.delete_avatar(str(chat_id))
    await chats_repository.update_group_avatar_url(db, chat_id, None)
    await _publish_chat_sync_required(db, chat_id, "updated")


async def get_or_create_notifications_chat(db: AsyncSession, user_id: UUID) -> Chat:
    """Get a user's personal "Уведомления" chat, creating it on first use.

    Args:
        db: Async database session.
        user_id: Id of the user the chat belongs to.

    Returns:
        Chat: The user's notifications chat (existing or just created).
    """
    chat = await chats_repository.get_notifications_chat(db, user_id)
    if chat is not None:
        return chat

    try:
        return await chats_repository.create_notifications_chat(db, user_id)
    except IntegrityError:
        chat = await chats_repository.get_notifications_chat(db, user_id)
        if chat is None:
            raise
        return chat


async def offboard_user(db: AsyncSession, user_id: UUID) -> None:
    """Remove a deleted user's traces from this service's chat data.

    Called as part of an admin deleting the user's account entirely
    (identity has no reach into this service's database, so administration
    calls this first — see that service's extended delete flow). Direct
    (1:1) chats are hard-deleted outright, history included. Group
    memberships are left quietly if the user was a plain member; if they
    were the owner, ownership transfers to the oldest remaining member, or
    the now-empty group is deleted entirely if no members are left — the
    group and its history survive for everyone else either way.

    Args:
        db: Async database session.
        user_id: Id of the user being removed.
    """
    direct_chat_ids = await chats_repository.get_direct_chat_ids_for_user(db, user_id)
    other_members = {
        chat_id: await chats_repository.get_other_direct_chat_member(
            db, chat_id, user_id
        )
        for chat_id in direct_chat_ids
    }
    await chats_repository.delete_chats(db, direct_chat_ids)
    for chat_id, other_member_id in other_members.items():
        if other_member_id is None:
            continue
        await nats_client.publish(
            SUBJECT_CHAT_SYNC_REQUIRED,
            {
                "chat_id": str(chat_id),
                "reason": "chat_deleted",
                "recipient_ids": [str(other_member_id)],
            },
        )

    memberships = await chats_repository.get_group_memberships_for_user(db, user_id)
    for chat_id, role in memberships:
        if role == "owner":
            new_owner_id = await chats_repository.get_oldest_other_member(
                db, chat_id, exclude_user_id=user_id
            )
            if new_owner_id is None:
                await chats_repository.delete_chats(db, [chat_id])
                continue
            await chats_repository.transfer_group_ownership(db, chat_id, new_owner_id)

        await chats_repository.remove_chat_member(db, chat_id, user_id)
        await _publish_chat_sync_required(
            db, chat_id, "member_removed", extra_recipient_ids=[user_id]
        )


async def _list_all_user_ids() -> list[UUID]:
    """Enumerate every user id known to identity.

    Returns:
        list[UUID]: Every registered user's id.
    """
    user_ids: list[UUID] = []
    offset = 0
    async with httpx.AsyncClient() as client:
        while True:
            response = await client.get(
                f"{settings.identity_url}/internal/accounts",
                params={"limit": _ACCOUNTS_PAGE_SIZE, "offset": offset},
            )
            response.raise_for_status()
            page = response.json()
            if not page:
                break
            user_ids.extend(UUID(account["id"]) for account in page)
            if len(page) < _ACCOUNTS_PAGE_SIZE:
                break
            offset += _ACCOUNTS_PAGE_SIZE
    return user_ids


async def broadcast_message(
    db: AsyncSession,
    sender_id: UUID,
    body: str,
    attachment_file_ids: Sequence[UUID],
    target_user_ids: Sequence[UUID] | None,
) -> int:
    """Send a system message into every target user's own "Уведомления" chat.

    Each recipient gets their own message row in their own personal chat —
    not one message in one shared chat — so a future *targeted* broadcast
    (a chosen subset of users, not everyone) is just a different
    `target_user_ids` list, not a different code path.

    Args:
        db: Async database session.
        sender_id: Id of the admin triggering the broadcast (recorded as
            the message's sender).
        body: Message text.
        attachment_file_ids: Ids of already-uploaded files (from
            file-orchestrator) to attach to every recipient's copy — the
            same file_id is reused for each, never re-uploaded.
        target_user_ids: Specific users to broadcast to, or None to send
            to literally everyone.

    Returns:
        int: Number of users the message was sent to.
    """
    user_ids = (
        list(target_user_ids)
        if target_user_ids is not None
        else await _list_all_user_ids()
    )

    for user_id in user_ids:
        chat = await get_or_create_notifications_chat(db, user_id)

        msg, created = await chats_repository.create_message(
            db, chat.id, sender_id, body, uuid4()
        )
        if created and attachment_file_ids:
            await chats_repository.add_attachments(db, msg.id, attachment_file_ids)
        await db.commit()

        await nats_client.publish(
            SUBJECT_MESSAGE_CREATED,
            {
                "id": str(msg.id),
                "chat_id": str(msg.chat_id),
                "sender_id": str(msg.sender_id),
                "recipient_ids": [str(user_id)],
                "body": msg.body,
                "attachment_file_ids": [str(fid) for fid in attachment_file_ids],
                "created_at": msg.created_at.isoformat(),
            },
        )

    return len(user_ids)
