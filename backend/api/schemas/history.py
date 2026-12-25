from datetime import datetime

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
