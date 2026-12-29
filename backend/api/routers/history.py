"""Whether history is kept, and the audit trail: everything for admins, a workspace's own for its owner."""

from dataclasses import asdict
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import CurrentUserDep, WorkspaceAccessDep, require_owner
from api.config import get_settings
from api.db.deps import SessionDep
from api.enums import UserRole
from api.history.deps import HistoryDep
from api.history.types import AuditPage, AuditQuery, Span
from api.models import Server, User, Workspace
from api.routers.watch import BeforeDep, From, To, bounded, span_or
from api.schemas.history import AuditEntryRead, AuditPageRead, HistoryStatusRead

router = APIRouter(prefix="/history", tags=["history"])
workspace_router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["history"],
                             dependencies=[Depends(require_owner)])


def _audit_span(history: HistoryDep, start: From = None, end: To = None) -> Span:
    """Without `from`, as far back as the audit is kept."""
    return span_or(start, end, timedelta(days=history.status().retention.audit_days))


def _page_rows(limit: Annotated[int | None, Query(ge=1)] = None) -> int:
    """history_page_rows by default, and at most history_page_max_rows."""
    settings = get_settings()
    return bounded("limit", limit, settings.history_page_rows, settings.history_page_max_rows)


AuditSpanDep = Annotated[Span, Depends(_audit_span)]
PageRowsDep = Annotated[int, Depends(_page_rows)]


async def account_uid(session: AsyncSession, account_id: int | None) -> str | None:
    """The uid the store names an account by. 404 for an account that doesn't exist."""
    if account_id is None:
        return None
    uid = await session.scalar(select(User.uid).where(User.id == account_id))
    if uid is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return uid


async def _names(session: AsyncSession, model: type[Workspace] | type[Server], uids: set[str | None]) -> dict[str, str]:
    wanted = {uid for uid in uids if uid is not None}
    if not wanted:
        return {}
    rows = await session.execute(select(model.uid, model.name).where(model.uid.in_(wanted)))
    return {uid: name for uid, name in rows.tuples()}


async def audit_read(session: AsyncSession, page: AuditPage) -> AuditPageRead:
    """The page with each entry's workspace and server named as they are now."""
    workspaces = await _names(session, Workspace, {entry.workspace_uid for entry in page.entries})
    servers = await _names(session, Server, {entry.server_uid for entry in page.entries})
    entries = [AuditEntryRead(**asdict(entry), workspace_name=workspaces.get(entry.workspace_uid or ""),
                              server_name=servers.get(entry.server_uid or "")) for entry in page.entries]
    return AuditPageRead(entries=entries, next_before=page.next_before)


@router.get("/status", response_model=HistoryStatusRead)
async def history_status(history: HistoryDep, user: CurrentUserDep) -> HistoryStatusRead:
    """Whether history is kept, and for how long. The queue and errors are for admins only."""
    status = history.status()
    read = HistoryStatusRead(persistent=status.persistent, state=status.state,
                             retention_days=status.retention.as_dict())
    if user.role is UserRole.ADMIN:
        read.queued = status.queued
        read.dropped = status.dropped
        read.last_error = status.last_error
        read.last_write_at = status.last_write_at
    return read


@workspace_router.get("/audit", response_model=AuditPageRead)
async def workspace_audit(access: WorkspaceAccessDep, history: HistoryDep, session: SessionDep, span: AuditSpanDep,
                          limit: PageRowsDep, before: BeforeDep, action: str | None = None,
                          user: int | None = None) -> AuditPageRead:
    """The workspace's own audit, for its owner: always this workspace's entries, whatever else is asked."""
    query = AuditQuery(span, action, await account_uid(session, user), access.workspace.uid, before, limit)
    return await audit_read(session, await history.audit(query))
