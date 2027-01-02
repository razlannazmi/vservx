import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.config import Settings
from api.enums import DockerStatus, InstanceState, WorkspaceRole
from api.watch.actions import ActionHost, ActionTarget, Outcome, SudoState
from api.watch.compose import (
    ComposeCheck,
    ComposeSource,
    FileCheck,
    check,
    compose_args,
    files_command,
    parse_files,
    read_source,
    redeploy,
    service_settings,
    trial_args,
    up_command,
)
from api.watch.docker import DockerAccess, ImageDefaults, image_format, parse_image_inspect, parse_inspect
from api.watch.frameworks import Container
from api.watch.shell import CommandResult
from tests.helpers import (
    COMPOSE_LABELS,
    CONTAINER_ID,
    FakeVLLM,
    Sshd,
    docker_host,
    files_output,
    image_line,
    inspect_line,
    wait_for,
    watched_server,
)

SOURCE = ComposeSource("llm", "web", "/srv/llm", ("/srv/llm/a.yaml", "/srv/llm/b.yaml"), ())
IMAGE = ImageDefaults(None, None, frozenset(), "", "")

# --- Which containers can be redeployed


def _container(**labels: str) -> Container:
    return parse_inspect(inspect_line(compose=COMPOSE_LABELS | labels))[0]


def test_reads_compose_labels() -> None:
    assert read_source(_container(), IMAGE) == SOURCE
    assert read_source(_container(environment_file="/srv/x.env"), IMAGE) == replace(SOURCE, env_files=("/srv/x.env",))


@pytest.mark.parametrize("labels, image, reason", [
    ({"project": "", "service": "", "config_files": ""}, IMAGE, "Redeploy is only for containers started by docker compose."),
    ({"service": "--help me"}, IMAGE, "Redeploy is only for containers started by docker compose."),
    ({"oneoff": "True"}, IMAGE, "one-off"),
    ({"config_files": "-"}, IMAGE, "did not record a file"),
    ({"config_files": "compose.yaml"}, IMAGE, "did not record a file"),
    ({"working_dir": "/srv/a\nb"}, IMAGE, "did not record a file"),
    ({}, None, "unable to read"),
    # An image can claim to be started by compose, from a file it can write itself.
    ({}, replace(IMAGE, compose_paths=frozenset({"config_files"})), "cannot be trusted"),
    ({}, replace(IMAGE, compose_paths=frozenset({"environment_file"})), "cannot be trusted"),
])
def test_untrusted_or_missing_source(labels: dict[str, str], image: ImageDefaults | None, reason: str) -> None:
    assert reason in read_source(_container(**labels), image)


def test_path_labels_of_an_image() -> None:
    [image] = parse_image_inspect(image_line(compose={"working_dir": "", "config_files": "/cache/x.yaml"})).values()
    assert image.compose_paths == {"config_files"}


def test_image_settings_are_asked_for_by_dockers_own_names() -> None:
    # `.Id` is only in the raw JSON, and there Docker 29 leaves out fields without a value: the template fails.
    assert '"id":{{json .ID}}' in image_format()


def test_redeploy_is_offered_for_compose(watching: None, api: TestClient, w: str, sshd: Sshd,
                                         fake_vllm: FakeVLLM) -> None:
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    api.patch(server, json={"allow_actions": True})

    def instance() -> dict:
        return next(iter(api.get(f"{server}/watch").json()["instances"]), {})

    plain = wait_for(instance, lambda i: i.get("state") == "ready")
    assert plain["redeploy_message"] == "Redeploy is only for containers started by docker compose."
    assert "redeploy" not in plain["actions"]
    host.compose()
    offered = wait_for(instance, lambda i: i["redeploy_message"] is None)
    assert offered["actions"] == ["restart", "stop", "kill", "redeploy"]


# --- What the checks find


def _files(*rows: tuple[str, ...]) -> str:
    return "".join("\t".join(row) + "\n" for row in rows)


