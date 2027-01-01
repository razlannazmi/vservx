import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import asyncssh
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.db.base import utcnow
from api.enums import ActionsOff, DockerStatus, InstanceSource, ServerKind, WatchState, WorkspaceRole
from api.enums import InstanceAction as A
from api.enums import InstanceState as S
from api.history.types import AuditEntry, StateChange
from api.models import ActionHistory, Server
from api.service.actions import actions_off
from api.ssh.connect import Hop
from api.watch.actions import (
    ActionHost,
    ActionTarget,
    Outcome,
    SudoState,
    offered,
    run_action,
    run_systemctl,
)
from api.watch.docker import DockerAccess, parse_inspect
from api.watch.server import ServerWatch, WatchConfig
from api.watch.shell import CommandResult
from api.watch.systemd import safe_unit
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
    SystemdHost,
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
        assert outcome.ok and runner.calls == [(f"docker {action.value} -- 4ab1", None, pytest.approx(120, abs=1))]
    _, runner = _act(CommandResult(0, "", ""), prefix="sudo -S -p '' docker")
    assert runner.calls[0][:2] == ("sudo -S -p '' docker stop -- 4ab1", "pw\n")


def test_failures_say_what_happened() -> None:
    outcome, _ = _act(CommandResult(1, "", "Error: \x1b[31mvllm-key\x1b[0m HF_TOKEN=abc refused\n"))
    assert not outcome.ok and not outcome.unsettled and "refused" in outcome.message
    assert "vllm-key" not in outcome.message and "abc" not in outcome.message
    for reply in (TimeoutError(), CommandResult(-1, "", ""), OSError("gone")):
        outcome, _ = _act(reply)
        assert not outcome.ok and outcome.unsettled and "may still finish" in outcome.message


SYSTEMCTL = "LC_ALL=C systemctl --no-ask-password"
DENIED = CommandResult(1, "", "Failed to stop vllm.service: Interactive authentication required.\n")
NEEDS_PASSWORD = CommandResult(1, "", "sudo: a password is required\n")
REJECTED = CommandResult(1, "", "Sorry, try again.\n\nsudo: no password was provided\n")
DONE = CommandResult(0, "", "")
NO_DOCKER = DockerAccess(DockerStatus.UNAVAILABLE, None, None)


class Scripted:
    """Answers each command with the next of `replies`, or raises it."""

    def __init__(self, replies: list[CommandResult | Exception]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, str | None]] = []

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        self.calls.append((command, stdin))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _systemctl(host: ActionHost, action: A, source: InstanceSource = InstanceSource.SYSTEMD) -> Outcome:
    unit = replace(parse_inspect(INSPECT_OUTPUT)[0], id="", name="vllm.service", source=source)
    return asyncio.run(run_action(host, ActionTarget(unit, S.READY, None, ()), action, Settings(_env_file=None)))


def test_systemctl_falls_back_to_sudo_and_stops_at_a_rejection() -> None:
    runner = Scripted([DENIED, NEEDS_PASSWORD, REJECTED, DENIED, NEEDS_PASSWORD])
    host = ActionHost(runner, NO_DOCKER, SudoState("pw"))
    outcome = _systemctl(host, A.STOP)
    assert runner.calls == [
        (f"{SYSTEMCTL} stop -- vllm.service", None),
        ("LC_ALL=C sudo -n systemctl --no-ask-password stop -- vllm.service", None),
        ("LC_ALL=C sudo -S -p '' systemctl --no-ask-password stop -- vllm.service", "pw\n")]
    assert not outcome.ok and "rejected" in outcome.message
    # The password isn't tried again: repeated wrong ones can lock the account.
    assert "rejected" in _systemctl(host, A.STOP).message
    assert len(runner.calls) == 5


