"""What vservx sees on a workspace's servers. Answered from memory: only Refresh and Test reach a server."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select

from api.auth import CurrentUserDep, WorkspaceAccess, WorkspaceAccessDep, workspace_access
from api.config import get_settings
from api.db.base import utcnow
from api.db.deps import SessionDep
from api.enums import ActionResult, InstanceSource, WatchState, WorkspaceRole
from api.history.deps import HistoryDep
from api.history.types import LOG_LEVELS, LogLevel, LogLine, LogQuery, SeriesRef, Span, split_before
from api.models import Server, User
from api.routers.servers import get_server_or_404
from api.schemas.history import (
    GpuHistoryRead,
    GpuPointRead,
    GpuSeriesRead,
    LogLineRead,
    LogPageRead,
    StateChangeRead,
)
from api.schemas.instance_test import InstanceTestRead
from api.schemas.watch import InstanceHistoryRead, ServerWatchRead, WatchSummaryRead
from api.service.actions import ActionRunner
from api.service.servers import can_see_this_machine
from api.watch.server import NotTestable, usage_read
from api.watch.watcher import Watcher

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["watch"], dependencies=[Depends(workspace_access)])


def _watcher(request: Request) -> Watcher:
    return request.app.state.watcher


WatcherDep = Annotated[Watcher, Depends(_watcher)]


def _actions(request: Request) -> ActionRunner:
    return request.app.state.actions


ActionsDep = Annotated[ActionRunner, Depends(_actions)]


def _utc(at: datetime) -> datetime:
    # A time without an offset is taken as UTC.
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


From = Annotated[datetime | None, Query(alias="from")]
To = Annotated[datetime | None, Query(alias="to")]


def span_or(start: datetime | None, end: datetime | None, default: timedelta) -> Span:
    """From `start` to `end` (now by default). Without `start`, `default` before the end."""
    end = _utc(end) if end is not None else utcnow()
    start = _utc(start) if start is not None else end - default
    if start >= end:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="from must be before to")
    return Span(start, end)


def _span(start: From = None, end: To = None) -> Span:
    """From `from` to `to` (now by default). Without `from`, the last history_minutes."""
    return span_or(start, end, timedelta(minutes=get_settings().history_minutes))


def bounded(name: str, value: int | None, default: int, most: int) -> int:
    if value is None:
        return default
    if value > most:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"{name} can be at most {most}")
    return value


def _max_points(max_points: Annotated[int | None, Query(ge=1)] = None) -> int:
    """history_points by default, and at most history_max_points."""
    settings = get_settings()
    return bounded("max_points", max_points, settings.history_points, settings.history_max_points)


def _log_limit(limit: Annotated[int | None, Query(ge=1)] = None) -> int:
    """log_page_lines by default, and at most log_page_max_lines."""
    settings = get_settings()
    return bounded("limit", limit, settings.log_page_lines, settings.log_page_max_lines)


def _tail(tail: Annotated[int | None, Query(ge=1)] = None) -> int:
    """log_tail_lines by default, and at most that."""
    lines = get_settings().log_tail_lines
    return bounded("tail", tail, lines, lines)


def _before(before: str | None = None) -> str | None:
    """A page's next_before: "<at iso>|<number>"."""
    if before is None:
        return None
    try:
        split_before(before)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="before must be a page's next_before") from None
    return before


SpanDep = Annotated[Span, Depends(_span)]
BeforeDep = Annotated[str | None, Depends(_before)]
MaxPointsDep = Annotated[int, Depends(_max_points)]


async def visible_server(session: SessionDep, access: WorkspaceAccessDep, user: User, server_id: int) -> Server:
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


def _with_actions(view: ServerWatchRead, server: Server, access: WorkspaceAccess,
                  runner: ActionRunner) -> ServerWatchRead:
    """The view with why actions are off, and what's running or ran last."""
    view.actions_off = runner.off(server, view.state)
    # While this machine's owner is no admin, nothing about what runs on it is shown.
    latest = runner.latest(server.uid) if view.state is not WatchState.NEEDS_ADMIN_OWNER else []
    busy = {(read.source, read.name) for read in latest if read.result is ActionResult.RUNNING}
    for instance in view.instances:
        if view.actions_off is not None or (instance.source, instance.name) in busy:
            instance.actions = []
    if not access.role.at_least(WorkspaceRole.OPERATOR):
        latest = [read.model_copy(update={"message": None}) for read in latest]
    view.latest_actions = latest
    return view


