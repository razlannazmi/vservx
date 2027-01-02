"""Shared test constants, helpers and fakes. Fixtures live in conftest.py."""

import asyncio
import contextlib
import inspect
import json
import select
import shlex
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath
from typing import Any

import asyncssh
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.enums import StoreState
from api.history.memory import MemoryStore
from api.history.types import (
    AppLogPage,
    AppLogQuery,
    AuditPage,
    AuditQuery,
    GpuHistory,
    LogPage,
    LogQuery,
    Record,
    Retention,
    ResumePoint,
    SeriesRef,
    Span,
    StateChange,
    StoreStatus,
    UsageSeries,
)

ADMIN = {"email": "admin@example.com", "password": "admin-password"}
USER_PASSWORD = "user-password"

# Type of the `db` fixture: runs fn(session) against the test database and returns its result.
Db = Callable[[Callable[[AsyncSession], Awaitable[Any]]], Any]


def login_headers(client: TestClient, email: str, password: str) -> dict[str, str]:
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def make_key(passphrase: str | None = None, algorithm: str = "ssh-ed25519") -> tuple[str, asyncssh.SSHKey]:
    """A fresh key: the private key text a user would paste, and the key itself."""
    key = asyncssh.generate_private_key(algorithm)
    return key.export_private_key("openssh", passphrase).decode(), key


def public_line(key: asyncssh.SSHKey) -> str:
    return key.export_public_key().decode().strip()


def create_saved_key(
    client: TestClient, base: str, name: str = "lab-key", passphrase: str | None = None
) -> tuple[int, asyncssh.SSHKey]:
    """Save a fresh key through the API into the workspace at base ("/api/workspaces/<id>").
    The client must carry an operator's headers."""
    text, key = make_key(passphrase)
    body = {"name": name, "private_key": text, "passphrase": passphrase}
    response = client.post(f"{base}/ssh-keys", json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"], key


# --- An in-process SSH server. It runs on its own event loop thread so it outlives the event
# loop of each asyncio.run() or TestClient request that connects to it.

# (command, stdin) -> (stdout, stderr, exit status)
# An answer, or one that arrives later (a slow command), as (stdout, stderr, exit status).
Commands = Callable[[str, str], tuple[str, str, int] | Awaitable[tuple[str, str, int]]]


class BackgroundLoop:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=30)

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join()


class _Server(asyncssh.SSHServer):
    def __init__(self, fake: "FakeSSHD") -> None:
        self._fake = fake

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._fake.connections.append(conn)

    def begin_auth(self, username: str) -> bool:
        return True  # always require authentication

    def password_auth_supported(self) -> bool:
        return self._fake.password is not None

    def validate_password(self, username: str, password: str) -> bool:
        self._fake.auth_attempts.append("password")
        return password == self._fake.password

    def public_key_auth_supported(self) -> bool:
        return self._fake.client_key is not None

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        self._fake.auth_attempts.append("publickey")
        return self._fake.client_key is not None and key.public_data == self._fake.client_key.public_data

    def connection_requested(self, dest_host: str, dest_port: int, orig_host: str, orig_port: int) -> bool:
        return True  # lets it act as a jump host


class FakeSSHD:
    """Accepts the given password and/or client key and answers any command with its hostname,
    or with `commands` when given. Port forwards go straight through, like a jump host's."""

    def __init__(
        self,
        loop: BackgroundLoop,
        *,
        password: str | None = None,
        client_key: asyncssh.SSHKey | None = None,
        hostname: str = "fake-host",
        commands: Commands | None = None,
    ) -> None:
        self.password = password
        self.client_key = client_key
        self.hostname = hostname
        self.commands = commands
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.auth_attempts: list[str] = []
        self.connections: list[asyncssh.SSHServerConnection] = []
        self.host = "127.0.0.1"
        self._loop = loop

        async def start() -> asyncssh.SSHAcceptor:
            return await asyncssh.create_server(
                lambda: _Server(self), self.host, 0, server_host_keys=[self.host_key], process_factory=self._handle,
                # "\udce2" in an answer goes out as the byte 0xe2, for output that isn't UTF-8.
                errors="surrogateescape",
            )

        self._acceptor = loop.run(start())
        self.port: int = self._acceptor.get_port()

    async def _handle(self, process: asyncssh.SSHServerProcess) -> None:
        if self.commands is None:
            process.stdout.write(f"{self.hostname}\n")
            process.exit(0)
            return
        command = process.command or ""
        # Only these commands are given anything on stdin; waiting for EOF on others would hang.
        stdin = await process.stdin.read() if "sudo -S" in command or "-H @-" in command else ""
        answer = self.commands(command, stdin)
        stdout, stderr, status = await answer if inspect.isawaitable(answer) else answer
        process.stdout.write(stdout)
        process.stderr.write(stderr)
        process.exit(status)

    def stop(self) -> None:
        """Stop listening and drop every open connection, like a server going off the network."""

        async def stop() -> None:
            self._acceptor.close()
            for connection in self.connections:
                connection.close()

        self._loop.run(stop())

    def close(self) -> None:
        async def stop() -> None:
            self._acceptor.close()
            # wait_closed waits for open connections too, such as a watcher's that outlives the test.
            for connection in self.connections:
                connection.close()
            await self._acceptor.wait_closed()

        self._loop.run(stop())


