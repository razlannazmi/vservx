"""Start, stop, restart, force kill and redeploy an instance."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, status

from api.auth import CurrentUserDep, WorkspaceAccessDep, require_operator
from api.db.deps import SessionDep
from api.enums import InstanceAction, InstanceSource
from api.history.audit import audit_entry
from api.routers.watch import ActionsDep, visible_server
from api.schemas.action import ActionAsk, ActionRead, RedeployCheckRead
from api.service.actions import ActionRefused, InstanceNotWatched

router = APIRouter(prefix="/workspaces/{workspace_id}/servers/{server_id}/instances/{name}", tags=["actions"],
                   dependencies=[Depends(require_operator)])


@contextmanager
def _refusals() -> Iterator[None]:
    """The runner's refusals as HTTP answers."""
    try:
        yield
    except InstanceNotWatched:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Instance not found") from None
    except ActionRefused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.get("/redeploy", response_model=RedeployCheckRead)
async def check_redeploy(server_id: int, name: str, access: WorkspaceAccessDep, session: SessionDep,
                         user: CurrentUserDep, actions: ActionsDep,
                         source: InstanceSource = InstanceSource.DOCKER) -> RedeployCheckRead:
    """What redeploying the instance would do, read from the server now. Changes nothing.

    - 404 for an instance vservx doesn't see on the server.
    - 409 when it can't be redeployed now; `detail` says why.
    """
    server = await visible_server(session, access, user, server_id)
    with _refusals():
        return await actions.check(server, source, name)


@router.post("/{action}", response_model=ActionRead, status_code=status.HTTP_202_ACCEPTED)
async def act_on_instance(server_id: int, name: str, action: InstanceAction, ask: ActionAsk, request: Request,
                          access: WorkspaceAccessDep, session: SessionDep, user: CurrentUserDep, actions: ActionsDep,
                          source: InstanceSource = InstanceSource.DOCKER) -> ActionRead:
    """Start the action and answer at once; the server's watch shows how it goes.

    - 404 for an instance vservx doesn't see on the server.
    - 409 when it can't be started now; `detail` says why.
    """
    server = await visible_server(session, access, user, server_id)
    entry = audit_entry(request, f"instance.{action}", user=user, workspace=access.workspace, server=server,
                        target=name, detail={"source": source})
    with _refusals():
        return await actions.run(server, user, source, name, action, ask, entry)
