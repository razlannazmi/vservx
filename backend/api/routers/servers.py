from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import CurrentUserDep, WorkspaceAccess, WorkspaceAccessDep, require_operator, workspace_access
from api.config import get_settings
from api.db.deps import SessionDep
from api.enums import ServerKind, UserRole, WorkspaceRole
from api.history.audit import changed_fields, record_audit
from api.history.deps import HistoryDep
from api.models import Server, User
from api.schemas import ServerCreate, ServerRead, ServerUpdate
from api.schemas.connection import ConnectionTestResult, HostKeyAccept
from api.schemas.ssh_config import ImportedHostRead, SSHConfigImport, SSHConfigPreview
from api.service.connections import (
    ChainUnreachable,
    HostKeyMismatch,
    accept_host_key,
    check_server_connection,
    check_this_machine,
)
from api.service.servers import (
    apply_server_update,
    can_see_this_machine,
    check_links,
    count_servers_behind,
    has_this_machine,
    owner_is_admin,
    require_retyped,
    reset_untested_behind,
    server_from_create,
)
from api.ssh.config_import import parse_ssh_config
from api.watch import local

router = APIRouter(prefix="/workspaces/{workspace_id}/servers", tags=["servers"],
                   dependencies=[Depends(workspace_access)])

# Stored credentials give shell access to the server, so only operators and the owner add or change them.
_operator_only = [Depends(require_operator)]

# What server.edit names when it changes; these two switches have their own actions.
_EDITED_FIELDS = tuple(name for name in ServerUpdate.model_fields if name not in ("keep_request_logs", "allow_actions"))


async def get_server_or_404(session: AsyncSession, access: WorkspaceAccess, server_id: int) -> Server:
    server = await session.get(Server, server_id)
    # Another workspace's server is as good as missing.
    if server is None or server.workspace_id != access.workspace.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
    return server


def _unprocessable(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


def _require_app_admin(user: User) -> None:
    # The host's own hostname and what runs on it are for app admins only, even to test.
    if user.role is not UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only app admins can add or change this machine")


async def _check_can_hold_this_machine(session: AsyncSession, user: User, workspace_id: int) -> None:
    """The checks for adding this machine to a workspace, in order. Raises HTTPException."""
    _require_app_admin(user)
    if reason := local.unavailable_reason():
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=reason)
    if not await owner_is_admin(session, workspace_id):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="This machine can only be in a workspace whose owner is an app admin")
    if await has_this_machine(session, workspace_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This workspace already has this machine")


def _audit_switched_off(request: Request, user: User, access: WorkspaceAccess, servers: Sequence[Server]) -> None:
    """Record that a change of machine turned these servers' actions off."""
    for server in servers:
        record_audit(request, "server.allow_actions", user=user, workspace=access.workspace, server=server,
                     target=server.name, detail={"allow": False})


@router.get("", response_model=list[ServerRead])
async def list_servers(access: WorkspaceAccessDep, session: SessionDep) -> Sequence[Server]:
    return (await session.scalars(
        select(Server).where(Server.workspace_id == access.workspace.id).order_by(Server.name)
    )).all()


@router.post("", response_model=ServerRead, status_code=status.HTTP_201_CREATED, dependencies=_operator_only)
async def create_server(
    data: ServerCreate, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep, request: Request
) -> Server:
    if data.kind is ServerKind.THIS_MACHINE:
        await _check_can_hold_this_machine(session, user, access.workspace.id)
    server = server_from_create(data, access.workspace.id)
    try:
        await check_links(session, server)
    except ValueError as exc:
        raise _unprocessable(exc) from None
    session.add(server)
    await session.commit()
    record_audit(request, "server.create", user=user, workspace=access.workspace, server=server, target=server.name)
    return server


@router.post("/test", response_model=ConnectionTestResult, dependencies=_operator_only)
async def test_unsaved_server(
    data: ServerCreate, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep
) -> ConnectionTestResult:
    """Test settings before saving them. Nothing is stored for this server; saved jump hosts
    in its chain have their host keys recorded as usual."""
    if data.kind is ServerKind.THIS_MACHINE:
        await _check_can_hold_this_machine(session, user, access.workspace.id)
        return await check_this_machine(session, server_from_create(data, access.workspace.id))
    server = server_from_create(data, access.workspace.id)
    try:
        await check_links(session, server)
        return await check_server_connection(session, server, get_settings().ssh_connect_timeout)
    except ValueError as exc:
        raise _unprocessable(exc) from None


@router.post("/import-ssh-config", response_model=SSHConfigPreview, dependencies=_operator_only)
def preview_ssh_config_import(data: SSHConfigImport) -> SSHConfigPreview:
    """Read an uploaded SSH config into proposed servers. Saves nothing."""
    hosts, warnings = parse_ssh_config(data.config)
    return SSHConfigPreview(hosts=[ImportedHostRead.model_validate(host) for host in hosts], warnings=warnings)


@router.post("/{server_id}/test", response_model=ConnectionTestResult)
async def test_saved_server(
    server_id: int, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep
) -> ConnectionTestResult:
    server = await get_server_or_404(session, access, server_id)
    if server.kind is ServerKind.THIS_MACHINE:
        # Its hostname and status are hidden from everyone but app admins while no admin owns the workspace.
        if not await can_see_this_machine(session, server, user):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This machine needs an admin owner")
        return await check_this_machine(session, server)
    try:
        return await check_server_connection(session, server, get_settings().ssh_connect_timeout)
    except ValueError as exc:
        raise _unprocessable(exc) from None


@router.post("/{server_id}/host-key/accept", response_model=ServerRead, dependencies=_operator_only)
async def accept_server_host_key(
    server_id: int, data: HostKeyAccept, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep,
    request: Request,
) -> Server:
    server = await get_server_or_404(session, access, server_id)
    if server.kind is ServerKind.THIS_MACHINE:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="This machine has no host key to accept")
    typed = {"password": data.password, "sudo_password": data.sudo_password}
    # Only a password that's stored can be typed again; edit the server to add or remove one.
    retyped = {name: value.get_secret_value() for name, value in typed.items()
               if value is not None and getattr(server, name) is not None}
    try:
        if data.fingerprint != server.host_key_fingerprint:
            require_retyped(server, retyped, "The host key changed")
        switched_off = await accept_host_key(session, server, data.fingerprint, get_settings().ssh_connect_timeout,
                                             retyped)
    except HostKeyMismatch:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="The server is presenting a different key than the one you approved") from None
    except ChainUnreachable as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from None
    except ValueError as exc:
        raise _unprocessable(exc) from None
    record_audit(request, "server.accept_host_key", user=user, workspace=access.workspace, server=server,
                 target=server.name, detail={"fingerprint": data.fingerprint})
    _audit_switched_off(request, user, access, switched_off)
    return server


