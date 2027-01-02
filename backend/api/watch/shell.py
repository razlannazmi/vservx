"""Running commands on a server, and talking HTTP to its instances, over one SSH connection."""

import asyncio
import bisect
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import asyncssh

from api.watch.frameworks import HttpResponse

HTTP_TIMEOUT = 5.0
# Plenty for the metrics of a busy instance; anything longer is cut short.
MAX_BODY = 8 * 1024 * 1024
CANT_REACH_PORT = "vservx cannot reach vLLM's port: SSH port forwarding is off and curl is not installed"
# curl reached the port, and what it printed is all that arrived: the whole answer, a part of it, the time limit,
# no answer at all, or a connection that was reset.
CURL_ANSWERED = (0, 18, 28, 52, 56)
CURL_TIMED_OUT = 28
CURL_CANT_CONNECT = 7
# How much longer than curl's own limit its command may take.
CURL_GRACE = 5.0


@dataclass(frozen=True)
class CommandResult:
    # -1 when the command ended without one (a signal).
    exit_status: int
    stdout: str
    stderr: str


def answered(result: CommandResult) -> CommandResult:
    """The result, when the command ended by itself. The connection is taken as lost when it didn't."""
    if result.exit_status == -1:
        raise ConnectionError("The connection to the server was lost")
    return result


@dataclass(frozen=True)
class PostAnswer:
    """What arrived of a POST's answer, whole or not."""

    # 0 when not even the status line arrived.
    status: int
    body: str = field(repr=False)
    timed_out: bool
    # From sending the request until the answer ended or was given up on.
    seconds: float
    # The answer as received, and (bytes in so far, seconds) after each read. Empty through curl.
    raw: bytes = field(default=b"", repr=False)
    arrivals: tuple[tuple[int, float], ...] = ()

    def seconds_until(self, shown: Callable[[str], bool]) -> float | None:
        """When the body first satisfied `shown`; None when it never did, or when the times aren't known."""
        if not shown(self.body):
            return None
        first = bisect.bisect_left(self.arrivals, True,
                                   key=lambda arrival: shown(_response(self.raw[:arrival[0]], partly=True).body))
        return self.arrivals[first][1] if first < len(self.arrivals) else None


class CommandRunner(Protocol):
    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult: ...


class ServerShell(Protocol):
    """What watching a server needs: run a command there, and talk HTTP to a port on it. `timeout` is for a
    command that may take longer than the shell's own limit."""

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult: ...

    async def http_get(
        self, host: str, port: int, path: str, headers: Mapping[str, str] | None = None
    ) -> HttpResponse: ...

    async def http_post(self, host: str, port: int, path: str, headers: Mapping[str, str], body: str,
                        timeout: float) -> PostAnswer:
        """POST, and tell when the answer arrived. The connection is closed when this returns.

        - An answer that takes longer than `timeout`, or breaks off, is returned as far as it arrived.
        - Raises PortClosed, CantReachPort, or asyncssh.ConnectionLost when the server itself is gone.
        """
        ...

    async def alive(self) -> bool:
        """Whether the server itself still answers. A network that went silent leaves the connection open."""
        ...


class PortClosed(Exception):
    """Nothing is accepting connections on the instance's port."""


class CantReachPort(Exception):
    """vservx has no way to reach the port; str(exc) is the message for people."""


