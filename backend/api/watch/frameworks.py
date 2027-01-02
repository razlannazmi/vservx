"""The shapes every serving framework is read into, and the frameworks vservx knows.

Everything specific to one framework (how its containers look, where it listens, what its
metrics are called) lives in that framework's module. The rest of vservx only sees these shapes.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Any, Literal, Protocol

from api.enums import InstanceSource, InstanceTestKind


@dataclass(frozen=True)
class RawLaunch:
    """How Docker says a container was launched, as read for snapshots. Holds no secret values."""

    # Config.Entrypoint and Config.Cmd; None when Docker gives none.
    entrypoint: tuple[str, ...] | None
    # May hold --api-key, so it's masked before it's stored and never shown or logged.
    cmd: tuple[str, ...] | None
    # Sorted, each "K=V", or "K" when the value was withheld (a secret, or a Docker too old to filter).
    env: tuple[str, ...]
    # port_bindings, ipc_mode, pid_mode, shm_size, restart_policy, runtime, ulimits, devices,
    # privileged, cap_add, cap_drop and device_requests: those HostConfig fields, as Docker gives them.
    host: Mapping[str, Any]
    mounts: tuple[Mapping[str, Any], ...]
    user: str
    workdir: str
    # project, service, oneoff, working_dir, config_files, environment_file: docker compose's labels, "" when absent.
    compose: Mapping[str, str]
    # True when the server's Docker could only send env names.
    env_values_hidden: bool


@dataclass(frozen=True)
class Container:
    """What Docker says about one container."""

    # Without Docker's leading "/".
    name: str
    image: str
    # Path then Args. May hold --api-key, so it's never shown or logged.
    command: list[str] = field(repr=False)
    # Docker's State.Status: running, restarting, paused, exited, dead, created or removing. Or stopping: a systemd
    # unit whose processes haven't all ended yet, which counts as stopped.
    status: str
    exit_code: int | None
    oom_killed: bool
    restart_count: int
    started_at: datetime | None
    finished_at: datetime | None
    network_mode: str
    # Container tcp port -> (host ip, host port).
    published: dict[int, tuple[str, int]]
    # The container's IPs on its networks.
    addresses: list[str]
    # Device ids or uuids, ["all"], or None when Docker doesn't say.
    gpus: list[str] | None
    # Only VLLM_API_KEY and NVIDIA_VISIBLE_DEVICES; nothing else from the environment is kept.
    env: dict[str, str] = field(repr=False)
    # Docker's full container ID, Created time and image ID (sha256:…).
    id: str = ""
    created_at: datetime | None = None
    image_id: str = ""
    # The launch settings snapshots are made from; None when Docker didn't send them.
    launch: RawLaunch | None = field(default=None, repr=False)
    source: InstanceSource = InstanceSource.DOCKER
    # Docker's log driver (json-file, local, journald, none, …); empty when not read.
    log_driver: str = ""


@dataclass(frozen=True)
class InstanceSpec:
    """What a container's settings say about the instance in it."""

    port: int
    model: str | None
    max_model_len: int | None
    api_key: str | None = field(repr=False)
    # The address --host binds; None when it isn't given.
    host: str | None = None


@dataclass(frozen=True)
class Mount:
    # "bind" or "volume".
    kind: str
    # The server's path, or the volume's name.
    source: str
    target: str


@dataclass(frozen=True)
class Planned:
    """What an instance will start with, as far as the checks before a start need it."""

    source: InstanceSource
    image: str
    # May hold --api-key, so it's never shown or logged.
    command: tuple[str, ...] = field(repr=False)
    env: Mapping[str, str] = field(repr=False)
    # False: a variable that isn't in env may still be set, in a place vservx doesn't read.
    env_complete: bool
    host_network: bool
    # Host address and port, tcp only.
    published: tuple[tuple[str, int], ...]
    # A number: the first so many. Names: these, by index or UUID. None: not known.
    gpus: Literal["all"] | int | tuple[str, ...] | None
    mounts: tuple[Mount, ...]
    # The home folder of the user it runs as; None when not known.
    home: str | None


