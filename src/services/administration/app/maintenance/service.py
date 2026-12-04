"""Role enforcement and a narrow client for the private host Unix socket."""

from uuid import UUID

import httpx
from fastapi import HTTPException

from app.accounts.service import fetch_role
from app.config import settings
from app.roles import SUPERUSER


async def require_superuser(caller_id: UUID) -> None:
    """Fetch the current role on every request, including operation status reads."""
    try:
        role = await fetch_role(caller_id)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Identity is unavailable") from exc
    if role is None:
        raise HTTPException(401, "User not found")
    if role != SUPERUSER:
        raise HTTPException(403, "Superuser role required")


async def request_control(method: str, path: str, body=None):
    """Contact the configured Unix socket only; never forward auth or user headers."""
    if not settings.maintenance_socket:
        raise HTTPException(503, "Maintenance runner is not configured")
    transport = httpx.AsyncHTTPTransport(uds=settings.maintenance_socket)
    try:
        async with httpx.AsyncClient(transport=transport, timeout=30) as client:
            response = await client.request(
                method, "http://maintenance" + path, json=body
            )
        if response.status_code >= 400:
            status = (
                response.status_code
                if response.status_code in (400, 404, 409, 503)
                else 503
            )
            raise HTTPException(
                status,
                "Maintenance request rejected; check operation status or operator CLI",
            )
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Maintenance runner is unavailable") from exc
