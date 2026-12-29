from datetime import datetime
from typing import Any

from pydantic import BaseModel

from api.enums import DatabaseState, InstanceSource, StoreState


class HistoryStatusRead(BaseModel):
    # False: no store is set, and history stays in memory only.
    persistent: bool
    state: StoreState
    # Days kept per kind: raw, minute, hour, model_logs, app_logs, events, audit.
    retention_days: dict[str, int]
    # Admins only; None for everyone else.
    queued: int | None = None
    # Records dropped, by kind.
    dropped: dict[str, int] | None = None
    last_error: str | None = None
    last_write_at: datetime | None = None


class HistoryDatabaseRead(BaseModel):
    """The history store's schema, beside SQLite's in the database page."""

    state: DatabaseState
    current_revision: str | None
    head_revision: str
    # What the pending store upgrade changes, one line per migration, oldest first.
    pending: list[str]


class GpuPointRead(BaseModel):
    at: datetime
    utilization_percent: float | None
    memory_used_mib: float | None
    memory_total_mib: float | None
    temperature_c: float | None


class GpuSeriesRead(BaseModel):
    index: int
    points: list[GpuPointRead]


class GpuHistoryRead(BaseModel):
    interval_seconds: float
    # Seconds each point covers: the usage interval, or wider for a long range.
    resolution_seconds: float
    # Served from memory because the history store couldn't answer.
    degraded: bool
    gpus: list[GpuSeriesRead]


class StateChangeRead(BaseModel):
    """A server's state change (source and name None) or an instance's.

    - from_state None: first seen.
    - to_state None: removed.
    """

    at: datetime
    source: InstanceSource | None
    name: str | None
    from_state: str | None
    to_state: str | None
    message: str | None


class LogLineRead(BaseModel):
    at: datetime
    # stdout or stderr; journald's lines are all stdout.
    stream: str
    # None when the line has no level of its own, nor a line before it with one.
    level: str | None
    text: str


class LogPageRead(BaseModel):
    """An instance's output, newest first."""

    # True: read from the history store. False: the live tail, read now and not kept.
    stored: bool
    lines: list[LogLineRead]
    # Pass as `before` for the next, older page; None when there's nothing older (and for a live tail).
    next_before: str | None


class AuditEntryRead(BaseModel):
    at: datetime
    action: str
    # ok, failed or blocked.
    result: str
    # Copied when the entry was made, so they outlive the account.
    user_uid: str | None
    user_name: str | None
    user_email: str | None
    workspace_uid: str | None
    server_uid: str | None
    # The workspace's and server's names now; None when the entry has none or they were deleted.
    workspace_name: str | None
    server_name: str | None
    client_ip: str | None
    # What was acted on: an account's email, or a server's, key's or workspace's name.
    target: str | None
    # Field names, ids and plain settings; never secrets.
    detail: dict[str, Any]


class AuditPageRead(BaseModel):
    """Audit entries, newest first."""

    entries: list[AuditEntryRead]
    # Pass as `before` for the next, older page; None when there's nothing older.
    next_before: str | None


class AppLogEntryRead(BaseModel):
    at: datetime
    level: str
    logger: str
    message: str
    # The traceback, when the record carried one.
    exception: str | None


class AppLogPageRead(BaseModel):
    """vservx's own log, newest first."""

    entries: list[AppLogEntryRead]
    # Pass as `before` for the next, older page; None when there's nothing older.
    next_before: str | None
