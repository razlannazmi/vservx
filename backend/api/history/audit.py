"""The audit trail: who did what, written to the history store once the change has committed.

- Without a store it does nothing.
- `detail` holds field names, ids and plain settings, never secrets, passwords or keys.
- The user's name and email are copied into the entry, so it outlives the account.
"""

from typing import Any

from fastapi import Request

from api.auth.limits import client_ip
from api.db.base import utcnow
from api.history.types import AuditEntry, HistoryStore
from api.models import Server, User, Workspace

# A failed sign-in's target when the email belongs to no account. The typed email isn't kept:
# people type passwords into the email box.
UNKNOWN_ACCOUNT = "unknown account"


def audit_entry(
    request: Request,
    action: str,
    *,
    user: User | None,
    workspace: Workspace | None = None,
    server: Server | None = None,
    target: str | None = None,
    result: str = "ok",
    detail: dict[str, Any] | None = None,
) -> AuditEntry:
    return AuditEntry(
        at=utcnow(),
        action=action,
        result=result,
        user_uid=user.uid if user else None,
        user_name=user.name if user else None,
        user_email=user.email if user else None,
        workspace_uid=workspace.uid if workspace else None,
        server_uid=server.uid if server else None,
        client_ip=client_ip(request),
        target=target,
        detail=detail or {},
    )


def record_audit(request: Request, action: str, **fields: Any) -> None:
    """Write the entry audit_entry makes of these fields."""
    history: HistoryStore = request.app.state.history
    if history.persistent:
        history.write(audit_entry(request, action, **fields))


def changed_fields(before: dict[str, Any], row: object) -> list[str]:
    """Names whose value on `row` differs from `before`, in `before`'s order. Compares in memory only."""
    return [name for name, value in before.items() if getattr(row, name) != value]