A = "/srv/a.yaml"
ME = ("user", "1000")
ROOT = ("-", "755", "0", "root", "root", "1", "/")
SRV = ("-", "755", "0", "root", "root", "1", "/srv")
MINE = ("-", "644", "1000", "ops", "ops", "1798570835", A)
DONE = ("file", "ab" * 32, A)


def _found(*rows: tuple[str, ...], end: tuple[str, ...] = DONE) -> tuple[list[FileCheck], str | None]:
    """A's check, with these rows on the way to it."""
    return parse_files(_files(ME, ("path", A), ROOT, *rows, end), [A])


def test_files_only_their_owner_can_change() -> None:
    [found], problem = _found(SRV, MINE)
    assert problem is None and (found.path, found.owner, found.writable_by) == (A, "ops", ())
    assert found.changed_at == datetime(2026, 12, 29, 19, 0, 35, tzinfo=UTC)
    # A user's own private group isn't someone else.
    assert _found(SRV, ("-", "664", *MINE[2:]))[0][0].writable_by == ()


@pytest.mark.parametrize("row", [("-", "666", *MINE[2:]), ("-", "1777", "0", "root", "root", "1", "/scratch")])
def test_file_everyone_can_change_is_refused(row: tuple[str, ...]) -> None:
    assert "Everyone on the server can change" in _found(SRV, row, MINE)[1]


def test_folder_where_everyone_could_add_an_env_file_is_refused() -> None:
    env, open_folder = "/scratch/.env", ("-", "777", "0", "root", "root", "1", "/scratch")
    rows = _files(ME, ("path", A), ROOT, SRV, MINE, DONE, ("path", env), ROOT, open_folder,
                  ("missing", "/scratch"))
    assert "can change /scratch," in parse_files(rows, [A, env], optional=[env])[1]


def test_others_who_can_change_a_file_are_named() -> None:
    shared = ("-", "775", "1001", "alice", "ml", "1", "/srv/shared")
    assert _found(SRV, shared, MINE)[0][0].writable_by == ("alice (/srv/shared)", "group ml (/srv/shared)")
    # With an access list, the group's right to write can be another person's.
    listed = ("+", "664", "0", "root", "root", "1", A)
    assert _found(SRV, listed)[0][0].writable_by == ("people in its access list",)


def test_files_that_cannot_be_checked() -> None:
    env = "/srv/.env"
    good = [ME, ("path", A), ROOT, SRV, MINE, DONE]
    missing, unreadable = ("missing", "/srv"), ("unreadable", "/srv")
    assert f"cannot read {A}" in _found(SRV, end=missing)[1]
    for rows, says in (((ROOT, SRV, missing), None), ((ROOT, SRV, unreadable), f"cannot read {env}"),
                       ((ROOT, missing), "unable to check")):
        problem = parse_files(_files(*good, ("path", env), *rows), [A, env], optional=[env])[1]
        assert problem is None if says is None else says in problem
    # Nothing said about a file, or about a folder above it, is no permission.
    for rows, paths in ((good, [A, "/srv/b.yaml"]), (good[1:], [A]), ([*good[:3], *good[4:]], [A]), (good[:4], [A]),
                        ([*good[:4], DONE], [A]), ([], [A])):
        assert "unable to check" in parse_files(_files(*rows), paths)[1]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs a POSIX shell")
def test_every_link_on_the_way_is_checked(tmp_path: Path) -> None:
    def look(name: str) -> str:
        return subprocess.run(["sh", "-c", files_command([f"{tmp_path}/{name}"])], capture_output=True, text=True).stdout

    for folder in ("a", "hop", "real"):
        (tmp_path / folder).mkdir()
    (tmp_path / "real/c.yaml").write_text("x")
    (tmp_path / "hop/l").symlink_to("../real/c.yaml")
    (tmp_path / "a/c.yaml").symlink_to(tmp_path / "hop/l")
    seen = look("a/c.yaml")
    assert all(f"\t{tmp_path}/{folder}\n" in seen for folder in ("a", "hop", "real"))
    assert seen.endswith(f"file\t{sha256(b'x').hexdigest()}\t{tmp_path}/real/c.yaml\n")
    # A folder's name can't add rows of its own.
    (tmp_path / "real/x\nfile\ty").mkdir()
    (tmp_path / "a/odd").symlink_to(tmp_path / "real/x\nfile\ty")
    (tmp_path / "a/loop").symlink_to("loop")
    assert look("a/odd").endswith(f"\nunreadable\t{tmp_path}/a\n")
    assert look("a/loop").endswith(f"\nunreadable\t{tmp_path}/a\n")
    assert look("a/none").endswith(f"\nmissing\t{tmp_path}/a\n")


