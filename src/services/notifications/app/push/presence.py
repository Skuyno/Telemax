"""Read-only access to ws-gateway's online/offline presence in Redis.

Same key scheme as `ws-gateway/internal/presence/redis.go` (`onlineKey`):
`user:<id>:online` -> the string "true" while online, absent once expired
or explicitly cleared. This service only ever reads these keys — writing
them is ws-gateway's exclusive job (it owns the WebSocket connections the
status is derived from).
"""

from uuid import UUID

import redis.asyncio as redis

from app.config import settings

_client: redis.Redis | None = None


def _get_client() -> redis.Redis:
    """Lazily create the shared Redis client."""
    global _client
    if _client is None:
        _client = redis.Redis(
            host=settings.redis_host, port=settings.redis_port, decode_responses=True
        )
    return _client


async def is_online(user_id: UUID) -> bool:
    """Check whether a user currently has an active WebSocket connection.

    Args:
        user_id: Id of the user to check.

    Returns:
        bool: True if ws-gateway considers the user online.
    """
    value = await _get_client().get(f"user:{user_id}:online")
    return value == "true"


async def close() -> None:
    """Close the Redis connection pool on shutdown."""
    if _client is not None:
        await _client.aclose()
