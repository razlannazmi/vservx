from collections.abc import Collection
from typing import Any

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.enums import ServerKind, UserRole, WorkspaceRole
from api.models import SavedKey, Server, User, WorkspaceMember
from api.schemas import ServerCreate, ServerUpdate
from api.schemas.server import check_kind_fields

_KIND_FIELDS = ("host", "username", "auth_type", "password", "ssh_key_id", "jump_server_id", "jump_only")

# Most jump hosts allowed in front of any one server.
MAX_JUMP_HOSTS = 8


def _reveal(fields: dict[str, Any]) -> dict[str, Any]:
    """Unwrap SecretStr values so the model stores the secret, not its masked form."""
    return {name: value.get_secret_value() if isinstance(value, SecretStr) else value
            for name, value in fields.items()}


def server_from_create(data: ServerCreate, workspace_id: int) -> Server:
    return Server(**_reveal(data.model_dump()), workspace_id=workspace_id)


async def owner_is_admin(session: AsyncSession, workspace_id: int) -> bool:
    """True when the workspace's owner is an admin who is active and approved."""
    owner = await session.scalar(
        select(User)
        .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
        .where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.role == WorkspaceRole.OWNER)
    )
    return owner is not None and owner.role is UserRole.ADMIN and owner.is_active and not owner.is_pending


async def has_this_machine(session: AsyncSession, workspace_id: int) -> bool:
    return await session.scalar(
        select(Server.id).where(Server.workspace_id == workspace_id, Server.kind == ServerKind.THIS_MACHINE).limit(1)
    ) is not None


async def can_see_this_machine(session: AsyncSession, server: Server, user: User) -> bool:
    """Whether the user may see the server's instances, GPUs and snapshots. Always true for an SSH server.
    This machine is for app admins, and for everyone else only while its workspace's owner is an admin."""
    if server.kind is not ServerKind.THIS_MACHINE or user.role is UserRole.ADMIN:
        return True
    return await owner_is_admin(session, server.workspace_id)


def require_retyped(server: Server, given: Collection[str], what: str) -> None:
    """Raise ValueError if a stored password would go to a machine or user it wasn't saved for. `given` names
    the passwords the request sets or removes; `what` says what changed."""
    missing = [label for name, label in (("password", "sign-in"), ("sudo_password", "sudo"))
               if getattr(server, name) is not None and name not in given]
    if missing:
        raise ValueError(f"{what}, so enter the {' and '.join(missing)} password{'s' if len(missing) > 1 else ''} "
                         "again. A stored password is used only for the machine and user it was saved for.")


def apply_server_update(server: Server, update: ServerUpdate) -> bool:
    """Apply a partial update. True when the server may be another machine from now on.

    Raises ValueError, leaving the server unchanged, if the merged settings don't fit the server's
    kind, or a stored password would go to another machine or user.
    Actions were allowed for the machine and user that were there before, so they turn off with either.
    """
    allowed_actions = server.allow_actions
    fields = _reveal(update.model_dump(exclude_unset=True))
    kind = fields.get("kind", server.kind)
    # Switching kind starts the connection settings from scratch.
    if kind is not server.kind:
        base = {name: False if name == "jump_only" else None for name in _KIND_FIELDS}
    else:
        base = {name: getattr(server, name) for name in _KIND_FIELDS}
    merged = {name: fields.get(name, base[name]) for name in _KIND_FIELDS}
    check_kind_fields(kind, **merged)
    address = (server.kind, server.host, server.port)
    new_address = (kind, merged["host"], fields.get("port", server.port)) != address
    # A recorded host key proves which machine answers, whatever the route to it.
    new_route = server.host_key is None and merged["jump_server_id"] != server.jump_server_id
    forgotten: tuple[str, ...] = ()
    if new_address or new_route:
        # A new kind drops the stored sign-in password by itself.
        dropped = {"password"} if kind is not server.kind else set()
        require_retyped(server, fields.keys() | dropped, "The address changed" if new_address else "The route changed")
        forgotten = ("password", "sudo_password")
    elif merged["username"] != server.username:
        # The sudo password is typed into the new user's session, where that user decides what `sudo` runs.
        require_retyped(server, fields.keys() | {"password"}, "The user changed")
        forgotten = ("sudo_password",)
    # A password that can't be decrypted isn't asked for, but works again if its key file comes back.
    for name in forgotten:
        setattr(server, name, None)
    if kind is not server.kind:
        for name, value in base.items():
            setattr(server, name, value)
    for name, value in fields.items():
        setattr(server, name, value)
    # A new address is a new identity to learn, and this machine has no host key to trust.
    if new_address:
        server.host_key = None
        server.host_key_recorded_at = None
    if forgotten and allowed_actions:
        server.allow_actions = False
    return new_address or new_route


