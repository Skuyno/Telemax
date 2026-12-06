"""Data access layer for chats."""

from datetime import datetime, timezone
from typing import Sequence
from uuid import UUID

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.chats.models import (
    Chat,
    ChatMember,
    ChatReadState,
    DirectChat,
    GroupChat,
    Message,
    MessageAttachment,
    NotificationsChat,
)


async def get_chat(db: AsyncSession, chat_id: UUID) -> Chat | None:
    """Fetch a chat by id, with no membership check.

    Args:
        db: Async database session.
        chat_id: Id of the chat.

    Returns:
        Chat | None: The chat if it exists, otherwise None.
    """
    return await db.get(Chat, chat_id)


async def get_chat_with_group_info(
    db: AsyncSession, chat_id: UUID
) -> tuple[Chat, str | None, str | None] | None:
    """Fetch a chat by id with its group title/avatar, with no membership check.

    For internal, trusted callers (e.g. the notifications service building
    a push payload) that need display info but have no logged-in user to
    scope a `list_user_chats`-style query by.

    Args:
        db: Async database session.
        chat_id: Id of the chat.

    Returns:
        tuple[Chat, str | None, str | None] | None: The chat paired with
            its group title and avatar_url (both None for non-group
            chats), or None if the chat doesn't exist.
    """
    result = await db.execute(
        select(Chat, GroupChat.title, GroupChat.avatar_url)
        .outerjoin(GroupChat, GroupChat.chat_id == Chat.id)
        .where(Chat.id == chat_id)
    )
    return result.one_or_none()


