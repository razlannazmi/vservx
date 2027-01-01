"""Testing an instance: one tiny request, and what its answer says about the model."""

import asyncio
import json
import re
import shlex
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import asyncssh
import pytest
from fastapi.testclient import TestClient

from api.db.base import utcnow
from api.enums import InstanceTestKind, WorkspaceRole
from api.schemas.instance_test import InstanceTestRead
from api.watch.answering import ask, why_no_answer
from api.watch.frameworks import Answer
from api.watch.local import LocalShell
from api.watch.shell import CantReachPort, CommandResult, PortClosed, PostAnswer, Shell
from api.watch.usage import UsagePoint
from api.watch.vllm import VLLM
from tests.helpers import (
    CONTAINER_ID,
    MODEL,
    VLLM_API_KEY,
    DockerHost,
    FakeSSHD,
    FakeVLLM,
    Sshd,
    docker_host,
    wait_for,
    watched_server,
)

# --- Sending a request from the server's side, and timing its answer

HEADERS = {"Authorization": f"Bearer {VLLM_API_KEY}", "Content-Type": "application/json"}
CHAT = "/v1/chat/completions"


def _post(vllm: FakeVLLM, timeout: float = 5.0) -> PostAnswer:
    return asyncio.run(LocalShell(2).http_post("127.0.0.1", vllm.port, CHAT, HEADERS, "{}", timeout))


def test_post_times_the_answer(fake_vllm: FakeVLLM) -> None:
    fake_vllm.first_after = 0.3
    answer = _post(fake_vllm)
    assert (answer.status, answer.timed_out) == (200, False) and "[DONE]" in answer.body
    first = answer.seconds_until(lambda body: '"O"' in body)
    assert first is not None and 0.3 <= first <= answer.seconds
    assert answer.seconds_until(lambda body: "never" in body) is None


def test_post_keeps_what_arrived(fake_vllm: FakeVLLM) -> None:
    fake_vllm.then = "stalls"
    answer = _post(fake_vllm, timeout=0.5)
    assert answer.timed_out and answer.status == 200 and '"O"' in answer.body
    fake_vllm.then = "breaks"
    answer = _post(fake_vllm)
    assert not answer.timed_out and '"O"' in answer.body and "[DONE]" not in answer.body


def test_post_to_a_closed_port(closed_port: int) -> None:
    with pytest.raises(PortClosed):
        asyncio.run(LocalShell(2).http_post("127.0.0.1", closed_port, CHAT, HEADERS, "{}", 10.0))


async def _connected(server: FakeSSHD) -> asyncssh.SSHClientConnection:
    return await asyncssh.connect(server.host, server.port, username="u", password="ssh-pw", known_hosts=None,
                                  config=None, client_keys=None, agent_path=None)


def test_post_over_ssh_tells_a_closed_port_from_a_lost_server(sshd: Sshd, fake_vllm: FakeVLLM,
                                                              closed_port: int) -> None:
    server = sshd(password="ssh-pw")
    fake_vllm.first_after = 5.0

    async def post(shell: Shell, port: int) -> PostAnswer:
        return await shell.http_post("127.0.0.1", port, CHAT, HEADERS, "{}", 3.0)

    async def main() -> None:
        async with await _connected(server) as connection:
            shell = Shell(connection, 2)
            with pytest.raises(PortClosed):
                await post(shell, closed_port)
            assert await shell.alive()
            running = asyncio.create_task(post(shell, fake_vllm.port))
            while not fake_vllm.posts:
                await asyncio.sleep(0.02)
            await asyncio.to_thread(server.stop)
            with pytest.raises(asyncssh.ConnectionLost):
                await running
            with pytest.raises(asyncssh.ConnectionLost):
                await post(shell, fake_vllm.port)
            assert not await shell.alive()

    asyncio.run(main())


def test_a_silent_server_isnt_alive(sshd: Sshd) -> None:
    # The connection stays open, and nothing comes back.
    async def silent(command: str, stdin: str) -> tuple[str, str, int]:
        await asyncio.sleep(1.0)
        return "", "", 0

    server = sshd(password="ssh-pw", commands=silent)

    async def main() -> None:
        async with await _connected(server) as connection:
            assert not await Shell(connection, 0.3).alive()

    asyncio.run(main())


