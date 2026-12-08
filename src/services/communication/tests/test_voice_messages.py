"""Tests for voice messages (kind="voice")."""

from uuid import uuid4

from httpx import AsyncClient


async def _create_chat(client: AsyncClient, creator_id: str, peer_id: str) -> str:
    resp = await client.post(
        "/chats/direct",
        json={"peer_user_id": peer_id},
        headers={"X-User-Id": creator_id},
    )
    return resp.json()["id"]


async def test_send_voice_message(client: AsyncClient):
    """A valid voice message is saved with its kind and duration."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))
    file_id = str(uuid4())

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [file_id],
            "kind": "voice",
            "voice_duration_seconds": 12,
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["kind"] == "voice"
    assert body["voice_duration_seconds"] == 12
    assert body["attachment_file_ids"] == [file_id]


async def test_voice_message_requires_exactly_one_attachment(client: AsyncClient):
    """A voice message with zero or several attachments is rejected."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [],
            "kind": "voice",
            "voice_duration_seconds": 5,
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4()), str(uuid4())],
            "kind": "voice",
            "voice_duration_seconds": 5,
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400


async def test_voice_message_requires_duration(client: AsyncClient):
    """A voice message without voice_duration_seconds is rejected."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4())],
            "kind": "voice",
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400


async def test_voice_message_duration_cap(client: AsyncClient):
    """An absurdly long voice message duration is rejected."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4())],
            "kind": "voice",
            "voice_duration_seconds": 601,
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400


async def test_text_message_cannot_set_voice_duration(client: AsyncClient):
    """A plain text message setting voice_duration_seconds is rejected."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))

    resp = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "hello",
            "client_msg_id": str(uuid4()),
            "voice_duration_seconds": 5,
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400


async def test_cannot_edit_a_voice_message(client: AsyncClient):
    """A voice message has no text body to replace — editing is rejected."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))

    sent = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4())],
            "kind": "voice",
            "voice_duration_seconds": 5,
        },
        headers={"X-User-Id": sender_id},
    )
    message_id = sent.json()["id"]

    resp = await client.patch(
        f"/chats/{chat_id}/messages/{message_id}",
        json={"body": "nope"},
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 400


async def test_forwarding_a_voice_message_preserves_kind_and_duration(
    client: AsyncClient,
):
    """A forwarded voice message is still a voice message in the target chat."""
    sender_id = str(uuid4())
    source_chat_id = await _create_chat(client, sender_id, str(uuid4()))
    sent = await client.post(
        f"/chats/{source_chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4())],
            "kind": "voice",
            "voice_duration_seconds": 9,
        },
        headers={"X-User-Id": sender_id},
    )
    source_message_id = sent.json()["id"]

    target_chat_resp = await client.post(
        "/chats/direct",
        json={"peer_user_id": str(uuid4())},
        headers={"X-User-Id": sender_id},
    )
    target_chat_id = target_chat_resp.json()["id"]

    resp = await client.post(
        f"/chats/{target_chat_id}/messages/forward",
        json={
            "source_chat_id": source_chat_id,
            "source_message_ids": [source_message_id],
            "client_msg_id": str(uuid4()),
        },
        headers={"X-User-Id": sender_id},
    )
    assert resp.status_code == 201
    forwarded = resp.json()[0]
    assert forwarded["kind"] == "voice"
    assert forwarded["voice_duration_seconds"] == 9


async def test_can_reply_to_a_voice_message(client: AsyncClient):
    """Replying to a voice message is allowed (only service messages are blocked)."""
    sender_id = str(uuid4())
    chat_id = await _create_chat(client, sender_id, str(uuid4()))
    voice = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "",
            "client_msg_id": str(uuid4()),
            "attachment_file_ids": [str(uuid4())],
            "kind": "voice",
            "voice_duration_seconds": 3,
        },
        headers={"X-User-Id": sender_id},
    )
    voice_message_id = voice.json()["id"]

    reply = await client.post(
        f"/chats/{chat_id}/messages",
        json={
            "body": "nice recording",
            "client_msg_id": str(uuid4()),
            "reply_to_message_id": voice_message_id,
        },
        headers={"X-User-Id": sender_id},
    )
    assert reply.status_code == 201
    assert reply.json()["reply_to_message_id"] == voice_message_id
