"""Starting, stopping, restarting, force killing and redeploying an instance."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from api.enums import ActionResult, InstanceAction, InstanceSource, PreflightKind, PreflightResult


class ActionAsk(BaseModel):
    # The container on screen when the person decided. Empty for a systemd service.
    container_id: str
    # From Redeploy's checks: the files it was agreed for.
    fingerprint: str | None = None


class ComposeFileRead(BaseModel):
    path: str
    owner: str
    changed_at: datetime
    # Who can change it or a folder above it, besides root and the sign-in user.
    writable_by: list[str]


class RedeployCheckRead(BaseModel):
    """What a redeploy would do, read from the server now.

    - For a compose container: everything but `unit_changed`.
    - For a systemd service: only `unit_changed`.
    """

    # Defaults would otherwise mark fields optional in the OpenAPI response schema.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    # Why it can't be redeployed now. It can hold compose's own output.
    problem: str | None = None
    service: str | None = None
    files: list[ComposeFileRead] = []
    # The service's other containers, which are replaced or removed with it.
    others: list[str] = []
    # Variables the files use that aren't set, so the new container gets them blank.
    unset: list[str] = []
    # Sent back with the redeploy, so it's refused when the files changed in between.
    fingerprint: str | None = None
    # Whether the unit's file changed since systemd loaded it. Null when systemd doesn't say.
    unit_changed: bool | None = None


class PreflightCheckRead(BaseModel):
    """One check before a start. It warns, and never blocks."""

    # Defaults would otherwise mark fields optional in the OpenAPI response schema.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    kind: PreflightKind
    result: PreflightResult
    text: str
    # More lines under the text.
    details: list[str] = []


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