class CurlShell(Shell):
    """A Shell whose server allows no forwarding. Every command answers `result`."""

    def __init__(self, result: CommandResult) -> None:
        super().__init__(None, 2)  # type: ignore[arg-type]
        self._forwarding = False
        self.result = result
        self.command, self.stdin, self.timeout = "", "", 0.0

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        self.command, self.stdin, self.timeout = command, stdin or "", timeout or 0.0
        return self.result


@pytest.mark.parametrize(("result", "status", "body", "timed_out"), [
    (CommandResult(0, "data: x\n\n\n200", ""), 200, "data: x\n\n", False),
    (CommandResult(28, "data: x\n\n\n200", "timed out"), 200, "data: x\n\n", True),
    (CommandResult(18, "data: x\n\n\n200", "closed"), 200, "data: x\n\n", False),
    (CommandResult(52, "\n000", "Empty reply"), 0, "", False),
])
def test_post_through_curl(result: CommandResult, status: int, body: str, timed_out: bool) -> None:
    shell = CurlShell(result)
    sent = json.dumps({"model": "it's a model"})
    answer = asyncio.run(shell.http_post("127.0.0.1", 8000, CHAT, HEADERS, sent, 30.0))
    assert (answer.status, answer.body, answer.timed_out, answer.arrivals) == (status, body, timed_out, ())
    assert VLLM_API_KEY not in shell.command and VLLM_API_KEY in shell.stdin
    assert sent in shlex.split(shell.command)
    # The command may take as long as curl's own limit, and a little more.
    assert shell.timeout > 30.0


def test_post_through_curl_that_cant_connect() -> None:
    # -1: the SSH connection closed under it. 2: a curl too old for an option. Neither says the port is closed.
    for exit_status, error in ((7, PortClosed), (127, CantReachPort), (2, CantReachPort), (-1, asyncssh.ConnectionLost)):
        with pytest.raises(error):
            asyncio.run(CurlShell(CommandResult(exit_status, "\n000", "x")).http_post("h", 1, CHAT, {}, "{}", 1.0))


def test_a_character_cut_in_half_doesnt_end_the_connection(sshd: Sshd) -> None:
    # What curl prints at its time limit can end anywhere.
    server = sshd(password="ssh-pw", commands=lambda command, stdin: ("O\udce2\udc82\n200", "", 28))

    async def main() -> None:
        async with await _connected(server) as connection:
            shell = Shell(connection, 2)
            shell._forwarding = False
            answer = await shell.http_post("127.0.0.1", 8000, CHAT, HEADERS, "{}", 1.0)
            assert (answer.status, answer.body, answer.timed_out) == (200, "O\ufffd", True)
            assert not connection.is_closed()

    asyncio.run(main())


# --- What vLLM is asked, and reading its answers


def test_what_is_asked() -> None:
    chat, completion, embedding = VLLM().questions("org/M", 16)
    assert (chat.path, completion.path, embedding.path) == (
        "/v1/chat/completions", "/v1/completions", "/v1/embeddings")
    assert chat.body == {"model": "org/M", "max_tokens": 16, "temperature": 0, "stream": True,
                         "messages": [{"role": "user", "content": "vservx test: reply with the word OK."}]}
    assert completion.body == {"model": "org/M", "max_tokens": 16, "temperature": 0, "stream": True,
                               "prompt": "vservx test: the capital of France is"}
    assert embedding.body == {"model": "org/M", "input": "vservx test: reply with the word OK."}
    assert "model" not in VLLM().questions(None, 16)[0].body


def _delta(finish: str | None = None, **delta: str | None) -> str:
    return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]}) + "\n\n"


DONE = "data: [DONE]\n\n"