# Type of the `sshd` fixture: starts a FakeSSHD with the given keyword arguments.
Sshd = Callable[..., FakeSSHD]


# --- What a GPU server answers, as vservx sees it: `docker ps`, `docker inspect` in
# INSPECT_FORMAT's shape, `nvidia-smi`, and vLLM's /metrics.

_PS = [
    {"ID": "a1", "Names": "vllm-llama", "Image": "vllm/vllm-openai:v0.11.0", "State": "running",
     "Command": '"vllm serve meta-llama/Llama-3.1-8B-Instruct --port 8001 --max-model-len 32768"',
     "Status": "Up 3 days"},
    {"ID": "b2", "Names": "vllm-custom", "Image": "registry.local/llm:2026.10", "State": "running",
     "Command": '"python3 -m vllm.entrypoints.openai.api_server --model Qwen/Qwen2.5-7B-Instruct"',
     "Status": "Up 6 hours"},
    {"ID": "c3", "Names": "nginx", "Image": "nginx:1.27", "State": "running",
     "Command": "\"/docker-entrypoint.sh nginx -g 'daemon off;'\"", "Status": "Up 3 days"},
]
PS_OUTPUT = "\n".join(json.dumps(line) for line in _PS) + "\n"


def _state(status: str = "running", exit_code: int = 0, oom_killed: bool = False,
           started_at: str = "2026-10-29T08:00:00.123456789Z") -> dict:
    return {"Status": status, "Running": status == "running", "Paused": status == "paused",
            "Restarting": status == "restarting", "OOMKilled": oom_killed, "Dead": status == "dead",
            "Pid": 4242, "ExitCode": exit_code, "Error": "",
            "StartedAt": started_at, "FinishedAt": "0001-01-01T00:00:00Z"}


# The HostConfig fields INSPECT_FORMAT sends under "host", as Docker reports a plain `docker run`.
DEFAULT_HOST = {
    "port_bindings": {"8001/tcp": [{"HostIp": "", "HostPort": "18001"}]},
    "ipc_mode": "private", "pid_mode": "", "shm_size": 67108864,
    "restart_policy": {"Name": "no", "MaximumRetryCount": 0}, "runtime": "runc",
    "ulimits": None, "devices": None, "privileged": False, "cap_add": None, "cap_drop": None,
}

_LLAMA_ARGS = ["serve", "meta-llama/Llama-3.1-8B-Instruct", "--port", "8001", "--max-model-len", "32768"]


# The vllm-llama container's ID in inspect_line.
CONTAINER_ID = "4ab1e07c9d10" + "0" * 52


# What docker compose writes on a container, as INSPECT_FORMAT sends it.
COMPOSE_LABELS = {"project": "llm", "service": "web", "working_dir": "/srv/llm", "environment_file": "", "oneoff": "False",
                  "config_files": "/srv/llm/a.yaml,/srv/llm/b.yaml"}


def inspect_line(**fields: object) -> str:
    """One line of `docker inspect --format INSPECT_FORMAT`; fields override the vllm-llama defaults."""
    line = {
        "id": CONTAINER_ID, "created": "2026-11-07T14:32:00.500000123Z", "image_id": "sha256:" + "b" * 64,
        "name": "/vllm-llama", "image": "vllm/vllm-openai:v0.11.0", "path": "vllm",
        "args": _LLAMA_ARGS, "entrypoint": ["vllm"], "cmd": _LLAMA_ARGS,
        "state": _state(), "restart_count": 0, "network_mode": "bridge",
        "ports": {"8001/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18001"}]},
        "networks": {"bridge": {"IPAddress": "172.17.0.2", "Gateway": "172.17.0.1"}},
        "device_requests": [{"Driver": "", "Count": 0, "DeviceIDs": ["0", "1"], "Capabilities": [["gpu"]]}],
        "host": DEFAULT_HOST, "mounts": [], "user": "", "workdir": "",
        "compose": {"project": "", "working_dir": "", "config_files": ""},
        "env": [None],
    }
    return json.dumps(line | fields)