class Compose:
    """A server where docker compose works, for SOURCE. `answers` replaces the answer to any command that
    holds its key, or raises it."""

    def __init__(self, **answers: CommandResult | Exception) -> None:
        self.answers = answers
        self.sums = {"/srv/llm/a.yaml": "ab" * 32, "/srv/llm/b.yaml": "cd" * 32}
        self.commands: list[str] = []

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        self.commands.append(command)
        for key, answer in self.answers.items():
            if f" {key}" in command:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        if "stat -c" in command:
            return CommandResult(0, files_output(self.sums), "")
        if command.endswith(" config | sha256sum"):
            return CommandResult(0, f"{'12' * 32}  -\n", "")
        if " --hash=" in command:
            return CommandResult(0, "web 18041aaa\n", "")
        if " ps " in command:
            return CommandResult(0, "llm-web-1\nllm-web-2\n0a1b2c3d4e5f_llm-web-1\n", "")
        return CommandResult(0, "", "")


def _host(server: Compose) -> ActionHost:
    return ActionHost(server, DockerAccess(DockerStatus.PLAIN, "docker", None), SudoState(None))


def _check(server: Compose) -> ComposeCheck:
    host = _host(server)
    found = asyncio.run(check(host, SOURCE, "llm-web-1", ("vllm-key",), Settings(_env_file=None)))
    # Never the resolved file, which holds secrets, and never a change.
    assert not any(" up " in command or (" run " in command and " --dry-run run " not in command)
                   for command in server.commands)
    assert all("--quiet" in command or "--hash=" in command or command.endswith(" config | sha256sum")
               for command in server.commands if " config " in command)
    return found


def test_check_of_a_good_file(client: TestClient) -> None:
    found = _check(Compose())
    assert (found.problem, found.others, found.unset) == (None, ("llm-web-2",), ())
    assert [file.path for file in found.files] == ["/srv/llm/a.yaml", "/srv/llm/b.yaml"]
    assert _check(Compose()).fingerprint == found.fingerprint
    edited = Compose()
    edited.sums["/srv/llm/b.yaml"] = "ef" * 32
    # What a service's env_file holds is only in the whole resolved file.
    resolved = Compose(**{"config | sha256sum": CommandResult(0, f"{'34' * 32}  -\n", "")})
    assert len({each.fingerprint for each in (found, _check(edited), _check(resolved))}) == 3
    nothing = Compose(**{"config | sha256sum": CommandResult(0, f"{sha256(b'').hexdigest()}  -\n", "")})
    assert "unable to read" in _check(nothing).problem


def test_settings_are_not_read_from_a_file_everyone_can_change() -> None:
    good = Compose(**{"--format json": CommandResult(0, '{"service": {}}', "")})
    assert asyncio.run(service_settings(_host(good), SOURCE)) == ('{"service": {}}', None)
    # Nothing that compose prints leaves the server unfiltered.
    assert all(" | awk -v svc=web " in command for command in good.commands if " config " in command)
    path = SOURCE.files[0]
    rows = _files(ME, ("path", path), ROOT, ("-", "666", *MINE[2:-1], path), ("file", "ab" * 32, path))
    open_file = Compose(**{'-c "$t"': CommandResult(0, rows, "")})
    text, problem = asyncio.run(service_settings(_host(open_file), SOURCE))
    assert text == "" and "Everyone on the server" in problem
    assert not any(" config " in command for command in open_file.commands)