@pytest.mark.parametrize(("body", "answer"), [
    (_delta(role="assistant", content=""), Answer()),
    (_delta(content="O") + _delta("stop", content="K") + DONE, Answer("OK", finished=True)),
    (_delta("stop", content="") + DONE, Answer(finished=True)),
    # Both names of the thinking field, with content null; text wins once there is any.
    (_delta(reasoning_content="Hm", content=None), Answer("Hm", thinking=True)),
    (_delta(reasoning="Hm", content=None) + _delta(content="OK"), Answer("OK")),
    # Cut in the middle of a line.
    (_delta(content="O") + 'data: {"choices": [{"del', Answer("O")),
    (_delta(content="O") + 'data: {"error": {"message": "engine died"}}\n\n' + DONE,
     Answer("O", finished=True, error="engine died")),
    ('data: {"error": {"code": 500}}\n\n' + DONE, Answer(finished=True, error="vLLM did not give a reason.", code=500)),
])
def test_reads_a_chat_answer(body: str, answer: Answer) -> None:
    assert VLLM().read_answer(InstanceTestKind.CHAT, 200, body) == answer


@pytest.mark.parametrize(("status", "body", "refused", "error"), [
    (400, '{"object": "error", "message": "no chat template"}', True, "no chat template"),
    (404, '{"error": {"message": "The model `x` does not exist."}}', True, "The model `x` does not exist."),
    (501, '{"detail": "Not here"}', True, "Not here"),
    (500, '{"error": {"message": "The model does not support Chat Completions API"}}', True,
     "The model does not support Chat Completions API"),
    (401, '{"error": "Unauthorized"}', False, "Unauthorized"),
    (500, "", False, "vLLM did not give a reason."),
    (502, "<html>\n<h1>Bad Gateway</h1></html>", False, "vLLM did not give a reason."),
])
def test_reads_vllms_refusals_and_errors(status: int, body: str, refused: bool, error: str) -> None:
    assert VLLM().read_answer(InstanceTestKind.CHAT, status, body) == Answer(refused=refused, error=error)


# --- What an answer says about the model


def _ask(vllm: FakeVLLM, usage: Callable[[], list[UsagePoint]] = list, timeout: float = 5.0,
         key: str | None = VLLM_API_KEY, port: int | None = None) -> InstanceTestRead:
    return asyncio.run(ask(LocalShell(2), "127.0.0.1", port or vllm.port, VLLM(), MODEL, key, usage, timeout, 16))


class StubShell(CurlShell):
    """Answers the questions in order with `answers`, each after its own `seconds`."""

    def __init__(self, *answers: PostAnswer | Exception, alive: bool = True) -> None:
        super().__init__(CommandResult(0, "", ""))
        self._answers = list(answers)
        self._alive = alive

    async def http_post(self, *_: object) -> PostAnswer:
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        await asyncio.sleep(answer.seconds)
        return answer

    async def alive(self) -> bool:
        return self._alive


def _ask_stub(shell: StubShell, usage: Callable[[], list[UsagePoint]] = list) -> InstanceTestRead:
    return asyncio.run(ask(shell, "h", 8000, VLLM(), MODEL, None, usage, 0.4, 16))


def _point(tokens: float | None, running: float = 1.0, waiting: float = 0.0) -> UsagePoint:
    return UsagePoint(at=utcnow(), running=running, waiting=waiting, kv_cache_percent=None, tokens_in_per_s=tokens,
                      tokens_out_per_s=tokens, ttft_seconds=None)


def test_a_chat_model_works(fake_vllm: FakeVLLM) -> None:
    fake_vllm.first_after = 0.2
    read = _ask(fake_vllm)
    assert (read.result, read.kind, read.text, read.message) == ("working", "chat", "OK", None)
    assert read.first_token_seconds is not None and read.seconds is not None
    assert 0.2 <= read.first_token_seconds <= read.seconds
    [(_, headers, _)] = fake_vllm.posts
    assert re.fullmatch(r"vservx-test-[0-9a-f]{8}", headers["X-Request-Id"])


def test_falls_back_to_what_the_model_takes(fake_vllm: FakeVLLM) -> None:
    fake_vllm.takes = "completion"
    read = _ask(fake_vllm)
    assert (read.result, read.kind, read.text) == ("working", "completion", " Paris")
    assert read.message == "The model does not support Chat Completions API"
    assert len({headers["X-Request-Id"] for _, headers, _ in fake_vllm.posts}) == 1
    fake_vllm.takes = "embedding"
    read = _ask(fake_vllm)
    assert (read.result, read.kind, read.first_token_seconds, read.message) == ("working", "embedding", None, None)


