import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.db.base import utcnow
from api.enums import ActionsOff, DockerStatus, ServerKind, WatchState, WorkspaceRole
from api.enums import InstanceAction as A
from api.enums import InstanceState as S
from api.history.types import AuditEntry, StateChange
from api.models import ActionHistory, Server
from api.service.actions import actions_off
from api.ssh.connect import Hop
from api.watch.actions import ActionHost, ActionTarget, Outcome, SudoState, offered, run_action
from api.watch.docker import DockerAccess, parse_inspect
from api.watch.server import ServerWatch, WatchConfig
from api.watch.shell import CommandResult
from tests.helpers import (
    CONTAINER_ID,
    INSPECT_OUTPUT,
    SERVER_BODY,
    VLLM_API_KEY,
    Db,
    DockerHost,
    FakeSSHD,
    FakeVLLM,
    RecordingStore,
    Sshd,
    docker_host,
    public_line,
    wait_for,
    watched_server,
)

# --- The Allow actions switch


def test_only_owner_allows_actions(client: TestClient, api: TestClient, w: str, member_headers) -> None:
    server_id = api.post(f"{w}/servers", json=SERVER_BODY).json()["id"]
    path, operator = f"{w}/servers/{server_id}", member_headers(WorkspaceRole.OPERATOR)
    assert api.get(path).json()["allow_actions"] is False
    assert client.patch(path, json={"allow_actions": True}, headers=operator).status_code == 403
    assert api.patch(path, json={"allow_actions": True}).json()["allow_actions"] is True
    # An operator may leave it on, and turn it off.
    assert client.patch(path, json={"allow_actions": True}, headers=operator).json()["allow_actions"] is True
    assert client.patch(path, json={"allow_actions": False}, headers=operator).json()["allow_actions"] is False


@pytest.mark.parametrize("change", [{"host": "10.6.6.6", "password": "typed"}, {"username": "root"}])
def test_new_machine_or_user_turns_actions_off(client: TestClient, api: TestClient, w: str, member_headers,
                                               change: dict) -> None:
    path = f"{w}/servers/{api.post(f'{w}/servers', json=SERVER_BODY).json()['id']}"
    api.patch(path, json={"allow_actions": True})
    # Sending the old value along doesn't keep it on.
    response = client.patch(path, json=change | {"allow_actions": True}, headers=member_headers(WorkspaceRole.OPERATOR))
    assert response.status_code == 200 and response.json()["allow_actions"] is False


# --- What an instance offers, and what each action runs

RUN = [A.RESTART, A.STOP, A.KILL]


@pytest.mark.parametrize(("state", "expected"), [
    (S.READY, RUN), (S.STARTING, RUN), (S.NOT_RESPONDING, RUN), (S.UNREACHABLE, RUN), (S.PAUSED, RUN),
    (S.RESTARTING, [A.STOP, A.KILL]), (S.STOPPED, [A.START]), (S.CRASHED, [A.START]),
])
def test_offered_actions(state: S, expected: list[A]) -> None:
    assert offered(state, can_redeploy=False) == expected
    assert offered(state, can_redeploy=True) == [*expected, A.REDEPLOY]


class Runner:
    """Answers every command with `reply`, or raises it."""

    def __init__(self, reply: CommandResult | Exception) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str | None, float | None]] = []

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        self.calls.append((command, stdin, timeout))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _act(reply: CommandResult | Exception, action: A = A.STOP, prefix: str = "docker") -> tuple[Outcome, Runner]:
    runner = Runner(reply)
    host = ActionHost(runner, DockerAccess(DockerStatus.PLAIN, prefix, None), SudoState("pw"))
    container = replace(parse_inspect(INSPECT_OUTPUT)[0], id="4ab1")
    target = ActionTarget(container, S.READY, None, ("vllm-key",))
    return asyncio.run(run_action(host, target, action, Settings(_env_file=None))), runner