def test_check_reports_unset_variables(client: TestClient) -> None:
    warned = 'time="2026-12-31T08:00:00Z" level=warning msg="The \\"HF_TOKEN\\" variable is not set. Defaulting to a blank string."\n'
    for stderr in (warned, warned.replace("\\", "")):
        found = _check(Compose(**{"config | sha256sum": CommandResult(0, f"{'12' * 32}  -\n", stderr),
                                  "compose --project-name=llm": CommandResult(0, "web 1\n", stderr)}))
        assert (found.problem, found.unset) == (None, ("HF_TOKEN",))


@pytest.mark.parametrize("command, result, problem", [
    ("compose version", CommandResult(1, "", "docker: 'compose' is not a docker command.\n"), "requires the compose plugin"),
    ("compose --project-name=llm", CommandResult(15, "", "yaml: line 4: vllm-key\n"), "yaml: line 4: "),
    ("--profile", CommandResult(1, "", "no such service: web\n"), "The service web is no longer in the compose file."),
    # Older compose replaces a changed network under every container that's on it.
    ("--dry-run", CommandResult(1, "", " DRY-RUN MODE -  Network llm_default  Removed\n"), "the network llm_default"),
])
def test_check_problems(client: TestClient, command: str, result: CommandResult, problem: str) -> None:
    found = _check(Compose(**{command: result}))
    assert problem in found.problem and found.fingerprint is None and "vllm-key" not in found.problem


def test_compose_args_are_quoted() -> None:
    source = replace(SOURCE, directory="/srv/my models", files=("/srv/x;y.yaml",), env_files=("/srv/.env.prod",))
    assert compose_args(source) == ("compose --project-name=llm '--project-directory=/srv/my models' "
                                    "'--file=/srv/x;y.yaml' --env-file=/srv/.env.prod")


@pytest.mark.parametrize("name, state", [("1a543db010cd_vllm-llama", "created"), ("vservx-check-0a1b2c3d4e5f", "running")])
def test_containers_of_a_redeploy_are_no_instances(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                   fake_vllm: FakeVLLM, name: str, state: str) -> None:
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    host.compose()
    passing = json.loads(host.inspect) | {"name": f"/{name}", "id": "c" * 64}
    passing["state"] = passing["state"] | {"Status": state}
    host.inspect += json.dumps(passing) + "\n"
    host.ps += json.dumps(json.loads(host.ps.splitlines()[0]) | {"Names": name, "State": state}) + "\n"
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    view = wait_for(lambda: api.get(f"{server}/watch").json(), lambda v: v["instances"] and v["instances"][0]["state"] == "ready")
    assert [each["name"] for each in view["instances"]] == ["vllm-llama"]
    assert [each["instance"] for each in api.get(f"{server}/snapshots").json()["entries"]] == ["vllm-llama"]


# --- The redeploy itself

COMPOSE = "compose --project-name=llm --project-directory=/srv/llm --file=/srv/llm/a.yaml --file=/srv/llm/b.yaml"


def test_up_command() -> None:
    # Output goes to a file, so a cut connection can't stop compose halfway.
    # /dev/null answers no if compose asks to recreate a volume.
    assert up_command(DockerAccess(DockerStatus.PLAIN, "docker", None), SOURCE, lines=20) == (
        f'f=$(mktemp) && {{ docker {COMPOSE} up -d --no-deps --force-recreate -- web </dev/null >"$f" 2>&1; s=$?; '
        'tail -n 20 "$f"; rm -f "$f"; exit $s; }')
    with_password = DockerAccess(DockerStatus.SUDO, "sudo -S -p '' docker", None)
    assert "</dev/null" not in up_command(with_password, SOURCE, lines=20)


def test_trial_command() -> None:
    assert trial_args(SOURCE, "vservx-check-0a1b") == (
        f"{COMPOSE} run --rm --no-deps -T --interactive=false --name vservx-check-0a1b --entrypoint true -- web")