@router.get("/{server_id}", response_model=ServerRead)
async def get_server(server_id: int, access: WorkspaceAccessDep, session: SessionDep) -> Server:
    return await get_server_or_404(session, access, server_id)


@router.patch("/{server_id}", response_model=ServerRead, dependencies=_operator_only)
async def update_server(
    server_id: int, data: ServerUpdate, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep,
    history: HistoryDep, request: Request,
) -> Server:
    server = await get_server_or_404(session, access, server_id)
    kind = data.kind or server.kind
    if ServerKind.THIS_MACHINE in (kind, server.kind):
        # Operators may rename this machine, switch its request lines and turn its actions off; anything else about
        # it is for app admins.
        if data.model_fields_set - {"name", "keep_request_logs", "allow_actions"}:
            _require_app_admin(user)
        if kind is ServerKind.THIS_MACHINE and server.kind is not ServerKind.THIS_MACHINE:
            await _check_can_hold_this_machine(session, user, access.workspace.id)
    kept_requests, allowed_actions = server.keep_request_logs, server.allow_actions
    if data.allow_actions and not allowed_actions:
        if kind is ServerKind.THIS_MACHINE:
            _require_app_admin(user)
        elif access.role is not WorkspaceRole.OWNER:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="Only the workspace's owner can allow actions")
    before = {name: getattr(server, name) for name in _EDITED_FIELDS}
    try:
        maybe_another_machine = apply_server_update(server, data)
        await check_links(session, server)
    except ValueError as exc:
        raise _unprocessable(exc) from None
    switched_off = await reset_untested_behind(session, server) if maybe_another_machine else []
    await session.commit()
    if fields := changed_fields(before, server):
        record_audit(request, "server.edit", user=user, workspace=access.workspace, server=server,
                     target=server.name, detail={"fields": fields})
    if kept_requests != server.keep_request_logs:
        record_audit(request, "server.request_lines", user=user, workspace=access.workspace, server=server,
                     target=server.name, detail={"keep": server.keep_request_logs})
    if allowed_actions != server.allow_actions:
        record_audit(request, "server.allow_actions", user=user, workspace=access.workspace, server=server,
                     target=server.name, detail={"allow": server.allow_actions})
    _audit_switched_off(request, user, access, switched_off)
    if kept_requests and not server.keep_request_logs:
        # Switched off: the request lines already stored go too.
        history.forget_request_lines(server.uid)
    return server


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_operator_only)
async def delete_server(server_id: int, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep,
                        history: HistoryDep, request: Request) -> None:
    server = await get_server_or_404(session, access, server_id)
    if behind := await count_servers_behind(session, server_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Server is the jump host for {behind} server(s)")
    uid = server.uid
    await session.delete(server)
    await session.commit()
    record_audit(request, "server.delete", user=user, workspace=access.workspace, server=server, target=server.name)
    history.forget_server(uid)
