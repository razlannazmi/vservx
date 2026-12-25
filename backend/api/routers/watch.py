"""What vservx sees on a workspace's servers. Answered from memory: only Refresh reaches a server."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select

from api.auth import CurrentUserDep, WorkspaceAccessDep, workspace_access
from api.config import get_settings
from api.db.base import utcnow
from api.db.deps import SessionDep
from api.enums import InstanceSource
from api.history.deps import HistoryDep
from api.history.types import SeriesRef, Span
from api.models import Server, User
from api.routers.servers import get_server_or_404
from api.schemas.history import GpuHistoryRead, GpuPointRead, GpuSeriesRead, StateChangeRead
from api.schemas.watch import InstanceHistoryRead, ServerWatchRead, WatchSummaryRead
from api.service.servers import can_see_this_machine
from api.watch.server import usage_read
from api.watch.watcher import Watcher

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["watch"], dependencies=[Depends(workspace_access)])


def _watcher(request: Request) -> Watcher:
    return request.app.state.watcher


WatcherDep = Annotated[Watcher, Depends(_watcher)]


def _utc(at: datetime) -> datetime:
    # A time without an offset is taken as UTC.
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _span(start: Annotated[datetime | None, Query(alias="from")] = None,
          end: Annotated[datetime | None, Query(alias="to")] = None) -> Span:
    """From `from` to `to` (now by default). Without `from`, the last history_minutes."""
    end = _utc(end) if end is not None else utcnow()
    start = _utc(start) if start is not None else end - timedelta(minutes=get_settings().history_minutes)
    if start >= end:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="from must be before to")
    return Span(start, end)


def _max_points(max_points: Annotated[int | None, Query(ge=1)] = None) -> int:
    """history_points by default, and at most history_max_points."""
    settings = get_settings()
    if max_points is None:
        return settings.history_points
    if max_points > settings.history_max_points:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"max_points can be at most {settings.history_max_points}")
    return max_points


SpanDep = Annotated[Span, Depends(_span)]
MaxPointsDep = Annotated[int, Depends(_max_points)]


async def _visible_server(session: SessionDep, access: WorkspaceAccessDep, user: User, server_id: int) -> Server:
    """The server, or 404 when it's this machine and the user may not see it."""
    server = await get_server_or_404(session, access, server_id)
    if not await can_see_this_machine(session, server, user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
    return server


@router.get("/watch", response_model=list[WatchSummaryRead])
async def list_watch_summaries(access: WorkspaceAccessDep, session: SessionDep, watcher: WatcherDep) -> Sequence[WatchSummaryRead]:
    """One line per server in the workspace, for its card."""
    server_ids = await session.scalars(
        select(Server.id).where(Server.workspace_id == access.workspace.id).order_by(Server.name))
    return [watcher.summary(server_id) for server_id in server_ids]


@router.get("/servers/{server_id}/watch", response_model=ServerWatchRead)
async def get_server_watch(server_id: int, access: WorkspaceAccessDep, session: SessionDep,
                           watcher: WatcherDep) -> ServerWatchRead:
    await get_server_or_404(session, access, server_id)
    return watcher.view(server_id)


@router.get("/servers/{server_id}/instances/{name}/history", response_model=InstanceHistoryRead)
async def get_instance_history(server_id: int, name: str, access: WorkspaceAccessDep, session: SessionDep,
                               user: CurrentUserDep, watcher: WatcherDep, history: HistoryDep, span: SpanDep,
                               max_points: MaxPointsDep,
                               source: InstanceSource = InstanceSource.DOCKER) -> InstanceHistoryRead:
    """An instance's usage over the span. From memory, marked degraded, while the store can't answer."""
    server = await _visible_server(session, access, user, server_id)
    if not watcher.knows_instance(server_id, source, name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found")
    usage = await history.usage(SeriesRef(server.uid, source, name), span, max_points)
    settings = get_settings()
    return InstanceHistoryRead(name=name, interval_seconds=settings.usage_interval_seconds,
                               history_minutes=settings.history_minutes, resolution_seconds=usage.resolution_seconds,
                               degraded=usage.degraded, points=[usage_read(point) for point in usage.points])


@router.get("/servers/{server_id}/gpus/history", response_model=GpuHistoryRead)
async def get_gpu_history(server_id: int, access: WorkspaceAccessDep, session: SessionDep, user: CurrentUserDep,
                          history: HistoryDep, span: SpanDep, max_points: MaxPointsDep) -> GpuHistoryRead:
    """Each GPU's readings over the span. From memory, marked degraded, while the store can't answer."""
    server = await _visible_server(session, access, user, server_id)
    gpus = await history.gpus(server.uid, span, max_points)
    return GpuHistoryRead(
        interval_seconds=get_settings().usage_interval_seconds, resolution_seconds=gpus.resolution_seconds,
        degraded=gpus.degraded,
        gpus=[GpuSeriesRead(index=gpu.index, points=[
            GpuPointRead(at=point.at, utilization_percent=point.utilization, memory_used_mib=point.memory_used,
                         memory_total_mib=point.memory_total, temperature_c=point.temperature)
            for point in gpu.points]) for gpu in gpus.gpus],
    )


@router.get("/servers/{server_id}/events", response_model=list[StateChangeRead])
async def list_events(server_id: int, access: WorkspaceAccessDep, session: SessionDep, user: CurrentUserDep,
                      history: HistoryDep, span: SpanDep, source: InstanceSource = InstanceSource.DOCKER,
                      name: str | None = None) -> list[StateChangeRead]:
    """State changes over the span, oldest first.

    - Without `name`: the server's and all its instances'.
    - With `name` (and `source`): that instance's only.
    - Needs a history store (409 without one).
    """
    server = await _visible_server(session, access, user, server_id)
    series = SeriesRef(server.uid, source, name) if name is not None else None
    return [StateChangeRead(at=change.at, source=change.series.source if change.series else None,
                            name=change.series.name if change.series else None, from_state=change.from_state,
                            to_state=change.to_state, message=change.message)
            for change in await history.events(server.uid, span, series)]


# Open to every member: it only reads, and it's limited to once every few seconds per server.
@router.post("/servers/{server_id}/refresh", response_model=ServerWatchRead)
async def refresh_server(server_id: int, access: WorkspaceAccessDep, session: SessionDep,
                         watcher: WatcherDep) -> ServerWatchRead:
    """Look for instances on the server now."""
    await get_server_or_404(session, access, server_id)
    return await watcher.refresh(server_id)