def url_host(host: str) -> str:
    """The host as a URL or a Host header writes it: an IPv6 literal (vLLM's --host ::1) in brackets, once."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _fields(head: bytes) -> dict[bytes, bytes]:
    """The header fields, by lowercase name."""
    fields = {}
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        fields[name.strip().lower()] = value.strip()
    return fields


def _chunked(fields: dict[bytes, bytes]) -> bool:
    # uvicorn with httptools chunks an answer that has no length, even to an HTTP/1.0 request.
    return b"chunked" in fields.get(b"transfer-encoding", b"").lower()


def _dechunk(body: bytes) -> tuple[bytes, bool]:
    """A chunked body's content as far as it's in, and whether its last (zero-size) chunk is."""
    content = bytearray()
    at = 0
    while (line_end := body.find(b"\r\n", at)) != -1:
        size_text = body[at:line_end].split(b";", 1)[0].strip()
        try:
            size = int(size_text, 16)
        except ValueError:
            break
        if size == 0:
            return bytes(content), True
        start = line_end + 2
        content += body[start:start + size]
        if len(body) < start + size + 2:
            break
        at = start + size + 2
    return bytes(content), False


class _AnswerProgress:
    """Whether the whole answer is in yet, asked again after every read: the headers, then all of a
    Content-Length body or every chunk. Without either, the answer ends only when the connection
    closes. Each call looks only at what's new since the last, so an answer that arrives in many
    reads costs about as much as one that arrives in a single read."""

    def __init__(self) -> None:
        # How far the end of the headers has been looked for.
        self._searched = 0
        self._body_start: int | None = None
        self._chunked = False
        self._length: int | None = None
        # Where the next chunk's size line starts.
        self._next_chunk = 0

    def complete(self, raw: bytearray) -> bool:
        if self._body_start is None:
            # The blank line can straddle two reads, so look again from just before the last search ended.
            head_end = raw.find(b"\r\n\r\n", max(0, self._searched - 3))
            self._searched = len(raw)
            if head_end == -1:
                return False
            fields = _fields(bytes(raw[:head_end]))
            self._body_start = self._next_chunk = head_end + 4
            self._chunked = _chunked(fields)
            length = fields.get(b"content-length", b"")
            self._length = int(length) if length.isdigit() else None
        if self._chunked:
            return self._last_chunk_in(raw)
        return self._length is not None and len(raw) - self._body_start >= self._length

    def _last_chunk_in(self, raw: bytearray) -> bool:
        """Step over every chunk that's wholly in; True once the last (zero-size) one is reached."""
        while (line_end := raw.find(b"\r\n", self._next_chunk)) != -1:
            try:
                size = int(raw[self._next_chunk:line_end].split(b";", 1)[0].strip(), 16)
            except ValueError:
                return False
            if size == 0:
                return True
            chunk_end = line_end + 2 + size + 2
            if len(raw) < chunk_end:
                return False
            self._next_chunk = chunk_end
        return False


def _response(raw: bytes, partly: bool = False) -> HttpResponse:
    """The answer, with status 0 until its status line is in. A chunked body whose last chunk never came counts as
    empty, unless `partly` asks for what did arrive."""
    head, _, body = raw.partition(b"\r\n\r\n")
    parts = head.split(b"\r\n", 1)[0].split() if b"\r\n" in raw else []
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    if _chunked(_fields(head)):
        body, whole = _dechunk(body)
        if not whole and not partly:
            body = b""
    return HttpResponse(status, body.decode("utf-8", "replace"))


def _request(method: str, host: str, port: int, path: str, headers: Mapping[str, str]) -> bytes:
    lines = [f"{method} {path} HTTP/1.0", f"Host: {url_host(host)}:{port}", *(f"{k}: {v}" for k, v in headers.items())]
    return "\r\n".join([*lines, "", ""]).encode()


async def _read_answer(reader: asyncio.StreamReader, received: bytearray, arrived: Callable[[], None]) -> bool:
    """Read the answer into `received`, calling `arrived` after every read. True once all of it is in, False when
    the connection closed first.

    - The answer ends after Content-Length bytes, after its last chunk, or when the connection closes.
    - Some servers (or what's between them and sshd) keep it open after a complete answer, so this doesn't
      wait for the close once the answer says it's all in.
    """
    progress = _AnswerProgress()
    while len(received) < MAX_BODY:
        chunk = await reader.read(65536)
        if not chunk:
            return False
        received += chunk
        arrived()
        if progress.complete(received):
            break
    return True


