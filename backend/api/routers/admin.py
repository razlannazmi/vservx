from collections.abc import Sequence
from dataclasses import asdict
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import require_admin
from api.db.base import utcnow
from api.db.deps import SessionDep
from api.enums import UserRole
from api.history.audit import record_audit
from api.history.deps import HistoryDep
from api.history.types import AppLogQuery, AuditQuery, LogLevel, Span
from api.models import AppSettings, User, Workspace
from api.schemas import AdminWorkspaceRead, OwnerChange, UserUpdate
from api.routers.history import AuditSpanDep, PageRowsDep, account_uid, audit_read
from api.routers.watch import BeforeDep, From, To, span_or
from api.schemas.account import AccountRead, AccountUpdate, AppSettingsRead, AppSettingsUpdate
from api.schemas.history import AppLogEntryRead, AppLogPageRead, AuditPageRead
from api.schemas.server import ThisMachineRead
from api.service.users import apply_user_update, count_active_admins
from api.service.workspaces import admin_workspace_read, change_owner, list_all_workspaces
from api.watch import local

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

AdminDep = Annotated[User, Depends(require_admin)]


async def _account_or_404(session: AsyncSession, account_id: int) -> User:
    user = await session.get(User, account_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return user


def _audit_account(request: Request, action: str, admin: User, account: User,
                   detail: dict[str, Any] | None = None) -> None:
    record_audit(request, action, user=admin, target=account.email,
                 detail={"account_uid": account.uid, **(detail or {})})


async def _app_settings(session: AsyncSession) -> AppSettings:
    # The migration creates the row; this only covers a database where it went missing.
    settings = await session.get(AppSettings, 1)
    if settings is None:
        settings = AppSettings(id=1, signup_open=True)
        session.add(settings)
    return settings


@router.get("/accounts", response_model=list[AccountRead])
async def list_accounts(session: SessionDep) -> Sequence[User]:
    """Every account, sign-ups waiting for approval first."""
    return (await session.scalars(
        select(User).order_by(case((User.approved_at.is_(None), 0), else_=1), User.name, User.id)
    )).all()


@router.post("/accounts/{account_id}/approve", response_model=AccountRead)
async def approve_account(account_id: int, session: SessionDep, admin: AdminDep, request: Request) -> User:
    user = await _account_or_404(session, account_id)
    if user.is_pending:
        user.approved_at = utcnow()
        await session.commit()
        _audit_account(request, "admin.approve", admin, user)
    return user


@router.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def reject_account(account_id: int, session: SessionDep, admin: AdminDep, request: Request) -> None:
    """Reject a sign-up. Accounts that were ever approved are disabled instead, so history stays attributed."""
    user = await _account_or_404(session, account_id)
    if not user.is_pending:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only a pending account can be rejected")
    await session.delete(user)
    await session.commit()
    _audit_account(request, "admin.reject", admin, user)


@router.patch("/accounts/{account_id}", response_model=AccountRead)
async def update_account(account_id: int, data: AccountUpdate, session: SessionDep, admin: AdminDep,
                         request: Request) -> User:
    user = await _account_or_404(session, account_id)
    if data.role is UserRole.ADMIN and user.is_pending:
        # Only admins sign in while an upgrade waits, and that path can't see approval.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Approve the account first")
    loses_admin = (data.role is not None and data.role is not UserRole.ADMIN) or data.is_active is False
    counts_as_admin = user.role is UserRole.ADMIN and user.is_active and not user.is_pending
    if loses_admin and counts_as_admin and await count_active_admins(session) <= 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="vservx needs at least one active admin")
    # One audit entry per kind of change.
    changes: list[tuple[str, dict[str, Any]]] = []
    if data.role is not None and data.role is not user.role:
        changes.append(("admin.role", {"role": data.role}))
    if data.is_active is not None and data.is_active != user.is_active:
        changes.append(("admin.enable" if data.is_active else "admin.disable", {}))
    if data.password is not None:
        changes.append(("admin.set_password", {}))
    apply_user_update(user, UserUpdate(**data.model_dump(exclude_unset=True)))
    await session.commit()
    for action, detail in changes:
        _audit_account(request, action, admin, user, detail)
    return user


@router.get("/settings", response_model=AppSettingsRead)
async def get_app_settings(session: SessionDep) -> AppSettings:
    return await _app_settings(session)


@router.patch("/settings", response_model=AppSettingsRead)
async def update_app_settings(data: AppSettingsUpdate, session: SessionDep, admin: AdminDep,
                              request: Request) -> AppSettings:
    settings = await _app_settings(session)
    changed = settings.signup_open != data.signup_open
    settings.signup_open = data.signup_open
    await session.commit()
    if changed:
        record_audit(request, "admin.signup_switch", user=admin, detail={"signup_open": data.signup_open})
    return settings


@router.get("/workspaces", response_model=list[AdminWorkspaceRead])
async def list_workspaces(session: SessionDep) -> list[AdminWorkspaceRead]:
    return await list_all_workspaces(session)


@router.post("/workspaces/{workspace_id}/owner", response_model=AdminWorkspaceRead)
async def give_workspace_new_owner(workspace_id: int, data: OwnerChange, session: SessionDep, admin: AdminDep,
                                   request: Request) -> AdminWorkspaceRead:
    """Make any approved account the owner, joining it if needed; the old owner stays on as an operator."""
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
    try:
        await change_owner(session, workspace, data.user_id, must_be_member=False)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    owner = await session.get(User, data.user_id)
    record_audit(request, "admin.workspace_owner", user=admin, workspace=workspace,
                 target=owner.email if owner else None, detail={"owner_uid": owner.uid if owner else None})
    return await admin_workspace_read(session, workspace)


def _app_log_span(history: HistoryDep, start: From = None, end: To = None) -> Span:
    """Without `from`, as far back as vservx's log is kept."""
    return span_or(start, end, timedelta(days=history.status().retention.app_log_days))


@router.get("/audit", response_model=AuditPageRead)
async def get_audit(history: HistoryDep, session: SessionDep, span: AuditSpanDep, limit: PageRowsDep,
                    before: BeforeDep, action: str | None = None, user: int | None = None) -> AuditPageRead:
    """Every workspace's audit, and everything done outside one. `user` is an account id."""
    query = AuditQuery(span, action, await account_uid(session, user), None, before, limit)
    return await audit_read(session, await history.audit(query))


@router.get("/logs", response_model=AppLogPageRead)
async def get_app_logs(history: HistoryDep, span: Annotated[Span, Depends(_app_log_span)], limit: PageRowsDep,
                       before: BeforeDep, level: LogLevel | None = None, logger: str | None = None,
                       q: str | None = None) -> AppLogPageRead:
    """vservx's own log. `level` is the lowest to include; `logger` includes the loggers below it; `q` searches
    messages and tracebacks, ignoring case."""
    page = await history.app_logs(AppLogQuery(span, level, logger, q, before, limit))
    return AppLogPageRead(entries=[AppLogEntryRead(**asdict(entry)) for entry in page.entries],
                          next_before=page.next_before)


@router.get("/this-machine", response_model=ThisMachineRead)
async def get_this_machine() -> ThisMachineRead:
    """Whether this machine can be added as a server, and what it calls itself."""
    reason = local.unavailable_reason()
    return ThisMachineRead(available=reason is None, reason=reason, hostname=local.machine_hostname())
