"""Maintenance API contract used by the administrator frontend."""

from uuid import UUID

from fastapi import APIRouter, Depends

from app.dependencies import get_current_user_id
from app.maintenance import service
from app.maintenance.schemas import StartMaintenanceRequest

router = APIRouter(prefix="/admin/maintenance", tags=["Maintenance"])


async def authorize(caller_id: UUID = Depends(get_current_user_id)) -> None:
    """Authorize before sending any request to the host runner."""
    await service.require_superuser(caller_id)


@router.get("/releases", dependencies=[Depends(authorize)])
async def releases():
    """Return installed/latest versions for notification and update confirmation."""
    return await service.request_control("GET", "/releases")


@router.post("/operations", status_code=202, dependencies=[Depends(authorize)])
async def start_operation(data: StartMaintenanceRequest):
    """Accept one background backup/update; poll the returned operation id."""
    return await service.request_control(
        "POST", "/operations", data.model_dump(exclude_none=True)
    )


@router.get("/operations/latest", dependencies=[Depends(authorize)])
async def latest_operation():
    """Return the most recent operation or null if none has been submitted."""
    return await service.request_control("GET", "/operations/latest")


@router.get("/operations/{operation_id}", dependencies=[Depends(authorize)])
async def operation_status(operation_id: UUID):
    """Read durable status even after the submitting browser tab has closed."""
    return await service.request_control("GET", f"/operations/{operation_id}")


@router.get("/operations/{operation_id}/logs", dependencies=[Depends(authorize)])
async def operation_logs(operation_id: UUID):
    """Read structured maintenance progress without host stderr or configuration."""
    return await service.request_control("GET", f"/operations/{operation_id}/logs")