async def get_notifications_chat(db: AsyncSession, user_id: UUID) -> Chat | None:
    """Look up a user's personal "Уведомления" chat, if it exists yet.

    Args:
        db: Async database session.
        user_id: Id of the user.

    Returns:
        Chat | None: The chat if found, otherwise None.
    """
    result = await db.execute(
        select(Chat)
        .join(NotificationsChat, Chat.id == NotificationsChat.chat_id)
        .where(NotificationsChat.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def create_notifications_chat(db: AsyncSession, user_id: UUID) -> Chat:
    """Create a user's personal "Уведомления" chat and its membership row.

    Args:
        db: Async database session.
        user_id: Id of the user this chat belongs to.

    Returns:
        Chat: The newly created chat.

    Raises:
        IntegrityError: If this user already has a notifications chat
            (`NotificationsChat.user_id` is unique) — the caller retries
            with `get_notifications_chat`, same pattern as direct chats.
    """
    chat = Chat(type="notifications", created_by=user_id)
    db.add(chat)
    await db.flush()
    db.add_all(
        [
            ChatMember(chat_id=chat.id, user_id=user_id),
            NotificationsChat(chat_id=chat.id, user_id=user_id),
        ]
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise
    return chat


async def get_direct_chat(db: AsyncSession, user_a: UUID, user_b: UUID) -> Chat | None:
    """Look up an existing direct chat between two users.

    Args:
        db: Async database session.
        user_a: One of the two participants, in either order.
        user_b: The other participant, in either order.

    Returns:
        Chat | None: The chat if found, otherwise None.
    """
    user_lo, user_hi = sorted([user_a, user_b])
    result = await db.execute(
        select(Chat)
        .join(DirectChat, Chat.id == DirectChat.chat_id)
        .where(DirectChat.user_lo == user_lo, DirectChat.user_hi == user_hi)
    )
    return result.scalar_one_or_none()


async def create_direct_chat(
    db: AsyncSession,
    creator_id: UUID,
    peer_id: UUID,
) -> Chat:
    """Create a chat with its direct-chat and membership rows in one transaction.

    Args:
        db: Async database session.
        creator_id: User initiating the chat.
        peer_id: The other participant (equal to creator_id for a self-chat).

    Returns:
        Chat: The newly created chat.

    Raises:
        IntegrityError: If a direct chat between this pair already exists.
    """
    user_lo, user_hi = sorted([creator_id, peer_id])
    chat = Chat(created_by=creator_id)
    db.add(chat)
    await db.flush()
    if creator_id == peer_id:
        members = [ChatMember(chat_id=chat.id, user_id=creator_id)]
    else:
        members = [
            ChatMember(chat_id=chat.id, user_id=creator_id),
            ChatMember(chat_id=chat.id, user_id=peer_id),
        ]
    db.add_all(
        [*members, DirectChat(chat_id=chat.id, user_lo=user_lo, user_hi=user_hi)]
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise
    return chat


async def list_user_chats(
    db: AsyncSession,
    user_id: UUID,
) -> Sequence[tuple[Chat, str | None, str | None]]:
    """Look up a user's chats together with optional group titles/avatars.

    Args:
        db: Async database session.
        user_id: Id of the user to look up chats for.

    Returns:
        Sequence[tuple[Chat, str | None, str | None]]: Chats paired with
            their group title and avatar_url; direct chats have neither.
    """
    result = await db.execute(
        select(Chat, GroupChat.title, GroupChat.avatar_url)
        .outerjoin(GroupChat, GroupChat.chat_id == Chat.id)
        .join(ChatMember, Chat.id == ChatMember.chat_id)
        .where(ChatMember.user_id == user_id)
    )

    return [(chat, title, avatar_url) for chat, title, avatar_url in result.all()]


async def get_last_messages(
    db: AsyncSession, chat_ids: Sequence[UUID]
) -> dict[UUID, Message]:
    """Look up the most recent message for each of the given chats.

    Args:
        db: Async database session.
        chat_ids: Chats to look up the last message for.

    Returns:
        dict[UUID, Message]: Latest message per chat id; chats with no
        messages yet are simply absent from the dict.
    """
    result = await db.execute(
        select(Message)
        .where(Message.chat_id.in_(chat_ids))
        .distinct(Message.chat_id)
        .order_by(Message.chat_id, Message.created_at.desc())
    )
    return {message.chat_id: message for message in result.scalars().all()}


async def list_chat_members(db: AsyncSession, chat_id: UUID) -> Sequence[ChatMember]:
    """Fetch all members of a given chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat.

    Returns:
        Sequence[ChatMember]: A list of chat member records.
    """
    results = await db.execute(select(ChatMember).where(ChatMember.chat_id == chat_id))
    return results.scalars().all()


async def is_user_in_chat(db: AsyncSession, chat_id: UUID, user_id: UUID) -> bool:
    """Check if a specific user is a member of a chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Returns:
        bool: True if the user is a member, False otherwise.
    """
    result = await db.execute(
        select(
            exists().where(
                ChatMember.chat_id == chat_id,
                ChatMember.user_id == user_id,
            )
        )
    )
    return result.scalar()


async def get_chat_and_member(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
) -> tuple[Chat, ChatMember] | None:
    """Return a chat together with the requesting user's membership.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the requesting user.

    Returns:
        tuple[Chat, ChatMember] | None: Chat and membership when the user
            belongs to the chat, otherwise None.
    """
    result = await db.execute(
        select(Chat, ChatMember)
        .join(ChatMember, ChatMember.chat_id == Chat.id)
        .where(
            Chat.id == chat_id,
            ChatMember.user_id == user_id,
        )
    )

    row = result.one_or_none()
    if row is None:
        return None

    chat, member = row
    return chat, member


async def create_message(
    db: AsyncSession,
    chat_id: UUID,
    sender_id: UUID,
    body: str,
    client_msg_id: UUID,
    forwarded_from_message_id: UUID | None = None,
    forwarded_from_sender_id: UUID | None = None,
    reply_to_message_id: UUID | None = None,
    kind: str = "text",
    service_action: str | None = None,
    service_target_message_id: UUID | None = None,
    voice_duration_seconds: int | None = None,
) -> tuple[Message, bool]:
    """Create a new message or return an existing one if client_msg_id is duplicated.

    Args:
        db: Async database session.
        chat_id: Id of the chat where message is sent.
        sender_id: Id of the user sending the message.
        body: Text content of the message.
        client_msg_id: Idempotency key generated by the client.
        forwarded_from_message_id: Id of the original message, if this is a
            forwarded copy.
        forwarded_from_sender_id: Id of the original message's sender, if
            this is a forwarded copy.
        reply_to_message_id: Id of the message being replied to, if any.
        kind: "text" (default) or "service".
        service_action: Machine-readable action name, only for a service
            message (e.g. "message_pinned").
        service_target_message_id: Id of the message a service message is
            about, if any.
        voice_duration_seconds: Length of the recording, only for a voice
            message.

    Doesn't commit — callers that also need to attach files in the same
    request (e.g. `send_message`) do that first and commit once at the
    end, so a crash between the two can never save one without the other.

    Returns:
        tuple[Message, bool]: The message row, and True if it was newly
        created (False if an existing row with this client_msg_id was
        returned instead) — callers use this to avoid redoing side effects
        like attaching files on a retried request.
    """
    msg = Message(
        chat_id=chat_id,
        sender_id=sender_id,
        body=body,
        client_msg_id=client_msg_id,
        forwarded_from_message_id=forwarded_from_message_id,
        forwarded_from_sender_id=forwarded_from_sender_id,
        reply_to_message_id=reply_to_message_id,
        kind=kind,
        service_action=service_action,
        service_target_message_id=service_target_message_id,
        voice_duration_seconds=voice_duration_seconds,
    )
    try:
        async with db.begin_nested():
            db.add(msg)
            await db.flush()
        return msg, True
    except IntegrityError:
        result = await db.execute(
            select(Message).where(
                Message.sender_id == sender_id,
                Message.client_msg_id == client_msg_id,
            )
        )
        existing_message = result.scalar_one_or_none()

        if existing_message is None:
            raise

        return existing_message, False


async def get_chat_messages(
    db: AsyncSession, chat_id: UUID, limit: int, before_msg_id: UUID | None
) -> list[Message]:
    """Fetch paginated messages history for a specific chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat to get messages of.
        limit: Max number of messages to return.
        before_msg_id: Optional cursor; if provided, returns messages
            created strictly before this message ID.

    Returns:
        list[Messages]: A list of messages objects, ordered from newest to oldest.
    """
    stmt = (
        select(Message)
        .where(Message.chat_id == chat_id)
        .order_by(Message.id.desc())
        .limit(limit)
    )

    if before_msg_id:
        stmt = stmt.where(Message.id < before_msg_id)

    result = await db.execute(stmt)
    return result.scalars().all()


async def add_attachments(
    db: AsyncSession, message_id: UUID, file_ids: Sequence[UUID]
) -> None:
    """Link a message to its attachment files.

    Doesn't commit — see `create_message`'s docstring for why.

    Args:
        db: Async database session.
        message_id: Id of the message.
        file_ids: Ids of files (owned by file-orchestrator) to attach.
    """
    if not file_ids:
        return
    db.add_all(
        [MessageAttachment(message_id=message_id, file_id=fid) for fid in file_ids]
    )


async def get_attachment_ids(db: AsyncSession, message_id: UUID) -> list[UUID]:
    """Get the attachment file ids for a single message.

    Args:
        db: Async database session.
        message_id: Id of the message.

    Returns:
        list[UUID]: Ids of attached files, in no particular order.
    """
    result = await db.execute(
        select(MessageAttachment.file_id).where(
            MessageAttachment.message_id == message_id
        )
    )
    return list(result.scalars().all())


async def get_attachment_ids_bulk(
    db: AsyncSession, message_ids: Sequence[UUID]
) -> dict[UUID, list[UUID]]:
    """Get attachment file ids for a batch of messages in a single query.

    Args:
        db: Async database session.
        message_ids: Ids of messages to look up attachments for.

    Returns:
        dict[UUID, list[UUID]]: Attachment file ids per message id; messages
        with no attachments are simply absent from the dict.
    """
    result = await db.execute(
        select(MessageAttachment).where(MessageAttachment.message_id.in_(message_ids))
    )
    mapping: dict[UUID, list[UUID]] = {}
    for row in result.scalars().all():
        mapping.setdefault(row.message_id, []).append(row.file_id)
    return mapping


async def user_can_access_file(db: AsyncSession, file_id: UUID, user_id: UUID) -> bool:
    """Check whether a user can see some message that attaches this file.

    This is the authorization rule file-orchestrator uses for downloads —
    deliberately "a message you can see attaches it", not "you were a
    member of the chat it was originally uploaded into": a broadcast
    attaches the same file_id to a different message in every recipient's
    own chat, so only the message-based check authorizes all of them.

    Args:
        db: Async database session.
        file_id: Id of the file (owned by file-orchestrator).
        user_id: Id of the user requesting access.

    Returns:
        bool: True if some chat the user belongs to has a message
            attaching this file.
    """
    result = await db.execute(
        select(
            exists(
                select(MessageAttachment.file_id)
                .join(Message, Message.id == MessageAttachment.message_id)
                .join(ChatMember, ChatMember.chat_id == Message.chat_id)
                .where(
                    MessageAttachment.file_id == file_id,
                    ChatMember.user_id == user_id,
                )
            )
        )
    )
    return result.scalar()


async def get_message(
    db: AsyncSession, chat_id: UUID, message_id: UUID
) -> Message | None:
    """Get a message by id, scoped to a chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat the message must belong to.
        message_id: Id of the message.

    Returns:
        Message | None: The message if found in this chat, otherwise None.
    """
    result = await db.execute(
        select(Message).where(Message.id == message_id, Message.chat_id == chat_id)
    )
    return result.scalar_one_or_none()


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
    if not message_ids:
        return []
    result = await db.execute(select(Message).where(Message.id.in_(message_ids)))
    return result.scalars().all()


async def update_message_body(db: AsyncSession, message: Message, body: str) -> Message:
    """Update a message's text and stamp it as edited.

    Args:
        db: Async database session.
        message: The message row to update.
        body: New text content.

    Returns:
        Message: The updated message.
    """
    message.body = body
    message.edited_at = datetime.now(timezone.utc)
    await db.commit()
    return message


async def soft_delete_message(db: AsyncSession, message: Message) -> Message:
    """Mark a message deleted and clear its text.

    Args:
        db: Async database session.
        message: The message row to delete.

    Returns:
        Message: The updated (deleted) message.
    """
    message.is_deleted = True
    message.body = ""
    await db.commit()
    return message


async def soft_delete_messages(
    db: AsyncSession, messages: Sequence[Message]
) -> list[Message]:
    """Mark several messages deleted and clear their text, in one commit.

    Args:
        db: Async database session.
        messages: The message rows to delete.

    Returns:
        list[Message]: The updated (deleted) messages.
    """
    for message in messages:
        message.is_deleted = True
        message.body = ""
    await db.commit()
    return list(messages)


async def search_messages(
    db: AsyncSession, chat_id: UUID, query: str, limit: int
) -> list[Message]:
    """Search non-deleted messages in a chat by a case-insensitive substring.

    Args:
        db: Async database session.
        chat_id: Id of the chat to search within.
        query: Substring to match against the message body.
        limit: Maximum number of rows to return.

    Returns:
        list[Message]: Matching messages, newest first, capped at limit.
    """
    stmt = (
        select(Message)
        .where(
            Message.chat_id == chat_id,
            Message.is_deleted.is_(False),
            Message.body.ilike(f"%{query}%"),
        )
        .order_by(Message.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    return result.scalars().all()


async def get_read_state(
    db: AsyncSession, chat_id: UUID, user_id: UUID
) -> ChatReadState | None:
    """Get a user's read state for a chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user.

    Returns:
        ChatReadState | None: The read state if it exists, otherwise None.
    """
    return await db.get(ChatReadState, {"chat_id": chat_id, "user_id": user_id})


async def set_read_state(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
    message_id: UUID,
    message_created_at: datetime,
) -> ChatReadState:
    """Create or advance a user's read state for a chat.

    `last_read_at` is the *marked message's own* `created_at`, not the
    time of this call — unread counts compare against it, so using
    "now" here would wrongly mark every message sent between the
    referenced message and this API call as read too (e.g. if the
    client marks an older message read, or the call arrives late).

    Never moves the cursor backward: a stale or out-of-order call
    marking an older message read than what's already recorded is a
    no-op, not a regression that un-reads newer messages.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user marking it read.
        message_id: Id of the last message read.
        message_created_at: `created_at` of the message being marked read.

    Returns:
        ChatReadState: The current (possibly unchanged) read state.
    """
    state = await get_read_state(db, chat_id, user_id)
    if state is None:
        state = ChatReadState(chat_id=chat_id, user_id=user_id)
        db.add(state)
    elif state.last_read_at >= message_created_at:
        return state

    state.last_read_message_id = message_id
    state.last_read_at = message_created_at
    await db.commit()
    return state


async def count_unread_bulk(
    db: AsyncSession, user_id: UUID, chat_ids: Sequence[UUID]
) -> dict[UUID, int]:
    """Count unread messages per chat for a user in a single query.

    A message counts as unread if it wasn't sent by this user and was
    created after their last recorded read timestamp for that chat (or
    every message from others counts if they've never read the chat).

    Args:
        db: Async database session.
        user_id: Id of the user to count unread messages for.
        chat_ids: Chats to compute unread counts for.

    Returns:
        dict[UUID, int]: Unread count per chat id; chats with zero unread
        (including chats with no messages at all) are simply absent.
    """
    read_at_subquery = (
        select(ChatReadState.last_read_at)
        .where(
            ChatReadState.chat_id == Message.chat_id,
            ChatReadState.user_id == user_id,
        )
        .correlate(Message)
        .scalar_subquery()
    )
    stmt = (
        select(Message.chat_id, func.count())
        .where(
            Message.chat_id.in_(chat_ids),
            Message.sender_id != user_id,
            Message.is_deleted.is_(False),
            or_(read_at_subquery.is_(None), Message.created_at > read_at_subquery),
        )
        .group_by(Message.chat_id)
    )
    result = await db.execute(stmt)
    return dict(result.all())


async def list_chat_peer_ids(
    db: AsyncSession,
    user_id: UUID,
) -> Sequence[UUID]:
    """Return users who share at least one chat with the given user.

    Args:
        db: Async database session.
        user_id: ID of the user whose chat peers should be found.

    Returns:
        Sequence[UUID]: Unique IDs of other chat members, ordered by ID.
    """
    user_chat_ids = select(ChatMember.chat_id).where(ChatMember.user_id == user_id)

    result = await db.execute(
        select(ChatMember.user_id)
        .where(
            ChatMember.chat_id.in_(user_chat_ids),
            ChatMember.user_id != user_id,
        )
        .distinct()
        .order_by(ChatMember.user_id)
    )

    return result.scalars().all()


async def create_group_chat(
    db: AsyncSession,
    creator_id: UUID,
    title: str,
    member_ids: Sequence[UUID],
) -> Chat:
    """Create a group chat and its membership rows in one transaction.

    Args:
        db: Async database session.
        creator_id: User creating the group.
        title: Group title.
        member_ids: Users invited to the group, excluding the creator.

    Returns:
        Chat: The newly created group chat.
    """
    chat = Chat(type="group", created_by=creator_id)
    db.add(chat)
    await db.flush()

    members = [
        ChatMember(
            chat_id=chat.id,
            user_id=creator_id,
            role="owner",
        ),
        *[
            ChatMember(
                chat_id=chat.id,
                user_id=member_id,
                role="member",
            )
            for member_id in member_ids
        ],
    ]

    db.add_all(
        [
            GroupChat(chat_id=chat.id, title=title),
            *members,
        ]
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise

    return chat


async def add_chat_members(
    db: AsyncSession,
    chat_id: UUID,
    user_ids: Sequence[UUID],
) -> None:
    """Add users to a chat, ignoring existing memberships.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_ids: Ids of users to add with the member role.
    """
    if not user_ids:
        return

    statement = (
        pg_insert(ChatMember)
        .values(
            [
                {
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "role": "member",
                }
                for user_id in user_ids
            ]
        )
        .on_conflict_do_nothing(index_elements=["chat_id", "user_id"])
    )

    await db.execute(statement)
    await db.commit()


async def remove_chat_member(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
) -> None:
    """Remove a user from a chat.

    Args:
        db: Async database session.
        chat_id: Id of the chat.
        user_id: Id of the user to remove.
    """
    await db.execute(
        delete(ChatMember).where(
            ChatMember.chat_id == chat_id,
            ChatMember.user_id == user_id,
        )
    )
    await db.commit()


async def get_direct_chat_ids_for_user(db: AsyncSession, user_id: UUID) -> list[UUID]:
    """List every direct (1:1) chat this user is part of.

    Args:
        db: Async database session.
        user_id: Id of the user.

    Returns:
        list[UUID]: Ids of the user's direct chats.
    """
    result = await db.execute(
        select(DirectChat.chat_id).where(
            or_(DirectChat.user_lo == user_id, DirectChat.user_hi == user_id)
        )
    )
    return list(result.scalars().all())


async def get_other_direct_chat_member(
    db: AsyncSession, chat_id: UUID, user_id: UUID
) -> UUID | None:
    """Find the other participant of a direct chat, if any (self-chats have none).

    Args:
        db: Async database session.
        chat_id: Id of the direct chat.
        user_id: Id of the user to exclude.

    Returns:
        UUID | None: The other member's id, or None for a self-chat.
    """
    result = await db.execute(
        select(ChatMember.user_id).where(
            ChatMember.chat_id == chat_id, ChatMember.user_id != user_id
        )
    )
    return result.scalar_one_or_none()


async def delete_chats(db: AsyncSession, chat_ids: Sequence[UUID]) -> None:
    """Hard-delete chats and everything under them.

    Removes messages, attachment links, read states, and direct/group
    subtype rows too. No `ON DELETE CASCADE` is configured on these
    foreign keys, so children are removed first, in dependency order.

    Args:
        db: Async database session.
        chat_ids: Ids of the chats to delete entirely.
    """
    if not chat_ids:
        return

    message_ids = select(Message.id).where(Message.chat_id.in_(chat_ids))
    await db.execute(
        delete(MessageAttachment).where(MessageAttachment.message_id.in_(message_ids))
    )
    await db.execute(delete(ChatReadState).where(ChatReadState.chat_id.in_(chat_ids)))
    await db.execute(delete(Message).where(Message.chat_id.in_(chat_ids)))
    await db.execute(delete(ChatMember).where(ChatMember.chat_id.in_(chat_ids)))
    await db.execute(delete(DirectChat).where(DirectChat.chat_id.in_(chat_ids)))
    await db.execute(delete(GroupChat).where(GroupChat.chat_id.in_(chat_ids)))
    await db.execute(delete(Chat).where(Chat.id.in_(chat_ids)))
    await db.commit()


async def get_group_memberships_for_user(
    db: AsyncSession, user_id: UUID
) -> list[tuple[UUID, str]]:
    """List (chat_id, role) for every group chat this user belongs to.

    Args:
        db: Async database session.
        user_id: Id of the user.

    Returns:
        list[tuple[UUID, str]]: Group chat id paired with this user's role
            in it ("owner" or "member").
    """
    result = await db.execute(
        select(ChatMember.chat_id, ChatMember.role)
        .join(Chat, Chat.id == ChatMember.chat_id)
        .where(ChatMember.user_id == user_id, Chat.type == "group")
    )
    return list(result.all())


async def get_oldest_other_member(
    db: AsyncSession, chat_id: UUID, exclude_user_id: UUID
) -> UUID | None:
    """Find the longest-tenured remaining member of a group, if any.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        exclude_user_id: The departing member, never returned.

    Returns:
        UUID | None: The oldest other member's id, or None if they were the
            only one left.
    """
    result = await db.execute(
        select(ChatMember.user_id)
        .where(ChatMember.chat_id == chat_id, ChatMember.user_id != exclude_user_id)
        .order_by(ChatMember.joined_at)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def transfer_group_ownership(
    db: AsyncSession, chat_id: UUID, new_owner_id: UUID
) -> None:
    """Make another existing member the group's owner.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        new_owner_id: Id of the member becoming the new owner.
    """
    await db.execute(
        update(ChatMember)
        .where(ChatMember.chat_id == chat_id, ChatMember.user_id == new_owner_id)
        .values(role="owner")
    )
    await db.commit()


async def update_group_title(
    db: AsyncSession,
    chat_id: UUID,
    title: str,
) -> bool:
    """Update a group chat title.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        title: New group title.

    Returns:
        bool: True if the group row was updated.
    """
    result = await db.execute(
        update(GroupChat)
        .where(GroupChat.chat_id == chat_id)
        .values(title=title)
        .returning(GroupChat.chat_id)
    )
    await db.commit()

    return result.scalar_one_or_none() is not None


async def update_group_avatar_url(
    db: AsyncSession, chat_id: UUID, avatar_url: str | None
) -> bool:
    """Update (or clear) a group chat's avatar_url.

    Args:
        db: Async database session.
        chat_id: Id of the group chat.
        avatar_url: New avatar URL, or None to clear it.

    Returns:
        bool: True if the group row was updated.
    """
    result = await db.execute(
        update(GroupChat)
        .where(GroupChat.chat_id == chat_id)
        .values(avatar_url=avatar_url)
        .returning(GroupChat.chat_id)
    )
    await db.commit()

    return result.scalar_one_or_none() is not None