async def exchange(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int, path: str,
    headers: Mapping[str, str], received: bytearray,
) -> HttpResponse:
    """Send a GET over an open connection and read the answer into `received` (so a caller that
    times out can say what arrived). Closes the writer."""
    try:
        writer.write(_request("GET", host, port, path, headers))
        await _read_answer(reader, received, lambda: None)
    finally:
        writer.close()
    return _response(bytes(received))


# Opens a connection to the instance's port.
Connect = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def timed_post(connect: Connect, host: str, port: int, path: str, headers: Mapping[str, str], body: str,
                     timeout: float, lost: Callable[[], bool] = lambda: False) -> PostAnswer:
    """POST over a connection of its own, noting when each piece of the answer arrives.

    - `timeout` covers connecting too.
    - `lost` says whether the server itself is gone, which looks the same as a port that hangs up.
    """
    content = body.encode()
    request = _request("POST", host, port, path, {**headers, "Content-Length": str(len(content))}) + content
    received = bytearray()
    arrivals: list[tuple[int, float]] = []
    started = time.monotonic()

    async def post() -> bool:
        nonlocal started
        reader, writer = await connect()
        try:
            started = time.monotonic()
            writer.write(request)
            return await _read_answer(reader, received,
                                      lambda: arrivals.append((len(received), time.monotonic() - started)))
        except OSError:
            # The port hung up without a goodbye.
            return False
        finally:
            writer.close()

    timed_out = False
    try:
        if not await asyncio.wait_for(post(), timeout) and lost():
            raise asyncssh.ConnectionLost("The SSH connection was lost")
    except TimeoutError:
        timed_out = True
    seconds = time.monotonic() - started
    raw = bytes(received)
    answer = _response(raw, partly=True)
    return PostAnswer(answer.status, answer.body, timed_out, seconds, raw, tuple(arrivals))


def timeout_message(host: str, port: int, path: str, received: bytearray) -> str:
    """Whether an answer arrived tells "never answered" from "answered, but never ended"."""
    first = bytes(received).split(b"\r\n", 1)[0].decode("latin-1")
    arrived = f"{len(received)} bytes arrived, starting {first!r}" if received else "nothing arrived"
    return f"GET {path} on {host}:{port} did not end within {HTTP_TIMEOUT:g} s; {arrived}"