@dataclass(frozen=True)
class StartNeeds:
    """What a framework needs to start with a Planned. What can't be told has its reason instead, for people."""

    port: int | None
    port_unknown: str | None
    host: str | None
    gpu_count: int
    # The share of a GPU's whole memory it takes; None when it takes what's free, so only the model's size counts.
    memory_share: float | None
    gpu_unknown: str | None
    # A folder, or a Hugging Face name.
    model: str | None
    revision: str
    # Where its options say downloads go.
    cache_dir: str | None
    model_unknown: str | None


@dataclass(frozen=True)
class Cause:
    """Why a run of an instance failed, from its output."""

    # A sentence for people; None when only the line is known.
    text: str | None
    # The framework's own line, without its prefixes.
    line: str


@dataclass(frozen=True)
class InstanceInfo:
    """What the instance says about itself, read once per container start."""

    version: str | None
    # The served model name.
    model: str | None
    max_model_len: int | None


@dataclass(frozen=True)
class MetricSample:
    """One reading of an instance's metrics. Token and time-to-first-token values are counters."""

    running: float | None
    waiting: float | None
    # 0..1
    kv_cache: float | None
    prompt_tokens: float | None
    generation_tokens: float | None
    ttft_sum: float | None
    ttft_count: float | None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: str


@dataclass(frozen=True)
class Question:
    """A request that tests an instance: the smallest one of its kind."""

    kind: InstanceTestKind
    path: str
    body: Mapping[str, Any]


@dataclass(frozen=True)
class Answer:
    """What an instance's answer to a Question says so far, whole or not."""

    # What the model wrote, or its thinking when that's all there is.
    text: str = ""
    thinking: bool = False
    finished: bool = False
    # The model doesn't take this kind of request.
    refused: bool = False
    # The framework's own message, for a refusal too.
    error: str | None = None
    # The error's status code, when it came inside an answer that had begun with 200.
    code: int | None = None


def instance_key(source: InstanceSource, name: str) -> str:
    """An instance's identity on its server, for in-memory dicts. Docker names can't hold ":", so no key collides."""
    return name if source is InstanceSource.DOCKER else f"{source}:{name}"


def split_instance_key(key: str) -> tuple[InstanceSource, str]:
    """The source and name an instance_key was made from."""
    source, colon, name = key.partition(":")
    return (InstanceSource(source), name) if colon else (InstanceSource.DOCKER, key)


# GET a path on the instance with these headers.
Get = Callable[[str, Mapping[str, str]], Awaitable[HttpResponse]]


class Framework(Protocol):
    name: str
    health_path: str
    metrics_path: str

    def recognises(self, image: str, command: str) -> bool: ...

    def describe(self, container: Container) -> InstanceSpec: ...

    def needs(self, planned: Planned, version: str | None) -> StartNeeds:
        """`version` is the framework's own, when vservx knows it."""
        ...

    def cause(self, lines: Sequence[str]) -> Cause | None:
        """Why a run failed, from its last lines, oldest first. They may hold an earlier run's end too."""
        ...

    async def read_info(self, get: Get, spec: InstanceSpec) -> InstanceInfo: ...

    def read_metrics(self, text: str) -> MetricSample: ...

    def questions(self, model: str | None, max_tokens: int) -> tuple[Question, ...]:
        """What to ask to see whether the model works, in order: the next one when it refuses the one before."""
        ...

    def read_answer(self, kind: InstanceTestKind, status: int, body: str) -> Answer:
        """What an answer says. The body may end anywhere."""
        ...


@cache
def _frameworks() -> tuple[Framework, ...]:
    # Imported here because each framework's module imports the shapes above.
    from api.watch.vllm import VLLM

    return (VLLM(),)


def framework_for(image: str, command: str) -> Framework | None:
    """The framework a container runs, judged by its image and command; None for anything else."""
    return next((framework for framework in _frameworks() if framework.recognises(image, command)), None)
