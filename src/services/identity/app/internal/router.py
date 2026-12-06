"""Routes for inter-service communication.

No auth of their own — these trust the caller (another service on the
internal Docker network), not a user. In particular, the /accounts
endpoints do no role-permission checks: the administration service is
expected to have already decided the requesting user's role allows the
action, before ever calling here.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_async_db
from app.settings import service as settings_service
from app.settings.schemas import UserSettingsResponse
from app.users import repository as users_repository
from app.users import service as users_service
from app.users.schemas import (
    AdminResetPasswordRequest,
    ChangeRoleRequest,
    CreateAccountRequest,
    UsernameAvailableResponse,
    UserResponse,
)

router = APIRouter(prefix="/internal", tags=["Internal"])


@router.get("/users/{user_id}")
async def get_user_by_id(
    user_id: UUID, db: AsyncSession = Depends(get_async_db)
) -> UserResponse:
    """Look up a single user by id.

    Intended for inter-service calls within the Docker network.

    Args:
        user_id: Id of the user to look up.
        db: Async database session.

    Returns:
        UserResponse: The user's public profile.

    Raises:
        HTTPException: 404 if the user does not exist.
    """
    user = await users_service.get_user_profile(db, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    return UserResponse.model_validate(user)


@router.post("/accounts", status_code=201)
async def create_account(
    data: CreateAccountRequest, db: AsyncSession = Depends(get_async_db)
) -> UserResponse:
    """Create an admin or user account. See app/users/service.py:create_account.

    Args:
        data: Username, password, and the role to assign.
        db: Async database session.

    Returns:
        UserResponse: The created account.

    Raises:
        HTTPException: 409 if the username is already taken.
    """
    account = await users_service.create_account(db, data)
    return UserResponse.model_validate(account)


@router.delete("/accounts/{account_id}", status_code=204)
async def delete_account(
    account_id: UUID,
    caller_id: UUID = Query(...),
    db: AsyncSession = Depends(get_async_db),
) -> None:
    """Delete an admin or user account. See app/users/service.py:delete_account.

    Args:
        account_id: Id of the account to delete.
        caller_id: Id of the account requesting the deletion (still
            checked here for the self-delete and superuser invariants).
        db: Async database session.

    Raises:
        HTTPException: 400 if targeting the caller's own account, 404 if
            not found, 403 if the target is the superuser.
    """
    await users_service.delete_account(db, caller_id, account_id)


@router.post("/accounts/{account_id}/block")
async def block_account(
    account_id: UUID,
    caller_id: UUID = Query(...),
    db: AsyncSession = Depends(get_async_db),
) -> UserResponse:
    """Block an account. See app/users/service.py:block_account.

    Args:
        account_id: Id of the account to block.
        caller_id: Id of the account requesting the block (checked here
            for the self-block and superuser invariants).
        db: Async database session.

    Returns:
        UserResponse: The now-blocked account.

    Raises:
        HTTPException: 400 if targeting the caller's own account, 404 if
            not found, 403 if the target is the superuser.
    """
    account = await users_service.block_account(db, caller_id, account_id)
    return UserResponse.model_validate(account)


@router.post("/accounts/{account_id}/unblock")
async def unblock_account(
    account_id: UUID, db: AsyncSession = Depends(get_async_db)
) -> UserResponse:
    """Unblock an account. See app/users/service.py:unblock_account.

    Args:
        account_id: Id of the account to unblock.
        db: Async database session.

    Returns:
        UserResponse: The now-unblocked account.

    Raises:
        HTTPException: 404 if the account doesn't exist.
    """
    account = await users_service.unblock_account(db, account_id)
    return UserResponse.model_validate(account)


@router.post("/accounts/{account_id}/password")
async def admin_reset_password(
    account_id: UUID,
    data: AdminResetPasswordRequest,
    caller_id: UUID = Query(...),
    db: AsyncSession = Depends(get_async_db),
) -> UserResponse:
    """Reset an account's password. See app/users/service.py:admin_reset_password.

    Args:
        account_id: Id of the account whose password to reset.
        data: The new password.
        caller_id: Id of the account requesting the reset (checked here
            for the self-target and superuser invariants).
        db: Async database session.

    Returns:
        UserResponse: The account whose password was reset.

    Raises:
        HTTPException: 400 if targeting the caller's own account, 404 if
            not found, 403 if the target is the superuser.
    """
    account = await users_service.admin_reset_password(
        db, caller_id, account_id, data.new_password
    )
    return UserResponse.model_validate(account)


@router.post("/accounts/{account_id}/role")
async def change_role(
    account_id: UUID,
    data: ChangeRoleRequest,
    caller_id: UUID = Query(...),
    db: AsyncSession = Depends(get_async_db),
) -> UserResponse:
    """Change an account's role. See app/users/service.py:change_role.

    Args:
        account_id: Id of the account whose role to change.
        data: The new role.
        caller_id: Id of the account requesting the change (checked here
            for the self-target and superuser invariants).
        db: Async database session.

    Returns:
        UserResponse: The account with its updated role.

    Raises:
        HTTPException: 400 if targeting the caller's own account, 404 if
            not found, 403 if the target is the superuser.
    """
    account = await users_service.change_role(db, caller_id, account_id, data.role)
    return UserResponse.model_validate(account)


@router.get("/users/{user_id}/settings")
async def get_user_settings(
    user_id: UUID, db: AsyncSession = Depends(get_async_db)
) -> UserSettingsResponse:
    """Look up a user's own settings (e.g. notifications_enabled).

    Used by the notifications service to check whether a user wants push
    notifications at all before sending one — created with defaults on
    first access, same as the self-service `GET /me/settings`.

    Args:
        user_id: Id of the user.
        db: Async database session.

    Returns:
        UserSettingsResponse: The user's settings.
    """
    settings = await settings_service.get_or_create_settings(db, user_id)
    return UserSettingsResponse.model_validate(settings)


@router.get("/accounts")
async def list_accounts(
    limit: int = Query(default=50, gt=0, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_async_db),
) -> list[UserResponse]:
    """List accounts, newest first. See app/users/service.py:list_accounts.

    Args:
        limit: Maximum number of rows to return (1-200).
        offset: Number of rows to skip (for pagination).
        db: Async database session.

    Returns:
        list[UserResponse]: Accounts ordered newest first.
    """
    accounts = await users_service.list_accounts(db, limit, offset)
    return [UserResponse.model_validate(a) for a in accounts]


@router.get("/accounts/username-available")
async def check_username_available(
    username: str = Query(min_length=3, max_length=32),
    db: AsyncSession = Depends(get_async_db),
) -> UsernameAvailableResponse:
    """Check if a username is free, for real-time validation while typing.

    Args:
        username: Username to check.
        db: Async database session.

    Returns:
        UsernameAvailableResponse: Whether the username is free to use.
    """
    existing = await users_repository.get_user_by_username(db, username)
    return UsernameAvailableResponse(available=existing is None)
