"""Pydantic schemas for chats."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CreateDirectChatRequest(BaseModel):
    """Create direct chat request."""

    peer_user_id: UUID


class CreateDirectChatResponse(BaseModel):
    """Create direct chat response."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID


class MessagePreview(BaseModel):
    """Preview of a chat's most recent message."""

    model_config = ConfigDict(from_attributes=True)

    body: str
    sender_id: UUID
    created_at: datetime
    kind: Literal["text", "service", "voice"] = "text"
    service_action: str | None = None
    service_target_message_id: UUID | None = None
    voice_duration_seconds: int | None = None


class ChatResponse(BaseModel):
    """Chat list item with its type, title, unread count, and last message."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    type: Literal["direct", "group", "notifications"]
    title: str | None = None
    avatar_url: str | None = None
    last_message: MessagePreview | None
    unread_count: int = 0
    is_pinned: bool = False


class ChatMembersResponse(BaseModel):
    """somtehing."""

    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    role: str
    joined_at: datetime


class SendMessageRequest(BaseModel):
    """Message request.

    `kind="voice"` marks this as a voice message rather than plain text:
    `attachment_file_ids` must then contain exactly one already-uploaded
    audio file, and `voice_duration_seconds` must be given (the recording's
    length, for the player UI — it isn't derived from the audio file
    server-side). "service" is never accepted from a client — those are
    only ever created internally (see app/pins/service.py).
    """

    body: str
    client_msg_id: UUID
    attachment_file_ids: list[UUID] = Field(default_factory=list)
    reply_to_message_id: UUID | None = None
    kind: Literal["text", "voice"] = "text"
    voice_duration_seconds: int | None = Field(default=None, gt=0)


class EditMessageRequest(BaseModel):
    """Request to edit an existing message's text."""

    body: str = Field(min_length=1)


class MarkChatReadRequest(BaseModel):
    """Request to mark a chat read up to (and including) a given message."""

    last_read_message_id: UUID


class MessageResponse(BaseModel):
    """Message Response."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    chat_id: UUID
    sender_id: UUID
    body: str
    edited_at: datetime | None
    is_deleted: bool
    created_at: datetime
    attachment_file_ids: list[UUID] = Field(default_factory=list)
    forwarded_from_message_id: UUID | None = None
    forwarded_from_sender_id: UUID | None = None
    reply_to_message_id: UUID | None = None
    kind: Literal["text", "service", "voice"] = "text"
    service_action: str | None = None
    service_target_message_id: UUID | None = None
    voice_duration_seconds: int | None = None


_MAX_BULK_MESSAGE_IDS = 100


class ForwardMessageRequest(BaseModel):
    """Request to forward one or more existing messages into another chat.

    All source messages must belong to the same chat. One client_msg_id
    covers the whole batch for idempotency — each forwarded message's own
    (internal) client_msg_id is derived from it, so retrying the exact
    same request never creates duplicates.
    """

    source_chat_id: UUID
    source_message_ids: list[UUID] = Field(
        min_length=1, max_length=_MAX_BULK_MESSAGE_IDS
    )
    client_msg_id: UUID


class DeleteMessagesRequest(BaseModel):
    """Request to delete one or more of the caller's own messages at once."""

    message_ids: list[UUID] = Field(min_length=1, max_length=_MAX_BULK_MESSAGE_IDS)


class CreateGroupChatRequest(BaseModel):
    """Request to create a group chat."""

    title: str = Field(min_length=1, max_length=128)
    member_ids: list[UUID] = Field(default_factory=list)


class CreateGroupChatResponse(BaseModel):
    """Response returned after creating a group chat."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID


class AddGroupMembersRequest(BaseModel):
    """Request to add users to a group chat."""

    user_ids: list[UUID] = Field(min_length=1)


class UpdateGroupChatRequest(BaseModel):
    """Request to update a group chat."""

    title: str = Field(min_length=1, max_length=128)