def test_what_says_nothing_about_the_model(fake_vllm: FakeVLLM) -> None:
    read = _ask(fake_vllm, key=None)
    assert (read.result, read.problem) == ("not_tested", "HTTP 401 Unauthorized")
    assert read.message == "vLLM requires an API key that is not known to vservx."
    fake_vllm.takes = "nothing"
    read = _ask(fake_vllm)
    assert (read.result, read.kind, read.problem) == ("not_tested", None, "HTTP 400 Bad Request")
    assert read.message is not None and "The model does not support Chat Completions API" in read.message


def test_errors_mean_not_working(fake_vllm: FakeVLLM, closed_port: int) -> None:
    fake_vllm.then = "errors"
    read = _ask(fake_vllm)
    assert (read.result, read.problem, read.message) == ("not_working", "error during the answer", "engine died")
    fake_vllm.then = "breaks"
    read = _ask(fake_vllm)
    assert (read.result, read.problem, read.message) == (
        "not_working", "connection dropped",
        "vLLM accepted the test, then closed the connection before the answer was complete.")
    read = _ask(fake_vllm, port=closed_port)
    assert (read.result, read.problem, read.message) == (
        "not_working", "port closed",
        f"Port {closed_port} does not accept connections. The model did not receive the test.")


@pytest.mark.parametrize(("status", "body", "problem", "message"), [
    (503, '{"error": {"message": "Too busy"}}', "HTTP 503 Service Unavailable", "Too busy"),
    (429, "", "HTTP 429 Too Many Requests", "vLLM did not give a reason."),
    (599, "", "HTTP 599", "vLLM did not give a reason."),
    (200, 'data: {"error": {"message": "engine died", "code": 500}}\n\n',
     "error 500 Internal Server Error during the answer", "engine died"),
    (0, "", "connection dropped",
     "vLLM closed the connection without answering. The model may not have received the test."),
])
def test_says_which_error(status: int, body: str, problem: str, message: str) -> None:
    read = _ask_stub(StubShell(PostAnswer(status, body, timed_out=False, seconds=0.0)))
    assert (read.result, read.problem, read.message) == ("not_working", problem, message)


def test_no_answer_is_slow_busy_or_stuck(fake_vllm: FakeVLLM) -> None:
    fake_vllm.then = "stalls"
    read = _ask(fake_vllm, timeout=0.5)
    assert (read.result, read.text) == ("slow", "O") and read.first_token_seconds is not None
    fake_vllm.first_after = 5.0
    read = _ask(fake_vllm, usage=lambda: [_point(0.0), _point(40.0, running=8, waiting=3)], timeout=0.5)
    assert (read.result, read.running, read.waiting) == ("busy", 8, 3)
    # The first reading also covers time before the test, so it proves nothing.
    assert why_no_answer([_point(40.0), _point(0.0)]) == "stuck"
    assert why_no_answer([_point(40.0)]) == why_no_answer([]) == "no_answer"
    assert why_no_answer([_point(None), _point(None)]) == "no_answer"


REFUSAL = PostAnswer(400, '{"message": "no chat template"}', timed_out=False, seconds=0.0)
SILENCE = PostAnswer(0, "", timed_out=True, seconds=0.0)


def test_no_answer_says_whether_vllm_got_the_test() -> None:
    # vLLM sends its status as soon as it accepts a chat message or a completion, before the first token.
    accepted = _ask_stub(StubShell(PostAnswer(200, "", timed_out=True, seconds=0.0)))
    assert (accepted.result, accepted.message) == (
        "no_answer", "vLLM accepted the test, but the model did not answer.")
    unconfirmed = _ask_stub(StubShell(SILENCE))
    assert (unconfirmed.result, unconfirmed.message) == (
        "no_answer", "vLLM did not confirm receipt of the test. The model may not have received it.")
    # An embedding's status comes only with its answer, so nothing can be said.
    embedding = _ask_stub(StubShell(REFUSAL, REFUSAL, SILENCE))
    assert (embedding.result, embedding.message) == ("no_answer", None)