def _redeploy(server: Compose, fingerprint: str | None = None, off: str | None = None) -> tuple[Outcome, list[str]]:
    """How it went, and which of the trial, its removal and `up` ran. `off` is why actions were turned off
    meanwhile."""
    async def turned_off() -> str | None:
        return off

    host = ActionHost(server, DockerAccess(DockerStatus.PLAIN, "docker", None), SudoState(None))
    settings = Settings(_env_file=None)
    container = replace(_container(), name="llm-web-1", id="4ab1")
    agreed = fingerprint or asyncio.run(check(host, SOURCE, "llm-web-1", (), settings)).fingerprint
    target = ActionTarget(container, InstanceState.READY, SOURCE, ("vllm-key",))
    outcome = asyncio.run(redeploy(host, SOURCE, target, agreed, settings, turned_off))
    return outcome, [word for command in server.commands for word in ("run", "rm", "up")
                     if f" {word} -" in command.split(" >")[0] and "--dry-run" not in command]


def test_redeploy_tries_a_container_first(client: TestClient) -> None:
    server = Compose()
    outcome, ran = _redeploy(server)
    assert outcome == Outcome(True) and ran == ["run", "rm", "up"]
    [trial] = [command.split(" --name ")[1].split()[0] for command in server.commands
               if " run " in command and "--dry-run" not in command]
    assert f"docker rm -f -v -- {trial}" in server.commands


def test_redeploy_of_changed_files_does_nothing(client: TestClient) -> None:
    outcome, ran = _redeploy(Compose(), fingerprint="0" * 64)
    assert not outcome.ok and "changed since you checked" in outcome.message and ran == []


def test_changes_during_the_trial_stop_the_redeploy(client: TestClient) -> None:
    class Edited(Compose):
        async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
            if " run --rm " in command and "--dry-run" not in command:
                self.sums["/srv/llm/a.yaml"] = "ef" * 32
            return await super().run(command, stdin, timeout)

    outcome, ran = _redeploy(Edited())
    assert "changed since you checked" in outcome.message and ran == ["run", "rm"]
    outcome, ran = _redeploy(Compose(), off="Actions are disabled for this server.")
    assert outcome == Outcome(False, "Actions are disabled for this server.") and ran == ["run", "rm"]


def test_compose_gets_no_for_an_answer(client: TestClient) -> None:
    server = Compose()
    _redeploy(server)
    asks = [command for command in server.commands if " run --rm " in command or " up -d " in command]
    # The trial's dry runs too: SSH leaves the input of a command open.
    assert len(asks) == 5 and all("</dev/null" in command for command in asks)


@pytest.mark.parametrize("failure, says", [
    (CommandResult(1, "", "no such device vllm-key\n"), "nothing was changed: no such device"),
    (CommandResult(-1, "", ""), "nothing was changed"),
    (OSError("gone"), "nothing was changed"),
    (TimeoutError(), "nothing was changed"),
])
def test_failed_trial_changes_nothing(client: TestClient, failure: CommandResult | Exception, says: str) -> None:
    outcome, ran = _redeploy(Compose(**{f"{COMPOSE} run": failure}))
    assert not outcome.ok and not outcome.unsettled and ran == ["run", "rm"]
    assert says in outcome.message and "vllm-key" not in outcome.message


@pytest.mark.parametrize("stderr", [
    'exec: "true": executable file not found in $PATH: unknown\n',
    "failed to set up container networking: Address already in use\n",
    f"Error response from daemon: container {'a' * 64} is not running\n",
])
def test_trial_failures_that_say_nothing_about_the_service(client: TestClient, stderr: str) -> None:
    outcome, ran = _redeploy(Compose(**{f"{COMPOSE} run": CommandResult(1, "", stderr)}))
    assert outcome.ok and ran == ["run", "rm", "up"]


def test_failed_up_says_whether_the_old_container_is_gone(client: TestClient) -> None:
    failed = CommandResult(1, "port is already allocated\n", "")
    outcome, _ = _redeploy(Compose(**{f"{COMPOSE} up": failed, "ps -aq": CommandResult(0, "4ab1\n", "")}))
    assert outcome == Outcome(False, "port is already allocated")
    outcome, _ = _redeploy(Compose(**{f"{COMPOSE} up": failed, "ps -aq": CommandResult(0, "", "")}))
    assert outcome.message == "port is already allocated\nThe old container no longer exists. Its settings are in Snapshots."
    # Compose goes on without the connection.
    outcome, _ = _redeploy(Compose(**{f"{COMPOSE} up": OSError("gone")}))
    assert outcome.unsettled and "may still finish" in outcome.message