def image_line(**fields: object) -> str:
    """One line of `docker inspect --type image --format IMAGE_FORMAT`."""
    line = {"id": "sha256:" + "b" * 64, "entrypoint": ["vllm"], "cmd": None, "user": "", "workdir": "", "env": [None]}
    return json.dumps(line | fields)


INSPECT_OUTPUT = "\n".join([
    inspect_line(),
    inspect_line(
        name="/vllm-custom", image="registry.local/llm:2026.10", path="python3",
        args=["-m", "vllm.entrypoints.openai.api_server", "--model", "Qwen/Qwen2.5-7B-Instruct"],
        ports={}, networks={"bridge": {"IPAddress": "172.17.0.3"}}, device_requests=None,
        env=["VLLM_API_KEY=custom-key", "HF_TOKEN=hf_secret", None],
    ),
]) + "\n"

NVIDIA_SMI_OUTPUT = (
    "0, GPU-aaa, NVIDIA H100 80GB HBM3, 94, 74100, 81559, 71\n"
    "1, GPU-bbb, NVIDIA H100 80GB HBM3, 0, 0, 81559, [N/A]\n"
)


# gpu_memory.MEMORY_COMMAND's answer on the same server.
GPU_MEMORY_OUTPUT = "0, GPU-aaa, H100, 7459, 81559, Disabled\n1, GPU-bbb, H100, 81559, 81559, Disabled\n"


def metrics_text(prompt_tokens: float = 5000, generation_tokens: float = 1200) -> str:
    """/metrics of a recent vLLM with two engines (data parallel), in Prometheus text format."""
    labels = 'engine="{}",model_name="meta-llama/Llama-3.1-8B-Instruct"'
    return "\n".join([
        "# HELP vllm:num_requests_running Number of requests in model execution batches.",
        "# TYPE vllm:num_requests_running gauge",
        f"vllm:num_requests_running{{{labels.format(0)}}} 7.0",
        f"vllm:num_requests_running{{{labels.format(1)}}} 5.0",
        "# TYPE vllm:num_requests_waiting gauge",
        f"vllm:num_requests_waiting{{{labels.format(0)}}} 3.0",
        "# TYPE vllm:kv_cache_usage_perc gauge",
        f"vllm:kv_cache_usage_perc{{{labels.format(0)}}} 0.5",
        f"vllm:kv_cache_usage_perc{{{labels.format(1)}}} 0.7",
        "# TYPE vllm:prompt_tokens_total counter",
        f"vllm:prompt_tokens_total{{{labels.format(0)}}} {prompt_tokens}",
        f"vllm:prompt_tokens_created{{{labels.format(0)}}} 1.7617e+09",
        "# TYPE vllm:generation_tokens_total counter",
        f"vllm:generation_tokens_total{{{labels.format(0)}}} {generation_tokens}",
        "# TYPE vllm:time_to_first_token_seconds histogram",
        f'vllm:time_to_first_token_seconds_bucket{{{labels.format(0)},le="0.1"}} 5.0',
        f'vllm:time_to_first_token_seconds_bucket{{{labels.format(0)},le="+Inf"}} 20.0',
        f"vllm:time_to_first_token_seconds_count{{{labels.format(0)}}} 20.0",
        f"vllm:time_to_first_token_seconds_sum{{{labels.format(0)}}} 8.0",
        "",
    ])


METRICS_V011 = metrics_text()

# vLLM v0.10 and older: KV cache usage as gpu_cache_usage_perc, and no time-to-first-token metric.
METRICS_OLD = "\n".join([
    'vllm:num_requests_running{model_name="m"} 1.0',
    'vllm:num_requests_waiting{model_name="m"} 0.0',
    'vllm:gpu_cache_usage_perc{model_name="m"} 0.25',
    'vllm:prompt_tokens_total{model_name="m"} 10.0',
    'vllm:generation_tokens_total{model_name="m"} 20.0',
    "",
])


# --- A GPU server for watching tests: Docker behind sudo, nvidia-smi, and vLLM's HTTP endpoints.

VLLM_API_KEY = "vllm-key"
MODEL = "meta-llama/Llama-3.1-8B-Instruct"