def test_docker_actions_go_by_container_id() -> None:
    for action in (A.START, A.STOP, A.RESTART, A.KILL):
        outcome, runner = _act(CommandResult(0, "", ""), action)
        assert outcome.ok and runner.calls == [(f"docker {action.value} -- 4ab1", None, 120)]
    _, runner = _act(CommandResult(0, "", ""), prefix="sudo -S -p '' docker")
    assert runner.calls[0][:2] == ("sudo -S -p '' docker stop -- 4ab1", "pw\n")


def test_failures_say_what_happened() -> None:
    outcome, _ = _act(CommandResult(1, "", "Error: \x1b[31mvllm-key\x1b[0m HF_TOKEN=abc refused\n"))
    assert not outcome.ok and not outcome.unsettled and "refused" in outcome.message
    assert "vllm-key" not in outcome.message and "abc" not in outcome.message
    for reply in (TimeoutError(), CommandResult(-1, "", ""), OSError("gone")):
        outcome, _ = _act(reply)
        assert not outcome.ok and outcome.unsettled and "may yet finish" in outcome.message


# --- What the watch lends an action


def _watch(host: FakeSSHD, history: Any = None) -> ServerWatch:
    hop = Hop(name="gpu-7", host=host.host, port=host.port, username="ubuntu", password="ssh-pw",
              client_key=None, host_key=public_line(host.host_key))
    settings = Settings(usage_interval_seconds=0.1, discovery_interval_seconds=0.3, ssh_connect_timeout=2.0)
    return ServerWatch(WatchConfig(server_id=1, server_uid="srv-1", hops=[hop], sudo_password="ssh-pw"), settings,
                       asyncio.Semaphore(8), {}, None, history)


async def _until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.05)


