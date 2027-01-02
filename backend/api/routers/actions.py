"""Start, stop, restart, force kill and redeploy an instance."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status

from api.auth import CurrentUserDep, WorkspaceAccessDep, require_operator
from api.db.deps import SessionDep
from api.enums import InstanceAction, InstanceSource
from api.history.audit import audit_entry
from api.routers.watch import ActionsDep, visible_server
from api.schemas.action import ActionAsk, ActionRead, PreflightCheckRead, RedeployCheckRead
from api.service.actions import ActionRefused, InstanceNotWatched, ServerLost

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
    except ServerLost:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="vservx was unable to check the server.") from None


# The actions that start an instance.
Starting = Literal[InstanceAction.START, InstanceAction.RESTART, InstanceAction.REDEPLOY]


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


@router.get("/preflight", response_model=list[PreflightCheckRead])
async def check_start(server_id: int, name: str, action: Starting, access: WorkspaceAccessDep, session: SessionDep,
                      user: CurrentUserDep, actions: ActionsDep,
                      source: InstanceSource = InstanceSource.DOCKER) -> list[PreflightCheckRead]:
    """What would make the instance fail to start: its port, its GPU memory and its model, read from the server now.
    Changes nothing, and the action can be started whatever it says.

    - 404 for an instance vservx doesn't see on the server.
    - 409 when the action isn't possible now; `detail` says why.
    - 503 when the connection to the server was lost.
    """
    server = await visible_server(session, access, user, server_id)
    # The checks can take a while: give the database connection back first.
    await session.close()
    with _refusals():
        return await actions.preflight(server, source, name, action)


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
