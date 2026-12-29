from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import CurrentUserDep, WorkspaceAccess, WorkspaceAccessDep, require_operator, workspace_access
from api.db.deps import SessionDep
from api.history.audit import changed_fields, record_audit
from api.models import SavedKey
from api.schemas import SavedKeyCreate, SavedKeyRead, SavedKeyUpdate
from api.service.saved_keys import (
    apply_saved_key_update,
    count_servers_using,
    list_saved_keys,
    saved_key_from_create,
    saved_key_read,
)
from api.ssh.keys import InvalidKey

router = APIRouter(prefix="/workspaces/{workspace_id}/ssh-keys", tags=["ssh-keys"],
                   dependencies=[Depends(workspace_access)])

# A saved key opens every server that uses it, so only operators and the owner add or change one.
_operator_only = [Depends(require_operator)]


async def _get_or_404(session: AsyncSession, access: WorkspaceAccess, key_id: int) -> SavedKey:
    key = await session.get(SavedKey, key_id)
    # Another workspace's key is as good as missing.
    if key is None or key.workspace_id != access.workspace.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Saved key not found")
    return key


def _unusable(exc: InvalidKey) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.get("", response_model=list[SavedKeyRead])
async def list_keys(access: WorkspaceAccessDep, session: SessionDep) -> list[SavedKeyRead]:
    return await list_saved_keys(session, access.workspace.id)


@router.post("", response_model=SavedKeyRead, status_code=status.HTTP_201_CREATED, dependencies=_operator_only)
async def create_key(data: SavedKeyCreate, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep,
                     request: Request) -> SavedKeyRead:
    try:
        key = saved_key_from_create(data, access.workspace.id)
    except InvalidKey as exc:
        raise _unusable(exc) from None
    session.add(key)
    await session.commit()
    record_audit(request, "key.create", user=user, workspace=access.workspace, target=key.name)
    return await saved_key_read(session, key)


@router.get("/{key_id}", response_model=SavedKeyRead)
async def get_key(key_id: int, access: WorkspaceAccessDep, session: SessionDep) -> SavedKeyRead:
    return await saved_key_read(session, await _get_or_404(session, access, key_id))


@router.patch("/{key_id}", response_model=SavedKeyRead, dependencies=_operator_only)
async def update_key(key_id: int, data: SavedKeyUpdate, user: CurrentUserDep, access: WorkspaceAccessDep,
                     session: SessionDep, request: Request) -> SavedKeyRead:
    key = await _get_or_404(session, access, key_id)
    before = {name: getattr(key, name) for name in SavedKeyUpdate.model_fields}
    try:
        apply_saved_key_update(key, data)
    except InvalidKey as exc:
        raise _unusable(exc) from None
    await session.commit()
    if fields := changed_fields(before, key):
        record_audit(request, "key.replace", user=user, workspace=access.workspace, target=key.name,
                     detail={"fields": fields})
    return await saved_key_read(session, key)


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_operator_only)
async def delete_key(key_id: int, user: CurrentUserDep, access: WorkspaceAccessDep, session: SessionDep,
                     request: Request) -> None:
    key = await _get_or_404(session, access, key_id)
    if in_use := await count_servers_using(session, key_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Saved key is used by {in_use} server(s)")
    await session.delete(key)
    await session.commit()
    record_audit(request, "key.delete", user=user, workspace=access.workspace, target=key.name)