class Shell:
    def __init__(self, connection: asyncssh.SSHClientConnection, timeout: float) -> None:
        self._connection = connection
        self._timeout = timeout
        # Port forwarding is tried first; False once sshd refused it (AllowTcpForwarding no).
        self._forwarding = True

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        # errors: output that isn't UTF-8 (curl's can end inside a character) would end the whole connection.
        completed = await asyncio.wait_for(
            self._connection.run(command, input=stdin, check=False, errors="replace"), timeout or self._timeout)
        return CommandResult(
            exit_status=completed.exit_status if completed.exit_status is not None else -1,
            stdout=str(completed.stdout or ""),
            stderr=str(completed.stderr or ""),
        )

    async def http_get(self, host: str, port: int, path: str, headers: Mapping[str, str] | None = None) -> HttpResponse:
        """GET from the server's point of view, so the instance's port never needs exposing."""
        headers = dict(headers or {})
        if self._forwarding:
            received = bytearray()
            try:
                return await asyncio.wait_for(self._forwarded_get(host, port, path, headers, received), HTTP_TIMEOUT)
            except asyncssh.ChannelOpenError as exc:
                if exc.code != asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED:
                    raise PortClosed(exc.reason) from None
                self._forwarding = False
            except TimeoutError:
                raise TimeoutError(timeout_message(host, port, path, received)) from None
        return await self._curl_get(host, port, path, headers)

    async def _forwarded_get(
        self, host: str, port: int, path: str, headers: dict[str, str], received: bytearray
    ) -> HttpResponse:
        reader, writer = await self._connection.open_connection(host, port)
        return await exchange(reader, writer, host, port, path, headers, received)

    async def _curl_get(self, host: str, port: int, path: str, headers: dict[str, str]) -> HttpResponse:
        # -g: no URL globbing, which takes an IPv6 host's [brackets] for a range.
        command = ["curl", "-g", "-sS", "--max-time", f"{HTTP_TIMEOUT:g}", "-o", "-", "-w", "\\n%{http_code}"]
        # Headers (an API key) go on stdin, never on the command line where `ps` would show them.
        if headers:
            command += ["-H", "@-"]
        command.append(f"http://{url_host(host)}:{port}{path}")
        stdin = "".join(f"{k}: {v}\n" for k, v in headers.items()) if headers else None
        result = await self.run(" ".join(map(shlex.quote, command)), stdin)
        if result.exit_status == 0:
            body, _, status = result.stdout.rpartition("\n")
            return HttpResponse(int(status) if status.isdigit() else 0, body)
        if result.exit_status == 127:
            raise CantReachPort(CANT_REACH_PORT)
        if result.exit_status == CURL_TIMED_OUT:
            raise TimeoutError(f"No answer from {host}:{port} within {HTTP_TIMEOUT:g} seconds")
        raise PortClosed(result.stderr.strip())

    async def http_post(self, host: str, port: int, path: str, headers: Mapping[str, str], body: str,
                        timeout: float) -> PostAnswer:
        if self._forwarding:
            try:
                return await timed_post(lambda: self._connection.open_connection(host, port), host, port, path,
                                        headers, body, timeout, self._connection.is_closed)
            except asyncssh.ChannelOpenError as exc:
                if self._connection.is_closed():
                    raise asyncssh.ConnectionLost("The SSH connection was lost") from None
                if exc.code != asyncssh.OPEN_ADMINISTRATIVELY_PROHIBITED:
                    raise PortClosed(exc.reason) from None
                self._forwarding = False
        return await self._curl_post(host, port, path, headers, body, timeout)

    async def alive(self) -> bool:
        try:
            await self.run("true")
        except asyncssh.ChannelOpenError:
            # sshd answered, and won't run another command at the same time.
            pass
        except (asyncssh.Error, OSError):
            return False
        return not self._connection.is_closed()

    async def _curl_post(self, host: str, port: int, path: str, headers: Mapping[str, str], body: str,
                         timeout: float) -> PostAnswer:
        # -N: print each piece as it arrives, so what's there at the time limit isn't lost.
        # The headers (an API key) go on stdin, never on the command line where `ps` would show them.
        command = ["curl", "-g", "-sS", "-N", "--max-time", f"{timeout:.3f}", "-o", "-", "-w", "\\n%{http_code}",
                   "-H", "@-", "--data-raw", body, f"http://{url_host(host)}:{port}{path}"]
        started = time.monotonic()
        result = await self.run(" ".join(map(shlex.quote, command)), "".join(f"{k}: {v}\n" for k, v in headers.items()),
                                timeout + CURL_GRACE)
        seconds = time.monotonic() - started
        if result.exit_status == 127:
            raise CantReachPort(CANT_REACH_PORT)
        if result.exit_status == -1:
            # Ended without an exit status, as every command does when the connection closes under it.
            raise asyncssh.ConnectionLost("The SSH connection was lost")
        if result.exit_status == CURL_CANT_CONNECT:
            raise PortClosed(result.stderr.strip())
        if result.exit_status not in CURL_ANSWERED:
            # An old curl without one of these options, for example.
            raise CantReachPort(f"curl failed to send the request: {result.stderr.strip() or result.exit_status}")
        answer, _, status = result.stdout.rpartition("\n")
        return PostAnswer(int(status) if status.isdigit() else 0, answer, result.exit_status == CURL_TIMED_OUT, seconds)