async def reset_untested_behind(session: AsyncSession, server: Server) -> list[Server]:
    """Clear the stored passwords and turn off the actions of servers reached through this one, now that it may be
    another machine. Returns the servers whose actions this turned off.

    - A server with a recorded host key keeps both: only that machine can answer for it.
    - Servers behind such a server keep theirs too, because the way to them is still proven.
    """
    switched_off = []
    frontier = [server.id]
    while frontier:
        untested = list(await session.scalars(
            select(Server).where(Server.jump_server_id.in_(frontier), Server.host_key.is_(None))))
        for behind in untested:
            behind.password = behind.sudo_password = None
            if behind.allow_actions:
                behind.allow_actions = False
                switched_off.append(behind)
        frontier = [behind.id for behind in untested]
    return switched_off


async def _jump_hosts_in_front(session: AsyncSession, server: Server) -> int:
    """Walk the jump links in front of the server and count them."""
    count = 0
    jump_id = server.jump_server_id
    while jump_id is not None:
        if jump_id == server.id:
            raise ValueError("A server cannot be its own jump host, directly or through others")
        count += 1
        if count > MAX_JUMP_HOSTS:
            raise ValueError(f"A server can have at most {MAX_JUMP_HOSTS} jump hosts in front of it")
        jump = await session.get(Server, jump_id)
        # Another workspace's server is as good as missing.
        if jump is None or jump.workspace_id != server.workspace_id:
            raise ValueError(f"Jump server {jump_id} does not exist")
        if jump.kind is ServerKind.THIS_MACHINE:
            raise ValueError("This machine cannot be a jump host")
        jump_id = jump.jump_server_id
    return count


async def _levels_behind(session: AsyncSession, server_id: int) -> int:
    """How many levels of servers jump through this one, directly or through others."""
    levels, frontier = 0, [server_id]
    while levels <= MAX_JUMP_HOSTS:
        frontier = list(await session.scalars(select(Server.id).where(Server.jump_server_id.in_(frontier))))
        if not frontier:
            break
        levels += 1
    return levels


async def check_links(session: AsyncSession, server: Server) -> None:
    """Raise ValueError if the server's saved key or jump chain is invalid. Works for an
    unsaved server too.

    Runs without autoflush so a pending bad id is reported here instead of failing the
    flush as a foreign-key error.
    """
    with session.no_autoflush:
        # Servers that jump through this one would build a hop with no host.
        if server.kind is ServerKind.THIS_MACHINE and server.id is not None and await count_servers_behind(session, server.id):
            raise ValueError("This machine cannot be a jump host")
        if server.ssh_key_id is not None:
            key = await session.get(SavedKey, server.ssh_key_id)
            # Another workspace's key is as good as missing.
            if key is None or key.workspace_id != server.workspace_id:
                raise ValueError(f"Saved key {server.ssh_key_id} does not exist")
        in_front = await _jump_hosts_in_front(session, server)
        # Servers behind this one inherit its chain, so they must stay within the limit too.
        if server.id is not None and in_front + await _levels_behind(session, server.id) > MAX_JUMP_HOSTS:
            raise ValueError(
                f"This would put more than {MAX_JUMP_HOSTS} jump hosts in front of a server behind this one"
            )


async def count_servers_behind(session: AsyncSession, server_id: int) -> int:
    """How many servers use this one as their jump host."""
    return await session.scalar(
        select(func.count()).select_from(Server).where(Server.jump_server_id == server_id)
    ) or 0