@pytest.mark.parametrize(("source", "replies", "calls", "says"), [
    # Only a refusal moves on to sudo, so nothing runs twice.
    (InstanceSource.SYSTEMD, [CommandResult(5, "", "Failed to stop vllm.service: Unit not loaded.\n")], 1, "not loaded"),
    (InstanceSource.SYSTEMD, [DENIED, NEEDS_PASSWORD], 2, "Add the sudo password"),
    (InstanceSource.SYSTEMD_USER, [DENIED], 1, "authentication required"),
])
def test_systemctl_failures(source: InstanceSource, replies: list[CommandResult], calls: int, says: str) -> None:
    runner = Scripted(replies)
    outcome = _systemctl(ActionHost(runner, NO_DOCKER, SudoState(None)), A.STOP, source)
    assert (outcome.ok, len(runner.calls)) == (False, calls) and says in outcome.message


def test_systemd_commands() -> None:
    def commands(action: A, *replies: CommandResult, source: InstanceSource = InstanceSource.SYSTEMD) -> list[str]:
        runner = Scripted([*replies, DONE, DONE])
        _systemctl(ActionHost(runner, NO_DOCKER, SudoState(None)), action, source)
        return [command for command, _ in runner.calls]

    assert commands(A.KILL) == [f"{SYSTEMCTL} stop --no-block -- vllm.service",
                                f"{SYSTEMCTL} kill -s SIGKILL -- vllm.service"]
    assert commands(A.REDEPLOY) == [f"{SYSTEMCTL} daemon-reload", f"{SYSTEMCTL} restart -- vllm.service"]
    assert commands(A.RESTART, source=InstanceSource.SYSTEMD_USER) == [
        "LC_ALL=C systemctl --user --no-ask-password restart -- vllm.service"]
    # Not restarted on the old settings when the new ones couldn't be loaded.
    assert commands(A.REDEPLOY, CommandResult(1, "", "Reload daemon failed: x\n")) == [f"{SYSTEMCTL} daemon-reload"]


def test_force_kill_of_a_unit_that_stopped_first() -> None:
    # A unit that isn't enabled is unloaded as soon as it has stopped, here before the kill reached it.
    gone = CommandResult(1, "", "Failed to kill unit vllm.service: Unit vllm.service not loaded.\n")
    assert _systemctl(ActionHost(Scripted([DONE, gone]), NO_DOCKER, SudoState(None)), A.KILL).ok
    # Any other failure may leave the stop going on.
    for replies in ([DENIED, NEEDS_PASSWORD], [asyncssh.ChannelOpenError(1, "SSH connection closed")]):
        outcome = _systemctl(ActionHost(Scripted([DONE, *replies]), NO_DOCKER, SudoState(None)), A.KILL)
        assert (outcome.ok, outcome.unsettled) == (False, True)


def test_wrong_sudo_password_is_tried_once_by_actions_at_the_same_moment() -> None:
    tried = []

    class Sudo:
        async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
            await asyncio.sleep(0)
            if " -S " in command:
                tried.append(command)
                return REJECTED
            return NEEDS_PASSWORD if " -n " in command else DENIED

    async def both() -> list[CommandResult]:
        host = ActionHost(Sudo(), NO_DOCKER, SudoState("pw"))
        return await asyncio.gather(*(run_systemctl(host, f"stop -- {n}.service", False, 5) for n in "ab"))

    assert all("rejected" in result.stderr for result in asyncio.run(both()))
    assert len(tried) == 1


def test_lost_connection_proves_no_sudo_password() -> None:
    lost = CommandResult(-1, "", "")
    host = ActionHost(Scripted([DENIED, NEEDS_PASSWORD, lost]), NO_DOCKER, SudoState("pw"))
    assert _systemctl(host, A.STOP).unsettled
    # Still tried by one command at a time.
    assert not host.sudo.accepted


def test_unsafe_unit_names_are_refused() -> None:
    assert safe_unit("vllm@a.service") and safe_unit("vllm\\x2dllama.service")
    assert not any(safe_unit(name) for name in
                   ("vllm-*.service", "a b.service", "x;y.service", "--now.service\n", "vllm"))


# --- What the watch lends an action


def _watch(host: FakeSSHD, history: Any = None, discovery: float = 0.3) -> ServerWatch:
    hop = Hop(name="gpu-7", host=host.host, port=host.port, username="ubuntu", password="ssh-pw",
              client_key=None, host_key=public_line(host.host_key))
    settings = Settings(usage_interval_seconds=0.1, discovery_interval_seconds=discovery, ssh_connect_timeout=2.0)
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


