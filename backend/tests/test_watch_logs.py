import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from api.config import Settings
from api.enums import InstanceState, WatchState
from api.history.clean import RawLine
from api.history.memory import MemoryStore
from api.history.types import LogCursor, LogLines, Retention
from api.ssh.connect import Hop
from api.watch.logs import advance, journal_problem, new_lines, parse_docker_logs, parse_journal
from api.watch.server import ServerWatch, WatchConfig
from tests.helpers import CONTAINER_ID, DockerHost, FakeVLLM, RecordingStore, Sshd, docker_host, public_line

T0 = datetime(2026, 11, 21, 10, tzinfo=UTC)
T1 = T0 + timedelta(seconds=1)


def test_new_lines_skip_what_the_cursor_covers() -> None:
    lines = [RawLine(T0, "stdout", "a"), RawLine(T0, "stdout", "b"), RawLine(T1, "stdout", "c")]
    cursor = LogCursor(T0, 1)
    fresh = new_lines(lines, cursor)
    assert [line.text for line in fresh] == ["b", "c"]
    assert advance(cursor, fresh) == LogCursor(T1, 1)


def test_parse_docker_logs_merges_streams_by_time() -> None:
    lines = parse_docker_logs("2026-11-21T10:00:02.000000001Z b\n", "2026-11-21T10:00:01.5Z a\nsudo: noise\n")
    assert [(line.text, line.stream) for line in lines] == [("a", "stderr"), ("b", "stdout")]
    assert lines[0].at == datetime(2026, 11, 21, 10, 0, 1, 500000, tzinfo=UTC)


def test_parse_journal_reads_priority_and_cursor() -> None:
    entries = [
        {"__REALTIME_TIMESTAMP": "1763719200000000", "MESSAGE": "boom", "PRIORITY": "3", "__CURSOR": "s=1"},
        {"__REALTIME_TIMESTAMP": "1763719201000000", "MESSAGE": [104, 105], "PRIORITY": "6", "__CURSOR": "s=2"},
    ]
    lines, cursor = parse_journal("\n".join(json.dumps(entry) for entry in entries) + "\n")
    assert [line.text for line in lines] == ["boom", "hi"]
    assert [line.priority for line in lines] == [3, 6]
    assert lines[1].at == datetime.fromtimestamp(1763719201, UTC) and cursor == "s=2"


def test_journal_permission_hint() -> None:
    hint = journal_problem("Hint: You are currently not seeing messages from other users and the system.", "ubuntu")
    assert hint == "Unable to read system service logs: add ubuntu to the systemd-journal group"
    assert journal_problem("", "ubuntu") is None


# --- Reading logs in the watch


def _watch(host: Any, history: Any) -> ServerWatch:
    hop = Hop(name="gpu-7", host=host.host, port=host.port, username="ubuntu", password="ssh-pw",
              client_key=None, host_key=public_line(host.host_key))
    # Usage every 0.1 s; logs at the default 15 s, so anything sooner was read for another reason.
    settings = Settings(_env_file=None, usage_interval_seconds=0.1, discovery_interval_seconds=0.3,
                        ssh_connect_timeout=2.0)
    return ServerWatch(WatchConfig(server_id=1, server_uid="srv-1", hops=[hop], sudo_password="ssh-pw"), settings,
                       asyncio.Semaphore(8), {}, None, history)


async def _until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.05)


def _ready(watch: ServerWatch) -> bool:
    view = watch.view()
    return view.read_at is not None and [i.state for i in view.instances] == [InstanceState.READY]


def test_watch_keeps_last_lines_when_instance_crashes(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker: DockerHost = docker_host(fake_vllm, sudo_password="ssh-pw")
    docker.logs = ["2026-11-21T10:00:00.000000000Z INFO 11-21 10:00:00 [api_server.py:1] ready"]
    host = sshd(password="ssh-pw", commands=docker)
    store = RecordingStore()
    watch = _watch(host, store)

    def texts() -> list[str]:
        return [line.text for record in store.written if isinstance(record, LogLines) for line in record.lines]

    async def scenario() -> None:
        task = asyncio.create_task(watch.run())
        await _until(lambda: _ready(watch) and bool(texts()))
        docker.logs.append("2026-11-21T10:00:05.000000000Z ERROR 11-21 10:00:05 [engine.py:9] CUDA out of memory")
        docker.exit(CONTAINER_ID, 1)
        await _until(lambda: any("CUDA out of memory" in text for text in texts()))
        task.cancel()

    asyncio.run(scenario())
    # Each line stored once, the crash's last.
    assert [text.rsplit("] ", 1)[1] for text in texts()] == ["ready", "CUDA out of memory"]


def test_watch_reads_no_logs_without_store(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker: DockerHost = docker_host(fake_vllm, sudo_password="ssh-pw")
    host = sshd(password="ssh-pw", commands=docker)
    store = MemoryStore(timedelta(minutes=30), 0.1, Retention(7, 90, 365, 7, 30, 365, 365))
    watch = _watch(host, store)

    async def scenario() -> None:
        task = asyncio.create_task(watch.run())
        await _until(lambda: _ready(watch))
        await asyncio.sleep(0.5)
        task.cancel()

    asyncio.run(scenario())
    assert docker.log_reads == 0


def test_slow_log_read_keeps_the_server_watched(sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    docker: DockerHost = docker_host(fake_vllm, sudo_password="ssh-pw")
    docker.logs = ["2026-11-21T10:00:00.000000000Z INFO 11-21 10:00:00 [api_server.py:1] ready"]
    # Past the 2 s each command may take.
    docker.logs_delay = 2.5
    host = sshd(password="ssh-pw", commands=docker)
    watch = _watch(host, RecordingStore())

    async def scenario() -> list[WatchState]:
        task = asyncio.create_task(watch.run())
        await _until(lambda: docker.log_reads > 0)
        states = []
        for _ in range(10):
            await asyncio.sleep(0.3)
            states.append(watch.view().state)
        task.cancel()
        return states

    # Only the read fails: the server stays connected, and its instance keeps being read.
    assert set(asyncio.run(scenario())) == {WatchState.CONNECTED}
