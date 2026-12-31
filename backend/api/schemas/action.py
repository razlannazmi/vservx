"""Starting, stopping, restarting, force killing and redeploying an instance."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from api.enums import ActionResult, InstanceAction, InstanceSource


class ActionAsk(BaseModel):
    # The container on screen when the person decided. Empty for a systemd service.
    container_id: str
    # From Redeploy's checks: the files it was agreed for.
    fingerprint: str | None = None


class RedeployCheckRead(BaseModel):
    """What a redeploy would do, read from the server now."""

    # Whether the unit's file changed since systemd loaded it. Null when systemd doesn't say.
    unit_changed: bool | None


class ActionRead(BaseModel):
    """An instance's running or latest action."""

    # Defaults would otherwise mark fields optional in the OpenAPI response schema.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    source: InstanceSource
    name: str
    action: InstanceAction
    # Who started it, by name.
    by: str
    started_at: datetime
    ended_at: datetime | None = None
    result: ActionResult
    # Why it failed. Only operators and owners get it: it can hold a command's output.
    message: str | None = None