@router.get("/servers/{server_id}/watch", response_model=ServerWatchRead)
async def get_server_watch(server_id: int, access: WorkspaceAccessDep, session: SessionDep,
                           watcher: WatcherDep, actions: ActionsDep) -> ServerWatchRead:
    server = await get_server_or_404(session, access, server_id)
    return _with_actions(watcher.view(server_id), server, access, actions)


@router.get("/servers/{server_id}/instances/{name}/history", response_model=InstanceHistoryRead)
async def get_instance_history(server_id: int, name: str, access: WorkspaceAccessDep, session: SessionDep,
                               user: CurrentUserDep, watcher: WatcherDep, history: HistoryDep, span: SpanDep,
                               max_points: MaxPointsDep,
                               source: InstanceSource = InstanceSource.DOCKER) -> InstanceHistoryRead:
    """An instance's usage over the span. From memory, marked degraded, while the store can't answer."""
    server = await visible_server(session, access, user, server_id)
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
    server = await visible_server(session, access, user, server_id)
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
    server = await visible_server(session, access, user, server_id)
    series = SeriesRef(server.uid, source, name) if name is not None else None
    return [StateChangeRead(at=change.at, source=change.series.source if change.series else None,
                            name=change.series.name if change.series else None, from_state=change.from_state,
                            to_state=change.to_state, message=change.message)
            for change in await history.events(server.uid, span, series)]


def _log_line(line: LogLine) -> LogLineRead:
    return LogLineRead(at=line.at, stream=line.stream, level=line.level, text=line.text)


def _shown(line: LogLine, level: LogLevel | None, text: str | None) -> bool:
    # The store's filters, for a live tail: a line without a level counts as INFO.
    own = line.level if line.level in LOG_LEVELS else "INFO"
    if level is not None and LOG_LEVELS.index(own) < LOG_LEVELS.index(level):
        return False
    return text is None or text.casefold() in line.text.casefold()


@router.get("/servers/{server_id}/instances/{name}/logs", response_model=LogPageRead)
async def list_instance_logs(server_id: int, name: str, access: WorkspaceAccessDep, session: SessionDep,
                             user: CurrentUserDep, watcher: WatcherDep, history: HistoryDep, span: SpanDep,
                             limit: Annotated[int, Depends(_log_limit)], tail: Annotated[int, Depends(_tail)],
                             before: BeforeDep,
                             source: InstanceSource = InstanceSource.DOCKER, level: LogLevel | None = None,
                             q: str | None = None) -> LogPageRead:
    """An instance's output, newest first, at `level` or above and containing `q` (any case).

    - With a history store: what's stored over the span, `limit` lines a page; `before` asks for the next page.
    - Without one: its newest `tail` lines, read now and not kept.
    """
    server = await visible_server(session, access, user, server_id)
    if not watcher.knows_instance(server_id, source, name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found")
    q = q or None
    if history.persistent:
        page = await history.logs(SeriesRef(server.uid, source, name), LogQuery(span, level, q, before, limit))
        return LogPageRead(stored=True, lines=[_log_line(line) for line in page.lines], next_before=page.next_before)
    lines = await watcher.tail_logs(server_id, source, name, tail)
    return LogPageRead(stored=False, lines=[_log_line(line) for line in reversed(lines) if _shown(line, level, q)],
                       next_before=None)


# Open to every member: it changes nothing on the server, and an instance is asked once at a time.
@router.post("/servers/{server_id}/instances/{name}/test", response_model=InstanceTestRead)
async def test_instance(server_id: int, name: str, access: WorkspaceAccessDep, session: SessionDep,
                        user: CurrentUserDep, watcher: WatcherDep,
                        source: InstanceSource = InstanceSource.DOCKER) -> InstanceTestRead:
    """Send the instance's model one tiny request, and answer once it did or its time is up.

    - 404 for an instance vservx doesn't see on the server.
    - 409 when it can't be tested now; `detail` says why.
    """
    await visible_server(session, access, user, server_id)
    # A test can take half a minute: give the database connection back first.
    await session.close()
    try:
        read = await watcher.test_instance(server_id, source, name)
    except NotTestable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if read is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found")
    return read


# Open to every member: it only reads, and it's limited to once every few seconds per server.
@router.post("/servers/{server_id}/refresh", response_model=ServerWatchRead)
async def refresh_server(server_id: int, access: WorkspaceAccessDep, session: SessionDep,
                         watcher: WatcherDep, actions: ActionsDep) -> ServerWatchRead:
    """Look for instances on the server now."""
    server = await get_server_or_404(session, access, server_id)
    return _with_actions(await watcher.refresh(server_id), server, access, actions)