# Each path that takes a POST: the kind of request, and vLLM's name for it in a refusal.
POST_KINDS = {
    "/v1/chat/completions": ("chat", "Chat Completions API"),
    "/v1/completions": ("completion", "Completions API"),
    "/v1/embeddings": ("embedding", "Embeddings API"),
}


class FakeVLLM:
    """vLLM's endpoints on 127.0.0.1. /v1/models needs the API key, as with `--api-key`, and the
    token counters grow by 100 on every read of /metrics. Like the servers seen in the field, it
    keeps the connection open after a complete answer until the client hangs up.

    Requests are answered as these say:
    - `healthy`: False makes /health answer 503.
    - `takes`: the kind of request the model takes: chat, completion, embedding or nothing.
    - `text`: the first text of a chat answer, sent `first_after` seconds after the answer began.
    - `then`: what follows the first text: it ends, stalls (until the client hangs up), breaks (the
      connection closes) or errors (an error inside the stream).
    """

    def __init__(self) -> None:
        self.version = "0.11.0"
        self.healthy = True
        self.takes = "chat"
        self.text = "O"
        self.first_after = 0.0
        self.then = "ends"
        # The path, headers and body of every POST, oldest first.
        self.posts: list[tuple[str, dict[str, str], dict]] = []
        self._prompt_tokens = 5000
        self._generation_tokens = 1200
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                status, body = fake._answer(self.path, self.headers.get("Authorization"))
                encoded = body.encode()
                self.send_response(status)
                if self.path == "/metrics":
                    # As uvicorn with httptools answers when the app gives no length: chunked, even to HTTP/1.0.
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    half = len(encoded) // 2
                    for part in (encoded[:half], encoded[half:], b""):
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                else:
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                self.wfile.flush()
                self.rfile.read(1)  # returns once the client closes its end

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.posts.append((self.path, dict(self.headers.items()), body))
                kind, api = POST_KINDS[self.path]
                # The client may hang up at any moment.
                with contextlib.suppress(ConnectionError):
                    if self.headers.get("Authorization") != f"Bearer {VLLM_API_KEY}":
                        self._whole(401, {"error": "Unauthorized"})
                    elif kind != fake.takes:
                        self._whole(400, {"object": "error", "message": f"The model does not support {api}",
                                          "code": 400})
                    elif kind == "embedding":
                        self._whole(200, {"data": [{"embedding": [0.1, 0.2]}]})
                    else:
                        self._stream(kind)

            def _whole(self, status: int, answer: dict) -> None:
                encoded = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                self.rfile.read(1)

            def _stream(self, kind: str) -> None:
                def choice(text: str, finish: str | None = None, **delta: str) -> dict:
                    written = {"delta": {**delta, "content": text}} if kind == "chat" else {"text": text}
                    return {"choices": [written | {"index": 0, "finish_reason": finish}]}

                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if kind == "chat":
                    self._event(choice("", role="assistant"))
                if select.select([self.connection], [], [], fake.first_after)[0]:
                    return  # the client hung up
                first, second = (fake.text, "K") if kind == "chat" else (" Par", "is")
                self._event(choice(first))
                if fake.then == "breaks":
                    return
                if fake.then == "ends":
                    self._event(choice(second, "stop"))
                elif fake.then == "errors":
                    self._event({"error": {"message": "engine died"}})
                if fake.then != "stalls":
                    self._event("[DONE]")
                    self.wfile.write(b"0\r\n\r\n")
                self.rfile.read(1)

            def _event(self, data: dict | str) -> None:
                line = f"data: {data if isinstance(data, str) else json.dumps(data)}\n\n".encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _answer(self, path: str, authorization: str | None) -> tuple[int, str]:
        with self._lock:
            if path == "/health":
                return 200 if self.healthy else 503, ""
            if path == "/version":
                return 200, json.dumps({"version": self.version})
            if path == "/v1/models":
                if authorization != f"Bearer {VLLM_API_KEY}":
                    return 401, json.dumps({"error": "Unauthorized"})
                return 200, json.dumps({"object": "list", "data": [{"id": MODEL, "max_model_len": 32768}]})
            if path == "/metrics":
                self._prompt_tokens += 100
                self._generation_tokens += 100
                return 200, metrics_text(self._prompt_tokens, self._generation_tokens)
            return 404, ""

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# The server body tests create servers with; tests that connect replace host and port.
SERVER_BODY = {"name": "gpu-7", "host": "127.0.0.1", "port": 22, "username": "ubuntu",
               "auth_type": "password", "password": "ssh-pw"}


