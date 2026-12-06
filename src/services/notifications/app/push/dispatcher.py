"""Decides whether to push a Web Push notification for a new message.

Triggered by `chat.message.created` (see app/main.py's NATS subscription).
Skipped entirely for a recipient who already has the message delivered in
real time over WebSocket (checked via ws-gateway's presence in Redis) — a
push would just be a redundant, possibly-stale duplicate of something
already on screen; this was an explicit product decision, not a default.

Building the actual notification content (what the OS shows, how several
pushes for the same chat visually stack, what happens on click) is the
frontend's job in its service worker — this module only decides whether to
push at all and sends the raw data a notification needs, nothing more.
"""

import asyncio
import json
import logging
from uuid import UUID

import httpx
from pywebpush import WebPushException, webpush

from app.config import settings
from app.database import async_session_maker
from app.push import presence, vapid
from app.push import repository as push_repository
from app.push.models import PushSubscription

logger = logging.getLogger(__name__)

# A push payload has a hard size ceiling (most push services cap around
# 4KB after encryption overhead) — keep the preview well under that.
_MAX_PREVIEW_LENGTH = 200
_VOICE_PREVIEW = "\U0001f3a4 Голосовое сообщение"


async def _fetch_json(url: str) -> dict | None:
    """GET a URL and return its JSON body, or None for a 404.

    Args:
        url: The internal endpoint to call.

    Returns:
        dict | None: Decoded JSON body, or None if the resource is gone.
    """
    async with httpx.AsyncClient() as client:
        response = await client.get(url)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def _build_preview(kind: str, body: str, attachment_count: int) -> str:
    """Build the notification preview text for a message.

    Args:
        kind: The message's kind ("text" or "voice").
        body: The message's text (empty for a voice message).
        attachment_count: Number of generic file attachments on the message.

    Returns:
        str: Preview text — a fixed voice-message indicator, or the body
        text with "Файл" appended once per attachment.
    """
    if kind == "voice":
        return _VOICE_PREVIEW

    preview = body[:_MAX_PREVIEW_LENGTH]
    if attachment_count:
        files = ", ".join(["Файл"] * attachment_count)
        preview = f"{preview} {files}".strip() if preview else files
    return preview


async def _should_notify(chat_id: UUID, recipient_id: UUID) -> bool:
    """Decide whether a recipient should get a push for this message.

    Args:
        chat_id: Id of the chat the message was sent in.
        recipient_id: Id of the user being considered for a push.

    Returns:
        bool: True if a push should be sent.
    """
    if await presence.is_online(recipient_id):
        return False

    user_settings = await _fetch_json(
        f"{settings.identity_url}/internal/users/{recipient_id}/settings"
    )
    if user_settings is not None and not user_settings.get(
        "notifications_enabled", True
    ):
        return False

    chat_settings = await _fetch_json(
        f"{settings.communication_url}/internal/chats/{chat_id}/settings/{recipient_id}"
    )
    if chat_settings is not None and chat_settings.get("notifications_muted", False):
        return False

    return True


async def _send_to_subscription(
    db, vapid_keys, subscription: PushSubscription, payload: dict
) -> None:
    """Send one push to one subscription, pruning it if it's gone.

    Args:
        db: Async database session.
        vapid_keys: This service's VAPID key pair.
        subscription: The subscription to send to.
        payload: The JSON-serializable notification payload.
    """
    try:
        await asyncio.to_thread(
            webpush,
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {
                    "p256dh": subscription.p256dh_key,
                    "auth": subscription.auth_key,
                },
            },
            data=json.dumps(payload),
            vapid_private_key=vapid_keys,
            vapid_claims={"sub": settings.vapid_subject},
        )
    except WebPushException as exc:
        if exc.status_code in (404, 410):
            # The browser/push service says this subscription no longer
            # exists (uninstalled, permission revoked, expired) — routine,
            # not an error worth logging loudly.
            await push_repository.delete_subscription_by_endpoint(
                db, subscription.endpoint
            )
        else:
            logger.warning("Push delivery failed (%s): %s", exc.status_code, exc)


async def handle_message_created(data: dict) -> None:
    """Handle a `chat.message.created` event: push to offline recipients.

    Args:
        data: The decoded event payload (see
            `app.chats.service.build_message_created_payload` in
            communication for its exact shape).
    """
    kind = data.get("kind", "text")
    if kind == "service":
        # Service messages (e.g. "pinned a message") aren't pushed — not
        # urgent enough to justify an OS notification.
        return

    chat_id = UUID(data["chat_id"])
    sender_id = UUID(data["sender_id"])
    recipient_ids = {UUID(r) for r in data.get("recipient_ids", [])} - {sender_id}
    if not recipient_ids:
        return

    notify_targets = [
        recipient_id
        for recipient_id in recipient_ids
        if await _should_notify(chat_id, recipient_id)
    ]
    if not notify_targets:
        return

    sender = await _fetch_json(f"{settings.identity_url}/internal/users/{sender_id}")
    chat = await _fetch_json(f"{settings.communication_url}/internal/chats/{chat_id}")
    if sender is None or chat is None:
        return

    payload = {
        "message_id": data["id"],
        "chat_id": str(chat_id),
        "chat_type": chat["type"],
        "chat_title": chat["title"],
        "chat_avatar_url": chat["avatar_url"],
        "sender_id": str(sender_id),
        "sender_name": sender.get("display_name") or sender["username"],
        "sender_avatar_url": sender.get("avatar_url"),
        "preview": _build_preview(
            kind, data.get("body", ""), len(data.get("attachment_file_ids", []))
        ),
        "created_at": data.get("created_at"),
    }

    async with async_session_maker() as db:
        vapid_keys = await vapid.get_vapid(db)
        for recipient_id in notify_targets:
            subscriptions = await push_repository.list_subscriptions_for_user(
                db, recipient_id
            )
            for subscription in subscriptions:
                await _send_to_subscription(db, vapid_keys, subscription, payload)