def test_instance_ended_on_purpose_is_stopped_not_crashed(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker = docker_host(fake_vllm, sudo_password="ssh-pw")
    store = RecordingStore()
    watch = _watch(sshd(password="ssh-pw", commands=docker), history=store)

    def states() -> list[S]:
        return [instance.state for instance in watch.view().instances]

    async def scenario() -> None:
        task = asyncio.create_task(watch.run())
        await _until(lambda: states() == [S.READY])
        host, target = watch.action_host(), watch.action_target("vllm-llama")
        assert host.docker.prefix and target.container.id == CONTAINER_ID
        # Docker gives 137 when vLLM didn't end within its 10 seconds.
        run = watch.ending("vllm-llama")
        docker.exit(CONTAINER_ID, 137)
        assert await watch.look_again()
        assert states() == [S.STOPPED]
        # Not ended on purpose after all: the same exit is a crash.
        watch.ended("vllm-llama", run, Outcome(False), stays_down=True)
        assert await watch.look_again()
        assert states() == [S.CRASHED]
        # A watch that ends while someone waits for it doesn't keep them waiting.
        waiting = asyncio.create_task(watch.look_again())
        await asyncio.sleep(0)
        task.cancel()
        assert await asyncio.wait_for(waiting, 2) is False

    asyncio.run(scenario())
    changes = [r.to_state for r in store.written if isinstance(r, StateChange) and r.series]
    assert changes[-2:] == ["stopped", "crashed"]
    # Not connected any more.
    assert watch.action_host() is None and asyncio.run(watch.look_again()) is False


def test_only_the_run_an_action_ended_is_stopped(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker = docker_host(fake_vllm, sudo_password="ssh-pw")
    watch = _watch(sshd(password="ssh-pw", commands=docker))
    running = docker.inspect

    async def state(inspect: str, hour: int) -> S:
        """The state once Docker answers with this, for a run begun at that hour."""
        docker.inspect = inspect.replace("2026-10-29T08", f"2026-10-29T{hour:02}")
        assert await watch.look_again()
        return watch.view().instances[0].state

    async def scenario() -> None:
        task = asyncio.create_task(watch.run())
        await _until(lambda: [each.state for each in watch.view().instances] == [S.READY])
        docker.exit(CONTAINER_ID, 137)
        exited = docker.inspect
        # A crash-looping container had begun another run by the time the stop reached it.
        run = watch.ending("vllm-llama")
        assert await state(exited, 9) is S.CRASHED
        watch.ended("vllm-llama", run, Outcome(True), stays_down=True)
        assert await state(exited, 9) is S.STOPPED
        # Someone started it since, and it crashed.
        assert await state(exited, 10) is S.CRASHED
        # A stop that got no answer may still finish, but not for ever.
        assert await state(running, 11) is S.READY
        run = watch.ending("vllm-llama")
        watch.ended("vllm-llama", run, Outcome(False, unsettled=True), stays_down=True)
        assert await state(exited, 11) is S.STOPPED
        assert await state(running, 11) is S.READY
        run.until = utcnow()
        assert await state(running, 11) is S.READY
        assert await state(exited, 11) is S.CRASHED
        task.cancel()

    asyncio.run(scenario())


# --- Running and recording actions, through the API

BODY = {"container_id": CONTAINER_ID}
View = Callable[[], dict]


def _ready(api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> tuple[DockerHost, str, View]:
    """A watched server that allows actions, with vllm-llama ready: what answers for it, the instance's
    path, and a function that reads the watch."""
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    server_id = watched_server(api, w, sshd(password="ssh-pw", commands=host))
    server = f"{w}/servers/{server_id}"
    assert api.patch(server, json={"allow_actions": True}).status_code == 200

    def view() -> dict:
        return api.get(f"{server}/watch").json()

    wait_for(view, lambda v: v["instances"] and v["instances"][0]["state"] == "ready")
    return host, f"{server}/instances/vllm-llama", view


def _done(view: View) -> dict:
    return wait_for(view, lambda v: v["latest_actions"] and v["latest_actions"][0]["result"] != "running")


def _rows(db: Db) -> list[tuple]:
    async def read(session: AsyncSession) -> list[tuple]:
        rows = await session.execute(select(ActionHistory.action, ActionHistory.result, ActionHistory.detail)
                                     .where(ActionHistory.action.like("instance.%")).order_by(ActionHistory.id))
        return [tuple(row) for row in rows]

    return db(read)


def test_stop_is_run_and_recorded(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                  fake_vllm: FakeVLLM, db: Db) -> None:
    host, path, view = _ready(api, w, sshd, fake_vllm)
    store = client.app.state.actions._history = RecordingStore()
    assert view()["instances"][0]["actions"] == ["restart", "stop", "kill"]

    response = api.post(f"{path}/stop", json=BODY)

    assert (response.status_code, response.json()["result"]) == (202, "running")
    after = _done(view)
    assert (after["latest_actions"][0]["result"], after["latest_actions"][0]["by"]) == ("ok", "Admin")
    assert (after["instances"][0]["state"], after["instances"][0]["actions"]) == ("stopped", ["start"])
    assert host.acted == [f"stop -- {CONTAINER_ID}"]
    assert _rows(db) == [("instance.stop", "ok", None)]
    [entry] = [record for record in store.written if isinstance(record, AuditEntry)]
    assert (entry.action, entry.result, entry.target, entry.detail) == (
        "instance.stop", "ok", "vllm-llama", {"source": "docker"})


def test_who_may_act(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM,
                     member_headers, outsider_headers) -> None:
    host, path, _ = _ready(api, w, sshd, fake_vllm)
    viewer = member_headers(WorkspaceRole.VIEWER)
    assert client.post(f"{path}/stop", json=BODY, headers=viewer).status_code == 403
    assert client.post(f"{path}/stop", json=BODY, headers=outsider_headers).status_code == 404
    assert api.post(path.replace("vllm-llama", "nginx") + "/stop", json=BODY).status_code == 404
    assert api.post(f"{path}/exec", json=BODY).status_code == 422
    assert host.acted == []


def test_refused_actions(watching: None, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    host, path, _ = _ready(api, w, sshd, fake_vllm)
    replaced = api.post(f"{path}/stop", json={"container_id": "other"})
    assert replaced.status_code == 409 and "replaced" in replaced.json()["detail"]
    assert api.post(f"{path}/start", json=BODY).status_code == 409  # it's running
    host.action_delay = 1.0
    assert api.post(f"{path}/restart", json=BODY).status_code == 202
    second = api.post(f"{path}/stop", json=BODY)
    assert second.status_code == 409 and "Restart is already running" in second.json()["detail"]


def test_failure_is_masked_and_hidden_from_viewers(watching: None, client: TestClient, api: TestClient, w: str,
                                                   sshd: Sshd, fake_vllm: FakeVLLM, member_headers, db: Db) -> None:
    host, path, view = _ready(api, w, sshd, fake_vllm)
    host.action_error = f"cannot stop: {VLLM_API_KEY}\n"
    api.post(f"{path}/stop", json=BODY)
    [action] = _done(view)["latest_actions"]
    assert action["result"] == "failed" and "cannot stop" in action["message"]
    assert VLLM_API_KEY not in action["message"]
    assert _rows(db) == [("instance.stop", "failed", action["message"])]
    watch_path = path.rsplit("/instances", 1)[0] + "/watch"
    [seen] = client.get(watch_path, headers=member_headers(WorkspaceRole.VIEWER)).json()["latest_actions"]
    assert (seen["result"], seen["message"]) == ("failed", None)


def test_no_row_no_action(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                          fake_vllm: FakeVLLM, monkeypatch: pytest.MonkeyPatch) -> None:
    host, path, _ = _ready(api, w, sshd, fake_vllm)

    def broken() -> None:
        raise RuntimeError("database is gone")

    with monkeypatch.context() as patch:
        patch.setattr(client.app.state.actions, "_sessionmaker", broken)
        with pytest.raises(RuntimeError):
            api.post(f"{path}/stop", json=BODY)
    assert host.acted == []
    # Not left as running.
    assert api.post(f"{path}/stop", json=BODY).status_code == 202


def test_actions_off(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM,
                     monkeypatch: pytest.MonkeyPatch) -> None:
    host, path, view = _ready(api, w, sshd, fake_vllm)
    server = path.rsplit("/instances", 1)[0]
    api.patch(server, json={"allow_actions": False})
    assert (view()["actions_off"], view()["instances"][0]["actions"]) == ("not_allowed", [])
    assert api.post(f"{path}/stop", json=BODY).status_code == 409
    api.patch(server, json={"allow_actions": True})
    monkeypatch.setattr(client.app.state.actions, "_settings", Settings(_env_file=None, actions_enabled=False))
    assert view()["actions_off"] == "disabled" and api.post(f"{path}/stop", json=BODY).status_code == 409
    assert host.acted == []


def test_switched_off_before_it_ran(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                    fake_vllm: FakeVLLM, monkeypatch: pytest.MonkeyPatch) -> None:
    host, path, view = _ready(api, w, sshd, fake_vllm)

    async def switched_off(watch: ServerWatch, reread_logs: str | None = None) -> bool:
        async with client.app.state.sessionmaker() as session:
            await session.execute(update(Server).values(allow_actions=False))
            await session.commit()
        return True

    monkeypatch.setattr(ServerWatch, "look_again", switched_off)
    assert api.post(f"{path}/stop", json=BODY).status_code == 202
    [action] = _done(view)["latest_actions"]
    assert (action["result"], action["message"]) == ("failed", "Actions are off for this server.")
    assert host.acted == []


def test_this_machine_in_container_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("api.watch.local.in_container", lambda: True)
    server = Server(name="box", kind=ServerKind.THIS_MACHINE, allow_actions=True)
    assert actions_off(server, WatchState.CONNECTED, Settings(_env_file=None)) is ActionsOff.READ_ONLY


def test_interrupted_by_restart(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                fake_vllm: FakeVLLM, db: Db) -> None:
    host, path, _ = _ready(api, w, sshd, fake_vllm)
    actions = client.app.state.actions
    store = actions._history = RecordingStore()
    host.action_delay = 30.0
    api.post(f"{path}/stop", json=BODY)
    wait_for(lambda: host.acted, bool)

    client.portal.call(actions.stop)
    client.portal.call(actions.start)

    assert _rows(db) == [("instance.stop", "interrupted", None)]
    assert [(entry.action, entry.result) for entry in store.written if isinstance(entry, AuditEntry)] == [
        ("instance.stop", "interrupted")]