def wait_for(get: Callable[[], Any], predicate: Callable[[Any], bool], timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        if predicate(value := get()):
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out; last value: {value}")


def watched_server(api: TestClient, w: str, host: FakeSSHD) -> int:
    """A server on `host`, tested so its host key is recorded and the watcher wakes for it."""
    server_id = api.post(f"{w}/servers", json=SERVER_BODY | {"host": host.host, "port": host.port}).json()["id"]
    assert api.post(f"{w}/servers/{server_id}/test").json()["ok"]
    return server_id


async def _later(seconds: float, answer: tuple[str, str, int]) -> tuple[str, str, int]:
    await asyncio.sleep(seconds)
    return answer


def files_output(sums: dict[str, str], missing: str = "/srv/llm/.env") -> str:
    """What the script that checks compose files prints: these files, all root's, by SHA-256."""
    rows = [("user", "1000")]
    for path in (missing, *sums):
        folders = [str(folder) for folder in reversed(PurePosixPath(path).parents)]
        rows += [("path", path), *(("-", "755", "0", "root", "root", "1798570835", folder) for folder in folders)]
        rows += ([("missing", folders[-1])] if path == missing else
                 [("-", "644", "0", "root", "root", "1798570835", path), ("file", sums[path], path)])
    return "".join("\t".join(row) + "\n" for row in rows)


def listening(*ports: int) -> str:
    """/proc/net/tcp with these ports open on every address."""
    return "  sl  local_address rem_address   st\n" + "".join(
        f"   {i}: 00000000:{port:04X} 00000000:0000 0A 0:0\n" for i, port in enumerate(ports))


class DockerHost:
    """Answers like a GPU server where docker needs sudo with a password: one vLLM container on
    the host network (its port is `vllm`'s, so port forwards reach it), plus nginx. Tests change
    `ps` and `inspect` as they go; `ps` set to None makes `docker ps` fail."""

    def __init__(self, vllm: FakeVLLM, sudo_password: str) -> None:
        self._vllm = vllm
        self._sudo_password = sudo_password
        self.ps: str | None = "\n".join(json.dumps(row) for row in [
            {"Names": "vllm-llama", "Image": "vllm/vllm-openai:v0.11.0", "State": "running",
             "Command": f'"vllm serve {MODEL} --port {vllm.port}"'},
            {"Names": "nginx", "Image": "nginx:1.27", "State": "running", "Command": '"nginx -g daemon off;"'},
        ]) + "\n"
        self.inspect = self._inspect_line()
        # `docker inspect --type image` fails this many more times; and how often it was asked.
        self.image_failures = 0
        self.image_inspects = 0
        # What `docker logs` prints (whole lines, timestamps first), whatever its --since; how often it was
        # asked, with which arguments last, and how many seconds it takes to answer.
        self.logs: list[str] = []
        self.log_reads = 0
        self.log_args = ""
        self.logs_delay = 0.0
        # The arguments of every start, stop, restart and kill; what they fail with, if they do; and how many
        # seconds each takes to answer.
        self.acted: list[str] = []
        self.action_error: str | None = None
        self.action_delay = 0.0
        # The compose files by SHA-256; the arguments of every trial container and `up`; and what each of those
        # fails with, if it does. A failed `up` leaves the old container removed.
        self.files = {"/srv/llm/a.yaml": "ab" * 32, "/srv/llm/b.yaml": "cd" * 32}
        self.deployed: list[str] = []
        self.trial_error: str | None = None
        self.up_error: str | None = None
        # For the checks before a start:
        # - /proc/net/tcp, where vLLM's own port listens
        # - each GPU's free and total memory, how long that takes to answer, and who uses it
        # - the compose file's settings, as compose.SETTINGS_FILTER prints them
        # - what `tar tv` prints for a path in the container; anything else isn't there
        self.listeners = listening(vllm.port)
        self.gpu_memory = GPU_MEMORY_OUTPUT
        self.memory_delay = 0.0
        self.gpu_processes = f"GPU-aaa\t74100\t0::/system.slice/docker-{CONTAINER_ID}.scope|\n"
        self.settings = ""
        self.cached: dict[str, str] = {}

    def _inspect_line(self, **fields: object) -> str:
        args = ["serve", MODEL, "--port", str(self._vllm.port)]
        return inspect_line(**({
            "args": args, "cmd": args, "network_mode": "host", "ports": {}, "networks": {"host": {}},
            "device_requests": [{"Count": 0, "DeviceIDs": ["0"], "Capabilities": [["gpu"]]}],
            "env": [f"VLLM_API_KEY={VLLM_API_KEY}", "HF_TOKEN=hf_secret", None],
        } | fields)) + "\n"

    def relaunch(self, container_id: str, *extra_args: str) -> None:
        """The container recreated with a new ID and these extra arguments."""
        args = ["serve", MODEL, "--port", str(self._vllm.port), *extra_args]
        self.inspect = self._inspect_line(id=container_id, args=args, cmd=args)

    def compose(self, container_id: str = CONTAINER_ID) -> None:
        """The container as docker compose starts it."""
        self.inspect = self._inspect_line(id=container_id, compose=COMPOSE_LABELS)

    def exit(self, container_id: str, code: int) -> None:
        """The container stopped with this exit code, without being restarted."""
        self.inspect = self._inspect_line(id=container_id, state=_state("exited", exit_code=code))

    def pause(self) -> None:
        """`docker pause`: it keeps its port and its memory."""
        self.inspect = self._inspect_line(state=_state("paused"))

    def never_ran(self) -> None:
        """The container failed before its program started, so it has no start time."""
        self.inspect = self._inspect_line(state=_state("exited", exit_code=1, started_at="0001-01-01T00:00:00Z"))

    def restarted(self, count: int, started_at: str) -> None:
        """Docker started the container again by itself, for the `count`th time."""
        self.inspect = self._inspect_line(restart_count=count, state=_state(started_at=started_at))

    def _act(self, args: str) -> tuple[str, str, int]:
        self.acted.append(args)
        if self.action_error is not None:
            return "", self.action_error, 1
        if args.split()[0] in ("stop", "kill"):
            # vLLM that didn't end in time: Docker killed it.
            self.exit(CONTAINER_ID, 137)
        return f"{CONTAINER_ID}\n", "", 0

    def _compose(self, args: str) -> tuple[str, str, int]:
        if " config --format json " in args:
            return self.settings, "", 0
        if " --dry-run " in args:
            return "", "interactive run is not supported in dry-run mode\n", 1
        if " run " in args:
            self.deployed.append(args)
            return "", self.trial_error or "", 1 if self.trial_error else 0
        if " up " in args:
            self.deployed.append(args)
            if self.up_error is not None:
                self.ps = self.inspect = ""
                return self.up_error, "", 1
            self.compose("c" * 64)
        if args.endswith(" config | sha256sum"):
            return f"{'12' * 32}  -\n", "", 0
        return ("web 18041aaa\n" if " --hash=" in args else ""), "", 0

    def __call__(self, command: str, stdin: str) -> tuple[str, str, int] | Awaitable[tuple[str, str, int]]:
        if command == "hostname":
            return "gpu-7\n", "", 0
        if "stat -c" in command:
            return files_output(self.files), "", 0
        command = command.removeprefix("f=$(mktemp) && { ")
        if command.startswith("docker "):
            return "", "permission denied while trying to connect to the Docker daemon socket\n", 1
        if command.startswith("sudo -n "):
            return "", "sudo: a password is required\n", 1
        if command.startswith("sudo -S "):
            if stdin != self._sudo_password + "\n":
                return "", "Sorry, try again.\nsudo: 1 incorrect password attempt\n", 1
            args = command.split(" docker ", 1)[1]
            if args.startswith("ps "):
                if self.ps is None:
                    return "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\n", 1
                if "--filter" in args:
                    return ("vllm-llama\n" if self.ps else ""), "", 0
                return self.ps, "", 0
            if args.startswith("compose "):
                return self._compose(args)
            if args.startswith("cp "):
                path = shlex.split(args)[1].partition(":")[2]
                missing = f"Error response from daemon: Could not find the file {path} in container {CONTAINER_ID}\n"
                return (self.cached[path], "", 0) if path in self.cached else ("", missing, 2)
            if args.startswith("diff "):
                return "", "", 0
            if args.startswith("rm "):
                return "", "", 0
            if args.startswith("inspect --type image "):
                self.image_inspects += 1
                if self.image_failures > 0:
                    self.image_failures -= 1
                    return "", "Error response from daemon: context deadline exceeded\n", 1
                return image_line() + "\n", "", 0
            if args.startswith("inspect "):
                return self.inspect, "", 0
            if args.startswith("logs "):
                self.log_reads += 1
                self.log_args = args
                printed = "".join(line + "\n" for line in self.logs), "", 0
                return _later(self.logs_delay, printed) if self.logs_delay else printed
            if args.split()[0] in ("start", "stop", "restart", "kill"):
                answer = self._act(args)
                return _later(self.action_delay, answer) if self.action_delay else answer
        if command.startswith("cat /proc/net/tcp "):
            return self.listeners, "", 0
        if command.startswith("nvidia-smi --query-gpu=index,uuid,name,memory.free"):
            return _later(self.memory_delay, (self.gpu_memory, "", 0))
        if command.startswith("nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory"):
            return self.gpu_processes, "", 0
        if command.startswith("nvidia-smi "):
            return NVIDIA_SMI_OUTPUT, "", 0
        return "", f"bash: {command.split()[0]}: command not found\n", 127


def docker_host(vllm: FakeVLLM, *, sudo_password: str) -> DockerHost:
    return DockerHost(vllm, sudo_password)


# Reads a server's watch.
View = Callable[[], dict]


def ready_instance(api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> tuple[DockerHost, str, View]:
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


# --- A server running vLLM as systemd services.


def show_block(name: str, exec_start: str, *, active: str = "active", sub: str = "running", load: str = "loaded",
               env: str = "", control_group: str | None = None) -> str:
    """One unit's `systemctl show` block, as the env filter passes it on."""
    group = f"/system.slice/{name}" if control_group is None else control_group
    return "\n".join([
        f"Id={name}", f"LoadState={load}", f"ActiveState={active}", f"SubState={sub}", "Result=success",
        "ExecMainStatus=0", "ExecMainStartTimestamp=Thu 2026-11-12 08:00:00 UTC", "ExecMainExitTimestamp=",
        "NRestarts=0",
        f"ExecStart={{ path={exec_start.split()[0]} ; argv[]={exec_start} ; ignore_errors=no ; start_time=[n/a] ;"
        " stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }",
        f"Environment={env}", f"ControlGroup={group}", "",
    ])


def _not_found(name: str) -> str:
    return "\n".join([f"Id={name}", "LoadState=not-found", "ActiveState=inactive", "SubState=dead",
                      "Result=success", "ExecStart=", "Environment=", "ControlGroup=", ""])


class SystemdHost:
    """Answers like a server running vLLM as systemd services. `units` and `files` are what
    list-units and list-unit-files print, `show` the blocks `systemctl show` gives (a unit not in it
    is not-found), `cat` each unit's text (a short default for one not in it) and `procs` each control group's "PID argv" lines.
    `error` makes the system list fail; the user scope answers from `user_units` and `user_show`,
    or fails with `user_error`. Starts with one vLLM service, vllm-llama.service, on `vllm`'s port."""

    def __init__(self, vllm: FakeVLLM) -> None:
        self._port = vllm.port
        self.units = "vllm-llama.service loaded active running vLLM\n"
        self.files = "vllm-llama.service enabled enabled\n"
        self.show = show_block("vllm-llama.service", f"/opt/venv/bin/vllm serve {MODEL} --port {vllm.port}",
                               env=f"VLLM_API_KEY={VLLM_API_KEY} CUDA_VISIBLE_DEVICES=0")
        self.cat: dict[str, str] = {}
        self.procs: dict[str, str] = {}
        self.error: str | None = None
        self.user_units = ""
        self.user_show = ""
        self.user_error: str | None = None
        self.compute_apps = ""
        self.docker_missing = True
        # Every unit name `systemctl show` was asked for.
        self.shown: list[str] = []
        # `show` stops after this many blocks, as when systemctl dies partway.
        self.show_cut: int | None = None
        # Every start, stop, restart, kill and daemon-reload, as given; and whether the unit file is newer than
        # what systemd loaded.
        self.acted: list[str] = []
        self.needs_reload = False
        # What `show` holds once something is killed.
        self.killed: str | None = None

    def _systemctl(self, command: str) -> tuple[str, str, int]:
        words = shlex.split(command.removeprefix("TZ=UTC LC_ALL=C ").split(" | ", 1)[0])
        user = words[1] == "--user"
        if user and self.user_error is not None:
            return "", self.user_error, 1
        verb = words[2 if user else 1]
        if verb == "list-units":
            if not user and self.error is not None:
                return "", self.error, 1
            return self.user_units if user else self.units + self.files, "", 0
        if verb == "show":
            blocks = {block.split("\n", 1)[0].removeprefix("Id="): block
                      for block in (self.user_show if user else self.show).split("\n\n") if block.strip()}
            names = words[words.index("--") + 1:]
            self.shown += names
            shown = [blocks.get(name, _not_found(name)).rstrip("\n") + "\n" for name in names]
            return "\n".join(shown[:self.show_cut]), "", 0
        if verb == "cat":
            return self.cat.get(words[-1], f"# /etc/systemd/system/{words[-1]}\n[Service]\nExecStart=/bin/true\n"), "", 0
        return "", f"Unknown command verb {verb}.\n", 1

    def __call__(self, command: str, stdin: str) -> tuple[str, str, int]:
        if command == "hostname":
            return "gpu-7\n", "", 0
        if " --no-ask-password " in command:
            self.acted.append(command)
            if " kill " in command and self.killed is not None:
                self.show = self.killed
            return "", "", 0
        reload = f"NeedDaemonReload={'yes' if self.needs_reload else 'no'}\n"
        if " show -p NeedDaemonReload " in command:
            return reload, "", 0
        if "printf 'Home=" in command:
            return f"{self.show}\nUser=llm\nEnvironmentFiles=\n{reload}Home=/home/llm\n", "", 0
        if command.startswith("LC_ALL=C "):
            return "", f"{command.split()[1]}: cannot access: No such file or directory\n", 1
        if command.startswith("cat /proc/net/tcp "):
            return listening(self._port), "", 0
        if command.startswith("nvidia-smi --query-gpu=index,uuid,name,memory.free"):
            return GPU_MEMORY_OUTPUT, "", 0
        if command.startswith("nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory"):
            return "GPU-aaa\t74100\t0::/system.slice/vllm-llama.service|\n", "", 0
        if command.startswith(("systemctl ", "TZ=UTC LC_ALL=C systemctl ")):
            return self._systemctl(command)
        if command.startswith("cg="):
            group = shlex.split(command.split(";", 1)[0])[0].removeprefix("cg=")
            return self.procs.get(group, ""), "", 0
        if command.startswith("docker ") and not self.docker_missing:
            return "", "", 0
        if command.startswith("nvidia-smi --query-compute-apps"):
            return self.compute_apps, "", 0
        if command.startswith("nvidia-smi "):
            return NVIDIA_SMI_OUTPUT, "", 0
        return "", f"bash: {command.split()[0]}: command not found\n", 127


# --- A history store for tests.


class RecordingStore(MemoryStore):
    """A persistent-looking store that keeps what it's given.

    - `written`, `forgotten` and `forgotten_request_lines` hold every write and forget, in order.
    - `queries` holds every span or query passed to a read.
    - Reads of events, logs, audit and app logs answer empty instead of raising.
    - `resume` returns `resume_point`, which tests can set.
    """

    persistent = True

    def __init__(self, resume_point: ResumePoint | None = None) -> None:
        settings = Settings(_env_file=None)
        super().__init__(timedelta(minutes=settings.history_minutes), settings.usage_interval_seconds,
                         Retention.from_settings(settings))
        self.resume_point = resume_point or ResumePoint(None, {}, {})
        self.written: list[Record] = []
        self.forgotten: list[str] = []
        self.forgotten_request_lines: list[str] = []
        self.queries: list[object] = []

    def status(self) -> StoreStatus:
        return replace(super().status(), persistent=True, state=StoreState.OK)

    def write(self, record: Record) -> None:
        self.written.append(record)
        super().write(record)

    def forget_server(self, server_uid: str) -> None:
        self.forgotten.append(server_uid)
        super().forget_server(server_uid)

    def forget_request_lines(self, server_uid: str) -> None:
        self.forgotten_request_lines.append(server_uid)

    async def usage(self, series: SeriesRef, span: Span, max_points: int) -> UsageSeries:
        self.queries.append(span)
        return await super().usage(series, span, max_points)

    async def gpus(self, server_uid: str, span: Span, max_points: int) -> GpuHistory:
        self.queries.append(span)
        return await super().gpus(server_uid, span, max_points)

    async def events(self, server_uid: str, span: Span, series: SeriesRef | None) -> list[StateChange]:
        self.queries.append(span)
        return []

    async def logs(self, series: SeriesRef, query: LogQuery) -> LogPage:
        self.queries.append(query)
        return LogPage([], None)

    async def audit(self, query: AuditQuery) -> AuditPage:
        self.queries.append(query)
        return AuditPage([], None)

    async def app_logs(self, query: AppLogQuery) -> AppLogPage:
        self.queries.append(query)
        return AppLogPage([], None)

    async def resume(self, server_uid: str) -> ResumePoint:
        return self.resume_point
