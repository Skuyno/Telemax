"""Tests for resolve_target's path-segment -> upstream service mapping."""

import pytest
from fastapi import HTTPException

from app.config import settings
from app.router import resolve_target


@pytest.mark.parametrize(
    "path,expected_url",
    [
        ("auth/login", settings.identity_url),
        ("users/some-id", settings.identity_url),
        ("me/avatar", settings.identity_url),
        ("password/reset", settings.identity_url),
        ("admin/accounts", settings.administration_url),
        ("chats/some-id/messages", settings.communication_url),
        ("files/some-id", settings.file_orchestrator_url),
        ("push/subscriptions", settings.notifications_url),
        ("push/vapid-public-key", settings.notifications_url),
    ],
)
def test_resolve_target_maps_known_segments(path: str, expected_url: str):
    """Each known first path segment resolves to its owning service."""
    assert resolve_target(path) == expected_url


def test_resolve_target_404s_for_an_unknown_segment():
    """A path whose first segment belongs to no service is rejected."""
    with pytest.raises(HTTPException) as exc_info:
        resolve_target("something-unknown/path")
    assert exc_info.value.status_code == 404
