"""Tests for deciding whether to push a notification for a new message."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pywebpush import WebPushException

from app.push import repository as push_repository
from app.push.dispatcher import handle_message_created


async def _register(db_session_maker, user_id: str, endpoint: str) -> None:
    async with db_session_maker() as db:
        await push_repository.upsert_subscription(
            db, user_id, endpoint, "p256dh", "auth", "test-agent"
        )


def _event(
    chat_id: str,
    sender_id: str,
    recipient_ids: list[str],
    body: str = "hello",
    kind: str = "text",
    attachment_file_ids: list[str] | None = None,
    **extra,
) -> dict:
    return {
        "id": str(uuid4()),
        "chat_id": chat_id,
        "sender_id": sender_id,
        "recipient_ids": recipient_ids,
        "body": body,
        "attachment_file_ids": attachment_file_ids or [],
        "created_at": "2026-12-06T12:00:00+00:00",
        "kind": kind,
        **extra,
    }


async def test_pushes_to_an_offline_recipients_subscription(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """A plain text message pushes to an offline recipient's subscription."""
    sender_id = seed_identity_user(username="alice", display_name="Alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(
        _event(chat_id, sender_id, [sender_id, recipient_id], body="hi bob")
    )

    assert len(sent_pushes) == 1
    import json

    payload = json.loads(sent_pushes[0]["data"])
    assert payload["sender_name"] == "Alice"
    assert payload["preview"] == "hi bob"
    assert payload["chat_id"] == chat_id


async def test_sender_never_gets_pushed_their_own_message(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """The sender is excluded from push targets even if listed as a recipient."""
    sender_id = seed_identity_user(username="alice")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, sender_id, "https://push.example.com/alice")

    await handle_message_created(_event(chat_id, sender_id, [sender_id]))

    assert sent_pushes == []


async def test_skips_push_when_recipient_is_online(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """An online recipient (active WebSocket) doesn't get a redundant push."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    with patch(
        "app.push.dispatcher.presence.is_online", AsyncMock(return_value=True)
    ):
        await handle_message_created(
            _event(chat_id, sender_id, [sender_id, recipient_id])
        )

    assert sent_pushes == []


async def test_skips_push_when_notifications_disabled(
    db_session_maker, seed_identity_user, seed_chat, identity_settings, sent_pushes
):
    """A recipient with notifications_enabled=False never gets pushed."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    identity_settings[recipient_id] = {"notifications_enabled": False}
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(_event(chat_id, sender_id, [sender_id, recipient_id]))

    assert sent_pushes == []


async def test_skips_push_when_chat_is_muted(
    db_session_maker, seed_identity_user, seed_chat, muted_chats, sent_pushes
):
    """A recipient who muted this specific chat doesn't get pushed."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    muted_chats.add((chat_id, recipient_id))
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(_event(chat_id, sender_id, [sender_id, recipient_id]))

    assert sent_pushes == []


async def test_skips_push_for_a_service_message(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """Service messages (e.g. pin notices) never trigger a push."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(
        _event(chat_id, sender_id, [sender_id, recipient_id], kind="service")
    )

    assert sent_pushes == []


async def test_voice_message_gets_a_fixed_preview(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """A voice message's preview is a fixed indicator, not its (empty) body."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(
        _event(
            chat_id,
            sender_id,
            [sender_id, recipient_id],
            body="",
            kind="voice",
            attachment_file_ids=[str(uuid4())],
        )
    )

    import json

    payload = json.loads(sent_pushes[0]["data"])
    assert "Голосовое" in payload["preview"]


async def test_text_message_with_attachments_appends_file_words(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """A text message with N attachments appends "Файл" N times to the preview."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/bob")

    await handle_message_created(
        _event(
            chat_id,
            sender_id,
            [sender_id, recipient_id],
            body="check these out",
            attachment_file_ids=[str(uuid4()), str(uuid4())],
        )
    )

    import json

    payload = json.loads(sent_pushes[0]["data"])
    assert payload["preview"] == "check these out Файл, Файл"


async def test_pushes_to_every_subscription_a_recipient_has(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """A recipient with multiple devices gets a push to each subscription."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/phone")
    await _register(db_session_maker, recipient_id, "https://push.example.com/laptop")

    await handle_message_created(_event(chat_id, sender_id, [sender_id, recipient_id]))

    assert len(sent_pushes) == 2


async def test_gone_subscription_is_pruned_on_404(
    db_session_maker, seed_identity_user, seed_chat, sent_pushes
):
    """A 404/410 from the push service deletes the stale subscription."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")
    await _register(db_session_maker, recipient_id, "https://push.example.com/dead")

    def _raise_gone(**kwargs):
        raise WebPushException("gone", response=_FakeResponse(410))

    with patch("app.push.dispatcher.webpush", side_effect=_raise_gone):
        await handle_message_created(
            _event(chat_id, sender_id, [sender_id, recipient_id])
        )

    from sqlalchemy import select

    from app.push.models import PushSubscription

    async with db_session_maker() as db:
        result = await db.execute(
            select(PushSubscription).where(
                PushSubscription.endpoint == "https://push.example.com/dead"
            )
        )
        assert result.scalars().all() == []


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code
        self.reason = "Gone"
        self.text = ""


async def test_no_subscriptions_is_a_no_op(seed_identity_user, seed_chat, sent_pushes):
    """A recipient worth pushing to, but with no registered device, is just skipped."""
    sender_id = seed_identity_user(username="alice")
    recipient_id = seed_identity_user(username="bob")
    chat_id = seed_chat(chat_type="direct")

    await handle_message_created(_event(chat_id, sender_id, [sender_id, recipient_id]))

    assert sent_pushes == []