@pytest.mark.parametrize("shell", [
    StubShell(SILENCE, alive=False),
    StubShell(PostAnswer(200, _delta(content="O"), timed_out=True, seconds=0.0), alive=False),
    StubShell(asyncssh.ConnectionLost("gone")),
])
def test_a_dropped_connection_isnt_the_models_fault(shell: StubShell) -> None:
    read = _ask_stub(shell)
    assert (read.result, read.problem, read.message) == (
        "not_tested", "connection dropped",
        "vservx lost its connection to the server. It is not known whether the model received the test.")


def test_no_answer_counts_from_the_start_of_the_test() -> None:
    read = _ask_stub(StubShell(replace(REFUSAL, seconds=0.3), SILENCE))
    assert read.result == "no_answer" and read.seconds is not None and read.seconds >= 0.3


def test_shown_text_holds_no_part_of_a_secret(fake_vllm: FakeVLLM) -> None:
    # The key crosses character 200: cut before it's masked, its first five characters would be left.
    fake_vllm.text = "x" * 195 + VLLM_API_KEY
    read = _ask(fake_vllm)
    assert len(read.text) == 200 and "vllm-" not in read.text


# --- Through the API

View = Callable[[], dict]


def _ready_instance(api: TestClient, w: str, sshd: Sshd,
                    fake_vllm: FakeVLLM) -> tuple[FakeSSHD, DockerHost, str, View]:
    """A watched server with vllm-llama ready, and actions off: the server, what answers for it, the instance's
    path, and a function that reads the watch."""
    host = docker_host(fake_vllm, sudo_password="ssh-pw")
    server = sshd(password="ssh-pw", commands=host)
    path = f"{w}/servers/{watched_server(api, w, server)}"

    def view() -> dict:
        return api.get(f"{path}/watch").json()

    wait_for(view, lambda v: v["instances"] and v["instances"][0]["state"] == "ready")
    return server, host, f"{path}/instances/vllm-llama", view


def test_any_member_can_test(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                             fake_vllm: FakeVLLM, member_headers, outsider_headers: dict[str, str]) -> None:
    _, _, path, _ = _ready_instance(api, w, sshd, fake_vllm)
    # Not operators only: the path isn't taken for an action's. Actions are disabled for this server.
    answer = client.post(f"{path}/test", headers=member_headers(WorkspaceRole.VIEWER))
    assert answer.status_code == 200, answer.text
    assert (answer.json()["result"], answer.json()["text"]) == ("working", "OK")
    assert VLLM_API_KEY not in answer.text
    assert client.post(f"{path}/test", headers=outsider_headers).status_code == 404
    assert api.post(path.replace("vllm-llama", "nginx") + "/test").status_code == 404


def test_presses_at_the_same_time_share_one_test(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                 fake_vllm: FakeVLLM) -> None:
    _, _, path, _ = _ready_instance(api, w, sshd, fake_vllm)
    fake_vllm.first_after = 0.5
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda _: api.post(f"{path}/test").json(), range(2))
    assert first == second and len(fake_vllm.posts) == 1
    fake_vllm.first_after = 0.0
    assert api.post(f"{path}/test").status_code == 200 and len(fake_vllm.posts) == 2


def test_only_a_ready_instance_is_tested(watching: None, api: TestClient, w: str, sshd: Sshd,
                                         fake_vllm: FakeVLLM) -> None:
    _, host, path, view = _ready_instance(api, w, sshd, fake_vllm)
    host.exit(CONTAINER_ID, 1)
    wait_for(view, lambda v: v["instances"][0]["state"] == "crashed")
    refused = api.post(f"{path}/test")
    assert (refused.status_code, refused.json()["detail"]) == (
        409, "Only a ready instance can be tested. This instance is crashed.")
    assert fake_vllm.posts == []


def test_losing_the_server_says_nothing_about_the_model(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                        fake_vllm: FakeVLLM) -> None:
    server, _, path, view = _ready_instance(api, w, sshd, fake_vllm)
    fake_vllm.first_after = 5.0
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(api.post, f"{path}/test")
        wait_for(lambda: fake_vllm.posts, bool)
        server.stop()
        read = running.result().json()
    assert (read["result"], read["problem"]) == ("not_tested", "connection dropped")
    wait_for(view, lambda v: v["state"] == "unreachable")
    refused = api.post(f"{path}/test")
    assert (refused.status_code, refused.json()["detail"]) == (409, "vservx is not connected to this server.")