def test_what_an_unsettled_action_changes_shows_soon(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker = docker_host(fake_vllm, sudo_password="ssh-pw")
    watch = _watch(sshd(password="ssh-pw", commands=docker), discovery=60)

    def found() -> list[str]:
        return [instance.container_id for instance in watch.view().instances]

    async def scenario() -> None:
        task = asyncio.create_task(watch.run())
        await _until(lambda: found() == [CONTAINER_ID])
        docker.relaunch("c" * 64)
        await asyncio.sleep(0.5)
        assert found() == [CONTAINER_ID]
        watch.keep_looking()
        await _until(lambda: found() == ["c" * 64])
        docker.relaunch("d" * 64)
        await _until(lambda: found() == ["d" * 64])
        task.cancel()

    asyncio.run(scenario())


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
        # A stopped unit that systemd unloaded has no start time, and neither has one that failed before vLLM began.
        assert await state(running, 12) is S.READY
        run = watch.ending("vllm-llama")
        watch.ended("vllm-llama", run, Outcome(True), stays_down=True)
        unloaded = exited.replace("2026-10-29T08:00:00.123456789Z", "0001-01-01T00:00:00Z")
        assert await state(unloaded.replace('"ExitCode": 137', '"ExitCode": 0'), 12) is S.STOPPED
        assert await state(unloaded, 12) is S.CRASHED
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


def test_systemd_service_is_redeployed(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                       fake_vllm: FakeVLLM, member_headers, db: Db) -> None:
    host = SystemdHost(fake_vllm)
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    path, source = f"{server}/instances/vllm-llama.service/redeploy", {"source": "systemd"}

    def view() -> dict:
        return api.get(f"{server}/watch").json()

    wait_for(view, lambda v: v["instances"] and v["instances"][0]["state"] == "ready")
    assert api.get(path, params=source).status_code == 409  # actions are off
    api.patch(server, json={"allow_actions": True})
    assert view()["instances"][0]["actions"] == ["restart", "stop", "kill", "redeploy"]
    host.needs_reload = True
    assert api.get(path, params=source).json()["unit_changed"] is True
    assert client.get(path, params=source, headers=member_headers(WorkspaceRole.VIEWER)).status_code == 403
    assert api.get(path.replace("vllm-llama", "nginx"), params=source).status_code == 404

    assert api.post(path, params=source, json={"container_id": ""}).status_code == 202

    assert _done(view)["latest_actions"][0]["result"] == "ok"
    assert host.acted == [f"{SYSTEMCTL} daemon-reload", f"{SYSTEMCTL} restart -- vllm-llama.service"]
    assert _rows(db) == [("instance.redeploy", "ok", None)]


def test_service_that_wont_stop_can_be_force_killed(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                    fake_vllm: FakeVLLM) -> None:
    host = SystemdHost(fake_vllm)
    host.show = host.show.replace("ActiveState=active\nSubState=running", "ActiveState=deactivating\nSubState=stop-sigterm")
    host.killed = (host.show.replace("ActiveState=deactivating", "ActiveState=failed")
                   .replace("Result=success", "Result=signal").replace("ExecMainStatus=0", "ExecMainStatus=9"))
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    api.patch(server, json={"allow_actions": True})

    def view() -> dict:
        return api.get(f"{server}/watch").json()

    [instance] = wait_for(view, lambda v: v["instances"])["instances"]
    assert (instance["state"], instance["actions"]) == ("stopped", ["kill"])
    path = f"{server}/instances/vllm-llama.service/kill"
    assert api.post(path, params={"source": "systemd"}, json={"container_id": ""}).status_code == 202
    [instance] = _done(view)["instances"]
    assert (instance["state"], instance["actions"]) == ("stopped", ["start", "redeploy"])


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
    for redeploy in (api.get(f"{path}/redeploy"), api.post(f"{path}/redeploy", json=BODY)):
        assert (redeploy.status_code, redeploy.json()["detail"]) == (
            409, "Redeploy is only for containers started by docker compose.")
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
    assert (action["result"], action["message"]) == ("failed", "Actions are disabled for this server.")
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
