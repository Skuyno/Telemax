"""Fixed public maintenance requests; no host paths or commands are accepted."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StartMaintenanceRequest(BaseModel):
    """Confirm a deployment and the exact release displayed by the update check."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["backup", "update"]
    confirm_deployment: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    release_id: int | None = Field(default=None, gt=0, strict=True)
    expected_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")

    @model_validator(mode="after")
    def check_release(self):
        """An update must select a pinned release; backups have no release input."""
        if self.kind == "update" and (
            self.release_id is None or self.expected_commit is None
        ):
            raise ValueError("Update requires release_id and expected_commit")
        if self.kind == "backup" and (
            self.release_id is not None or self.expected_commit is not None
        ):
            raise ValueError("Backup has no release parameters")
        return self
