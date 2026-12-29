import json
import socket
import time
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings, get_settings
from api.enums import WorkspaceRole
from api.history.types import AuditQuery
from api.models import Server, Workspace
from tests.helpers import (
    SERVER_BODY,
    USER_PASSWORD,
    Db,
    FakeVLLM,
    RecordingStore,
    Sshd,
    docker_host,
    login_headers,
    wait_for,
    watched_server,
)
from tests.test_log_cleaner import NAMESPACE


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def store_url(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point VSERVX_HISTORY_URL at the URL the test is parametrized with. List it before `client`."""
    monkeypatch.setenv("VSERVX_HISTORY_URL", request.param)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("store_url", [f"postgresql://u:p@127.0.0.1:{_closed_port()}/x"], indirect=True)
def test_unreachable_store_does_not_block_startup(
    store_url: None, client: TestClient, admin_headers: dict[str, str], add_user: Callable[..., None]
) -> None:
    assert client.get("/api/health").status_code == 200
    status = client.get("/api/history/status", headers=admin_headers).json()
    assert status["persistent"] is True
    assert status["state"] == "unreachable"

    add_user("member@example.com")
    member = login_headers(client, "member@example.com", USER_PASSWORD)
    assert client.get("/api/history/status", headers=member).json()["queued"] is None


def test_rejects_non_postgres_url() -> None:
    with pytest.raises(ValidationError, match="postgresql://"):
        Settings(history_url="influxdb://x")


def test_history_status_without_store(api: TestClient) -> None:
    status = api.get("/api/history/status").json()
    assert status["persistent"] is False
    assert status["state"] == "off"


def test_database_reports_the_store(
    history_url: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("VSERVX_HISTORY_URL", history_url)
    get_settings.cache_clear()
    # Requested only now, so the app starts with the store set.
    api: TestClient = request.getfixturevalue("api")
    deadline = time.monotonic() + 10
    while api.get("/api/history/status").json()["state"] != "ok":
        assert time.monotonic() < deadline, "the store never became ready"
        time.sleep(0.05)
    assert api.get("/api/database").json()["history"]["state"] == "current"


def _history_paths(base: str, server_id: int) -> list[str]:
    server = f"{base}/servers/{server_id}"
    return [f"{server}/instances/vllm-llama/history", f"{server}/gpus/history", f"{server}/events",
            f"{server}/instances/vllm-llama/logs"]


def test_history_reads_follow_workspace_access(
    client: TestClient, api: TestClient, w: str, member_headers: Callable[[WorkspaceRole], dict[str, str]]
) -> None:
    mine = api.post(f"{w}/servers", json=SERVER_BODY).json()["id"]
    other = f"/api/workspaces/{api.post('/api/workspaces', json={'name': 'Other'}).json()['id']}"
    theirs = api.post(f"{other}/servers", json=SERVER_BODY).json()["id"]
    viewer = member_headers(WorkspaceRole.VIEWER)
    # Their own server's GPUs read fine; events need a store.
    _, gpus, events, _ = _history_paths(w, mine)
    assert client.get(gpus, headers=viewer).status_code == 200
    assert client.get(events, headers=viewer).status_code == 409
    # Another workspace's server, through its own path or theirs, is as good as missing.
    for path in _history_paths(other, theirs) + _history_paths(w, theirs):
        assert client.get(path, headers=viewer).status_code == 404, path


def test_events_need_a_store(api: TestClient, w: str) -> None:
    server_id = api.post(f"{w}/servers", json=SERVER_BODY).json()["id"]
    response = api.get(f"{w}/servers/{server_id}/events")
    assert response.status_code == 409
    assert response.json()["code"] == "history_store_required"


def test_max_points_is_bounded(api: TestClient, w: str) -> None:
    server_id = api.post(f"{w}/servers", json=SERVER_BODY).json()["id"]
    assert api.get(f"{w}/servers/{server_id}/gpus/history", params={"max_points": 2001}).status_code == 422


def test_live_tail_is_cleaned_and_not_stored(watching: None, client: TestClient, api: TestClient, w: str,
                                             sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker = docker_host(fake_vllm, sudo_password="ssh-pw")
    docker.logs = [f"2026-11-21T10:00:00.000000000Z {NAMESPACE}",
                   "2026-11-21T10:00:01.000000000Z INFO 11-21 10:00:01 [api_server.py:1] ready"]
    server_id = watched_server(api, w, sshd(password="ssh-pw", commands=docker))
    path = f"{w}/servers/{server_id}/instances/vllm-llama/logs"
    page = wait_for(lambda: api.get(path).json(), lambda page: bool(page.get("lines")))
    assert page["stored"] is False
    assert page["lines"][0]["text"].endswith("ready")  # newest first
    assert "sk-test-123" not in json.dumps(page)


def test_request_lines_switch_is_for_operators(client: TestClient, api: TestClient, w: str, db: Db,
                                               member_headers: Callable[[WorkspaceRole], dict[str, str]]) -> None:
    store = client.app.state.history = RecordingStore()
    server_id = api.post(f"{w}/servers", json=SERVER_BODY).json()["id"]
    path = f"{w}/servers/{server_id}"

    async def uid(session: AsyncSession) -> str:
        return await session.scalar(select(Server.uid).where(Server.id == server_id))

    viewer = member_headers(WorkspaceRole.VIEWER)
    assert client.patch(path, json={"keep_request_logs": True}, headers=viewer).status_code == 403
    operator = member_headers(WorkspaceRole.OPERATOR)
    switched = client.patch(path, json={"keep_request_logs": True}, headers=operator)
    assert switched.status_code == 200 and switched.json()["keep_request_logs"] is True
    assert store.forgotten_request_lines == []
    client.patch(path, json={"keep_request_logs": False}, headers=operator)
    assert store.forgotten_request_lines == [db(uid)]


def test_admin_logs_are_admin_only(client: TestClient,
                                   member_headers: Callable[[WorkspaceRole], dict[str, str]]) -> None:
    viewer = member_headers(WorkspaceRole.VIEWER)
    for path in ("/api/admin/logs", "/api/admin/audit"):
        assert client.get(path, headers=viewer).status_code == 403, path


def test_workspace_audit_is_owner_only_and_scoped(client: TestClient, api: TestClient, w: str, workspace: int,
                                                  db: Db,
                                                  member_headers: Callable[[WorkspaceRole], dict[str, str]]) -> None:
    store = client.app.state.history = RecordingStore()
    other = api.post("/api/workspaces", json={"name": "Other"}).json()["id"]
    operator = member_headers(WorkspaceRole.OPERATOR)
    assert client.get(f"{w}/audit", headers=operator).status_code == 403
    assert api.get(f"{w}/audit", params={"workspace": other}).status_code == 200

    async def uid(session: AsyncSession) -> str:
        return await session.scalar(select(Workspace.uid).where(Workspace.id == workspace))

    query = store.queries[-1]
    assert isinstance(query, AuditQuery)
    assert query.workspace_uid == db(uid)


def test_audit_needs_a_store(api: TestClient, w: str) -> None:
    for path in ("/api/admin/audit", "/api/admin/logs", f"{w}/audit"):
        response = api.get(path)
        assert response.status_code == 409, path
        assert response.json()["code"] == "history_store_required"
