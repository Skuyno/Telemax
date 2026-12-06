"""Shared fixtures for notifications tests."""

import asyncio
import os
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.database import Base
from app.dependencies import get_async_db
from app.main import app

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:mysecretpassword@localhost:5430/"
    "test_telemax_notifications",
)

# NullPool: no connection is kept alive between uses, so nothing here ever
# survives past the event loop it was created on.
test_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
test_session_maker = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(scope="session")
def create_models():
    """Create tables in the test database once per test run."""

    async def _create():
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create())


@pytest.fixture
async def db_session_maker(create_models):
    """Expose the raw test session factory for tests that need direct DB access."""
    yield test_session_maker


@pytest.fixture(autouse=True)
async def _dispatcher_uses_test_db(create_models):
    """Point the dispatcher's own `async_session_maker()` at the test database.

    `handle_message_created` isn't an HTTP route — it opens its own session
    via `app.database.async_session_maker` directly (same as it does in
    production, reacting to a NATS event), so the `client` fixture's
    `get_async_db` dependency override doesn't reach it. This is the
    dispatcher-test equivalent of that override.
    """
    with patch("app.push.dispatcher.async_session_maker", test_session_maker):
        try:
            yield
        finally:
            async with test_engine.begin() as conn:
                await conn.execute(text("TRUNCATE push_subscriptions"))


@pytest.fixture
async def client(create_models):
    """HTTP client wired to the app with the test database."""

    async def override_get_db():
        async with test_session_maker() as session:
            yield session

    app.dependency_overrides[get_async_db] = override_get_db
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()
        async with test_engine.begin() as conn:
            await conn.execute(text("TRUNCATE push_subscriptions, vapid_key_pair"))


def _account_payload(user_id: str, **overrides) -> dict:
    payload = {
        "id": user_id,
        "username": f"user-{user_id[:8]}",
        "email": None,
        "phone": None,
        "display_name": None,
        "avatar_url": None,
        "created_at": "2026-01-01T00:00:00Z",
        "role": "user",
        "blocked": False,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def identity_users():
    """In-memory {user_id_str: profile overrides} fake identity backend."""
    return {}


@pytest.fixture
def identity_settings():
    """In-memory {user_id_str: {"notifications_enabled": bool}} fake settings."""
    return {}


@pytest.fixture
def chat_infos():
    """In-memory {chat_id_str: {"id", "type", "title", "avatar_url"}} fake chats."""
    return {}


@pytest.fixture
def muted_chats():
    """(chat_id_str, user_id_str) pairs the fake communication backend reports muted."""
    return set()


@pytest.fixture(autouse=True)
def mock_internal_services(
    identity_users, identity_settings, chat_infos, muted_chats
):
    """Mock outbound httpx.AsyncClient GETs made by app.push.dispatcher."""

    def _dispatch_get(url, **kwargs):
        if "/internal/users/" in url and url.endswith("/settings"):
            user_id = url.rsplit("/", 2)[-2]
            enabled = identity_settings.get(user_id, {}).get(
                "notifications_enabled", True
            )
            return Response(
                200,
                json={"user_id": user_id, "notifications_enabled": enabled},
                request=Request("GET", url),
            )
        if "/internal/users/" in url:
            user_id = url.rsplit("/", 1)[-1]
            if user_id not in identity_users:
                return Response(404, json={}, request=Request("GET", url))
            return Response(
                200,
                json=_account_payload(user_id, **identity_users[user_id]),
                request=Request("GET", url),
            )
        if "/internal/chats/" in url and "/settings/" in url:
            parts = url.rsplit("/", 3)
            chat_id, user_id = parts[-3], parts[-1]
            muted = (chat_id, user_id) in muted_chats
            return Response(
                200,
                json={"notifications_muted": muted},
                request=Request("GET", url),
            )
        if "/internal/chats/" in url:
            chat_id = url.rsplit("/", 1)[-1]
            if chat_id not in chat_infos:
                return Response(404, json={}, request=Request("GET", url))
            return Response(200, json=chat_infos[chat_id], request=Request("GET", url))
        raise AssertionError(f"unexpected GET {url}")

    mock_client_instance = AsyncMock()
    mock_client_instance.__aenter__.return_value = mock_client_instance
    mock_client_instance.get.side_effect = _dispatch_get

    with patch(
        "app.push.dispatcher.httpx.AsyncClient", return_value=mock_client_instance
    ):
        yield


@pytest.fixture
def seed_identity_user(identity_users):
    """Register a fake identity user the dispatcher can look up."""

    def _seed(**overrides) -> str:
        user_id = str(uuid4())
        identity_users[user_id] = overrides
        return user_id

    return _seed


@pytest.fixture
def seed_chat(chat_infos):
    """Register a fake chat the dispatcher can look up."""

    def _seed(
        chat_type: str = "direct", title: str | None = None, avatar_url=None
    ) -> str:
        chat_id = str(uuid4())
        chat_infos[chat_id] = {
            "id": chat_id,
            "type": chat_type,
            "title": title,
            "avatar_url": avatar_url,
        }
        return chat_id

    return _seed


@pytest.fixture(autouse=True)
def mock_presence():
    """Mock ws-gateway presence — everyone offline by default.

    Tests that need an "online" recipient (to assert push is skipped)
    override `app.push.presence.is_online`'s return explicitly.
    """
    with patch("app.push.dispatcher.presence.is_online", AsyncMock(return_value=False)):
        yield


@pytest.fixture
def sent_pushes():
    """Records of (subscription_info, data, vapid_claims) passed to webpush()."""
    return []


@pytest.fixture(autouse=True)
def mock_webpush(sent_pushes):
    """Mock pywebpush.webpush — records calls instead of hitting the network."""

    def _fake_webpush(**kwargs):
        sent_pushes.append(kwargs)

    with patch("app.push.dispatcher.webpush", side_effect=_fake_webpush):
        yield
