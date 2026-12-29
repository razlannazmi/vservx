from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.history.types import AuditEntry
from api.models import Server
from tests.helpers import SERVER_BODY, Db, RecordingStore


def _audit(store: RecordingStore) -> list[AuditEntry]:
    return [record for record in store.written if isinstance(record, AuditEntry)]


def _server(api: TestClient, w: str) -> int:
    response = api.post(f"{w}/servers", json=SERVER_BODY)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_failed_sign_in_with_unknown_email_keeps_no_email(client: TestClient) -> None:
    store = client.app.state.history = RecordingStore()
    response = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "guess-1234"})
    assert response.status_code == 401

    [entry] = _audit(store)
    assert (entry.action, entry.result, entry.target) == ("account.sign_in", "failed", "unknown account")
    assert entry.user_email is None
    assert "nobody@example.com" not in repr(entry)


def test_server_edit_records_field_names_not_values(api: TestClient, w: str) -> None:
    server_id = _server(api, w)
    store = api.app.state.history = RecordingStore()
    response = api.patch(f"{w}/servers/{server_id}", json={"password": "hunter2-secret"})
    assert response.status_code == 200, response.text

    [entry] = _audit(store)
    assert entry.action == "server.edit"
    assert entry.detail == {"fields": ["password"]}
    assert "hunter2-secret" not in repr(entry)


def test_deleting_server_is_audited(api: TestClient, w: str, db: Db) -> None:
    server_id = _server(api, w)

    async def uid(session: AsyncSession) -> str:
        return await session.scalar(select(Server.uid).where(Server.id == server_id))

    server_uid = db(uid)
    store = api.app.state.history = RecordingStore()
    assert api.delete(f"{w}/servers/{server_id}").status_code == 204

    [entry] = _audit(store)
    assert entry.action == "server.delete"
    assert entry.server_uid == server_uid