def test_one_action_at_a_time_on_a_service(watching: None, api: TestClient, w: str, sshd: Sshd,
                                           fake_vllm: FakeVLLM) -> None:
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    host.compose()
    host.inspect += json.dumps(json.loads(host.inspect) | {"name": "/vllm-2", "id": "d" * 64}) + "\n"
    host.ps += json.dumps(json.loads(host.ps.splitlines()[0]) | {"Names": "vllm-2"}) + "\n"
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    api.patch(server, json={"allow_actions": True})
    wait_for(lambda: api.get(f"{server}/watch").json()["instances"], lambda found: len(found) == 2)
    agreed = api.get(f"{server}/instances/vllm-llama/redeploy").json()["fingerprint"]
    host.action_delay = 1.0
    assert api.post(f"{server}/instances/vllm-2/stop", json={"container_id": "d" * 64}).status_code == 202
    refused = api.post(f"{server}/instances/vllm-llama/redeploy",
                       json={"container_id": CONTAINER_ID, "fingerprint": agreed})
    assert refused.status_code == 409 and "Stop is already running on vllm-2" in refused.json()["detail"]
    # Only a redeploy reaches the service's other containers.
    assert api.post(f"{server}/instances/vllm-llama/stop", json={"container_id": CONTAINER_ID}).status_code == 202


def test_redeploy_through_the_api(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                  fake_vllm: FakeVLLM, member_headers) -> None:
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    host.compose()
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    api.patch(server, json={"allow_actions": True})
    path = f"{server}/instances/vllm-llama/redeploy"

    def view() -> dict:
        return api.get(f"{server}/watch").json()

    def send(fingerprint: str | None) -> int:
        [instance] = view()["instances"]
        return api.post(path, json={"container_id": instance["container_id"], "fingerprint": fingerprint}).status_code

    def result() -> dict:
        return wait_for(view, lambda v: v["latest_actions"] and v["latest_actions"][0]["result"] != "running")

    wait_for(view, lambda v: v["instances"] and v["instances"][0]["state"] == "ready")
    assert client.get(path, headers=member_headers(WorkspaceRole.VIEWER)).status_code == 403
    found = api.get(path).json()
    assert (found["problem"], found["service"], found["others"], found["unset"]) == (None, "web", [], [])
    assert found["files"][0] == {"path": "/srv/llm/a.yaml", "owner": "root", "writable_by": [],
                                 "changed_at": "2026-12-29T19:00:35Z"}

    # The files aren't the ones that were agreed to.
    host.files["/srv/llm/a.yaml"] = "ef" * 32
    refused = api.post(path, json={"container_id": view()["instances"][0]["container_id"],
                                   "fingerprint": found["fingerprint"]})
    assert refused.status_code == 409 and "changed since you checked" in refused.json()["detail"]
    assert send(None) == send("\u00e9") == 409
    assert host.deployed == [] and view()["latest_actions"] == []

    host.trial_error = "Error response from daemon: no such device\n"
    agreed = api.get(path).json()["fingerprint"]
    assert send(agreed) == 202
    failed = result()
    assert "nothing was changed: Error response from daemon: no such device" in failed["latest_actions"][0]["message"]
    assert failed["instances"][0]["state"] == "ready" and not any(" up " in args for args in host.deployed)

    host.trial_error = None
    assert send(agreed) == 202
    done = wait_for(view, lambda v: v["latest_actions"][0]["result"] == "ok")
    assert done["instances"][0]["container_id"] == "c" * 64
    assert sum(" up " in args for args in host.deployed) == 1

    host.up_error = "Error response from daemon: port is already allocated\n"
    assert send(agreed) == 202
    lost = wait_for(view, lambda v: v["latest_actions"][0]["result"] == "failed")
    assert lost["latest_actions"][0]["message"].endswith("Its settings are in Snapshots.")
