"""Lazily generates and caches this service's VAPID key pair.

Generated on first use rather than provisioned as a config secret — see
app/push/models.py:VapidKeyPair for why. Cached in-process after the first
load since it never changes once created (this service only ever runs a
single instance, same as every other service in this project).
"""

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid
from py_vapid.utils import b64urlencode
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.push import repository as push_repository

_cached_vapid: Vapid | None = None


def _public_key_b64(vapid: Vapid) -> str:
    """Encode a VAPID public key the way browsers expect `applicationServerKey`."""
    raw = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return b64urlencode(raw)


async def _load_or_generate(db: AsyncSession) -> Vapid:
    """Get the stored key pair, generating and persisting one if there isn't one yet.

    Args:
        db: Async database session.

    Returns:
        Vapid: Loaded (or newly generated) VAPID key pair.
    """
    row = await push_repository.get_vapid_key_pair(db)
    if row is not None:
        return Vapid.from_pem(row.private_key_pem.encode("utf-8"))

    vapid = Vapid()
    vapid.generate_keys()
    private_key_pem = vapid.private_pem().decode("utf-8")
    public_key_b64 = _public_key_b64(vapid)

    try:
        await push_repository.create_vapid_key_pair(
            db, private_key_pem, public_key_b64
        )
    except IntegrityError:
        # Lost a race with another request generating the first key pair at
        # the same time — use whichever one actually landed, not our own.
        await db.rollback()
        row = await push_repository.get_vapid_key_pair(db)
        if row is None:
            raise
        return Vapid.from_pem(row.private_key_pem.encode("utf-8"))

    return vapid


async def get_vapid(db: AsyncSession) -> Vapid:
    """Get this service's VAPID key pair, generating one on first call ever.

    Args:
        db: Async database session.

    Returns:
        Vapid: The key pair, ready to pass as `vapid_private_key` to pywebpush.
    """
    global _cached_vapid
    if _cached_vapid is None:
        _cached_vapid = await _load_or_generate(db)
    return _cached_vapid


async def get_vapid_public_key(db: AsyncSession) -> str:
    """Get this service's VAPID public key, in browser-ready base64url form.

    Args:
        db: Async database session.

    Returns:
        str: base64url-encoded uncompressed public key point.
    """
    vapid = await get_vapid(db)
    return _public_key_b64(vapid)
