"""Watching one server: one SSH connection kept open, looking for instances every so often, and
reading their health and usage, and the GPUs, every round, and their output every so often."""

import asyncio
import getpass
import logging
import random
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial

import asyncssh

from api.config import Settings
from api.db.base import utcnow
from api.enums import (
    ConnectionFailure,
    DockerStatus,
    InstanceSource,
    InstanceState,
    ServerKind,
    SystemdStatus,
    WatchState,
)
from api.history.clean import CleanPolicy, RawLine, clean
from api.history.types import (
    GpuReading,
    HistoryStore,
    HistoryUnavailable,
    LogCursor,
    LogLimits,
    LogLine,
    LogLines,
    Record,
    SeriesRef,
    StateChange,
    UsageReading,
)
from api.schemas.instance_test import InstanceTestRead
from api.schemas.watch import (
    CauseRead,
    GpuRead,
    RemovedInstanceRead,
    ServerWatchRead,
    UsagePointRead,
    WatchedInstanceRead,
    WatchSummaryRead,
)
from api.snapshots.config import Config, UnitConfig, launch_config
from api.snapshots.fingerprint import fingerprint
from api.snapshots.recorder import REMOVED_ROW_DAYS, Seen, SnapshotRecorder
from api.ssh.connect import Hop, connect_chain
from api.watch import local
from api.watch.actions import ActionHost, ActionTarget, Outcome, SudoState, actions_for
from api.watch.answering import ask
from api.watch.compose import RUNS_AS_SERVICE, is_passing, read_source
from api.watch.docker import (
    PS_ARGS,
    DockerAccess,
    ImageDefaults,
    image_inspect_args,
    inspect_args,
    is_template_error,
    parse_image_inspect,
    parse_inspect,
    parse_ps,
    probe_docker,
    run_docker,
    target,
)
from api.watch.frameworks import (
    Cause,
    Container,
    Framework,
    HttpResponse,
    InstanceInfo,
    InstanceSpec,
    framework_for,
    instance_key,
    split_instance_key,
)
from api.watch.gpus import COMPUTE_APPS_COMMAND, GPU_COMMAND, Gpu, gpu_users, parse_compute_apps, parse_gpus
from api.watch.logs import (
    JOURNAL_CONTAINER_HINT,
    advance,
    docker_logs_args,
    journal_command,
    journal_problem,
    log_driver_problem,
    new_lines,
    parse_docker_logs,
    parse_journal,
)
from api.watch.preflight import Watched
from api.watch.shell import CantReachPort, CommandResult, PortClosed, ServerShell, Shell
from api.watch.states import Probe, instance_state
from api.watch.systemd import (
    UnitInfo,
    cat_command,
    cgroup_command,
    docker_wrapped,
    list_command,
    mask_unit_text,
    parse_processes,
    parse_show,
    parse_unit_names,
    show_command,
    systemd_state,
    unit_container,
)
from api.watch.usage import UsageHistory, UsagePoint
from api.watch.vllm import VLLM

logger = logging.getLogger(__name__)

# Waits before reconnecting: doubling from the first to the last.
RECONNECT_FIRST = 10.0
RECONNECT_MAX = 300.0
# Refresh looks for instances at most this often.
REFRESH_GAP = timedelta(seconds=5)
# Instances read at the same moment on one server. Read through curl, each is an SSH session,
# and sshd allows 10 per connection by default (MaxSessions).
PROBES_AT_ONCE = 4
NO_GPUS = "nvidia-smi is not available on this server."
USE_HOST_NETWORKING = "vservx runs in a container: use host networking (network_mode: host) to reach this port."
# Discoveries an image's own settings are asked for before snapshots go ahead without them.
IMAGE_TRIES = 3
# Units asked about in one `systemctl show`.
SHOW_BATCH = 200
SYSTEMD_UNREADABLE = "Unable to read systemd services"
NO_JOURNALCTL = "journalctl is not available on this server, so system services' output cannot be kept."
LOG_READ_TIMED_OUT = "reading it timed out"
# Answers that mean the server has no systemd to read: not an error.
_NO_SYSTEMD = ("System has not been booted with systemd", "Failed to connect to bus")
# A unit with processes: one whose unit file is gone is still shown while these last.
_ACTIVE = frozenset({"active", "reloading", "activating", "deactivating"})
# Its container or unit isn't running, and nothing is starting it again.
_ENDED = frozenset({InstanceState.STOPPED, InstanceState.CRASHED})
# Its last run ended by itself.
_FAILED = frozenset({InstanceState.CRASHED, InstanceState.RESTARTING})
# What a confirmed wrapper script runs, while it isn't running: the name-based rule is vLLM's.
_WRAPPED = VLLM()

# Docker answers that only a change to the server's settings can fix (which starts a new
# ServerWatch), so they're not asked again. A rejected sudo password, tried again, can lock the account.
_SETTLED = frozenset({DockerStatus.NEEDS_SUDO_PASSWORD, DockerStatus.SUDO_PASSWORD_REJECTED, DockerStatus.SUDO_NEEDS_TTY})
# Sign-in problems retrying won't fix; retrying a rejected password is how addresses get banned.
_STOPS = {ConnectionFailure.AUTH_FAILED: WatchState.SIGN_IN_FAILED,
          ConnectionFailure.CREDENTIALS_UNREADABLE: WatchState.SIGN_IN_FAILED,
          ConnectionFailure.HOST_KEY_CHANGED: WatchState.HOST_KEY_CHANGED}


@dataclass(frozen=True)
class WatchConfig:
    server_id: int
    # The server's name in the history store.
    server_uid: str
    # Outermost jump host first. Every hop has a recorded host key.
    hops: list[Hop]
    sudo_password: str | None = field(repr=False)
    # This machine is watched through a LocalShell: no hops, no SSH.
    kind: ServerKind = ServerKind.SSH
    # The server's "Keep request lines" switch: vLLM's per-request lines are stored only when on.
    keep_request_logs: bool = False


@dataclass
class _Instance:
    container: Container
    framework: Framework
    spec: InstanceSpec
    state: InstanceState
    # Healthy at least once since the container last started.
    ever_ready: bool = False
    info: InstanceInfo | None = None
    message: str | None = None
    # What last went wrong reading it, as logged; None while it reads fine.
    problem: str | None = None


@dataclass(frozen=True)
class _FailedRun:
    """The run whose end says why an instance isn't up."""

    container_id: str
    started_at: datetime
    # It's the run before the one that started then.
    before: bool


def _failed_run(instance: _Instance) -> _FailedRun | None:
    """None for an instance that's up, was stopped, or is starting for the first time, and when its output can't say
    why it failed:

    - killed for the server's memory
    - failed before vLLM ran, so it has no start time: the newest output is an older run's
    """
    container = instance.container
    before = instance.state is InstanceState.STARTING
    if container.started_at is None or (before and container.restart_count == 0):
        return None
    if not before and (container.oom_killed or instance.state not in _FAILED):
        return None
    return _FailedRun(container.id, container.started_at, before)


def _since_healthy(lines: Sequence[LogLine], health_path: str) -> list[str]:
    """The text after the last time it answered that it's healthy, without request lines. It survived every error
    before that."""
    healthy = re.compile(rf'"GET {re.escape(health_path)} HTTP/[\d.]+" 200\b')
    texts: list[str] = []
    for line in lines:
        if healthy.search(line.text):
            texts.clear()
        elif not line.request:
            texts.append(line.text)
    return texts


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _numbered(lines: tuple[LogLine, ...], cursor: LogCursor | None) -> tuple[LogLine, ...]:
    """Each line's seq: its place among the lines at its time, after the ones the cursor already covered."""
    counts: Counter[datetime] = Counter()
    if cursor is not None and cursor.at is not None:
        counts[cursor.at] = cursor.at_count
    numbered = []
    for line in lines:
        numbered.append(replace(line, seq=counts[line.at]))
        counts[line.at] += 1
    return tuple(numbered)


def _local_user() -> str:
    # getpass raises when the process's user has no name, as in some containers.
    try:
        return getpass.getuser()
    except OSError:
        return "vservx's user"


async def _side_by_side(calls: list[Callable[[], Awaitable[None]]]) -> None:
    """Run the calls PROBES_AT_ONCE at a time.

    - A few slow ones can't push the round past its time limit and get the whole server called unreachable.
    - When one fails (the connection broke under it), the rest are cancelled and the round fails on its error.
    """
    at_once = asyncio.Semaphore(PROBES_AT_ONCE)

    async def limited(call: Callable[[], Awaitable[None]]) -> None:
        async with at_once:
            await call()

    try:
        async with asyncio.TaskGroup() as group:
            for call in calls:
                group.create_task(limited(call))
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None


def raise_lost_cancel() -> None:
    """End the current task if it was cancelled but goes on running. For loops that run until cancelled.

    On Python 3.11, asyncio.wait_for drops a cancel that lands just as its call ends, for example when
    the SSH connection closes at that moment. asyncssh uses wait_for as well.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def usage_read(point: UsagePoint) -> UsagePointRead:
    return UsagePointRead(at=point.at, running=point.running, waiting=point.waiting,
                          kv_cache_percent=point.kv_cache_percent, tokens_in_per_s=point.tokens_in_per_s,
                          tokens_out_per_s=point.tokens_out_per_s, ttft_seconds=point.ttft_seconds)


class NotTestable(Exception):
    """The instance can't be tested now; str(exc) is the reason, for people."""


@dataclass
class EndedRun:
    """A run of an instance that vservx ended itself, or tried to: it reads Stopped, whatever vLLM's exit code.
    Starting the instance again begins another run, with another started_at."""

    container_id: str
    started_at: datetime | None
    # When its stop or kill had worked. The first discovery after that shows which run it ended: a container that
    # keeps crashing may have begun another since it was last read.
    done_at: datetime | None = None
    # When an action that may still finish is given up on: a run that's alive after that wasn't ended.
    until: datetime | None = None


class ServerWatch:
    def __init__(self, config: WatchConfig, settings: Settings, limiter: asyncio.Semaphore,
                 histories: dict[str, UsageHistory], recorder: SnapshotRecorder | None = None,
                 history: HistoryStore | None = None,
                 ended: dict[str, EndedRun] | None = None) -> None:
        """`histories` and `ended` (instance_key -> history or run) belong to the caller, so they outlive this
        watch when the server's settings change and a new one takes over. `recorder` writes launch
        snapshots; without one, none are taken. `history` gets usage and GPU readings, state
        changes and, while it's persistent, the instances' output; without one, nothing is kept
        beyond `histories`."""
        self.config = config
        self._ended = ended if ended is not None else {}
        self._sudo = SudoState(config.sudo_password)
        self._recorder = recorder
        self._history = history
        # State changes are written only once the last run's states are read back (resume).
        self._resumed = False
        self._resume_failing = False
        # The server's and each instance's (instance_key ->) state as last stored.
        self._stored_server: str | None = None
        self._stored: dict[str, str] = {}
        # Sources read at least once: a stored instance of another source isn't known to be gone.
        self._sources_read: set[InstanceSource] = set()
        # Image ID -> its own settings; None once they couldn't be read IMAGE_TRIES times, so they aren't asked again.
        self._image_defaults: dict[str, ImageDefaults | None] = {}
        self._image_failures: dict[str, int] = {}
        # Set once this server's Docker can't run the env filter: env names only from then on.
        self._env_names_only = False
        # What was last written: name -> (container ID, config, fingerprint). None until a write succeeds.
        self._recorded: dict[str, tuple[str, Config, str | None]] | None = None
        # instance_key -> the last masked unit text read, kept when a later `systemctl cat` fails.
        self._unit_configs: dict[str, UnitConfig] = {}
        # The sources that write read.
        self._recorded_read: frozenset[InstanceSource] | None = None
        self._record_failing = False
        self._changed_at: dict[str, datetime] = {}
        self._removed: list[RemovedInstanceRead] = []
        self._settings = settings
        self._limiter = limiter
        self._histories = histories
        self._history_length = max(1, round(settings.history_minutes * 60 / settings.usage_interval_seconds))
        self._log_limits = LogLimits.from_settings(settings)
        # Reading output, by instance_key:
        # - where the next read starts, from the store at resume, then from each read
        # - when this watch last read it, and the level of the last line kept
        # - (running, ready) at the round before, to read once more when it stops
        # - why it can't be read, as shown
        self._log_cursors: dict[str, LogCursor] = {}
        self._log_read_at: dict[str, datetime] = {}
        self._log_levels: dict[str, str | None] = {}
        self._log_was: dict[str, tuple[bool, bool]] = {}
        self._log_messages: dict[str, str] = {}
        self._log_failing: set[str] = set()
        # instance_key -> the failed run last read, and its cause, if its output had one.
        self._causes: dict[str, tuple[_FailedRun, Cause | None]] = {}
        # Why system services' output can't be read, as shown.
        self._journal_message: str | None = None
        # The open connection, for live tails between rounds; None while not connected.
        self._shell: ServerShell | None = None
        # instance_key -> (lines asked for, when read by the loop's clock, the lines), for live tails.
        self._tails: dict[str, tuple[int, float, list[LogLine]]] = {}
        # (instance_key, container ID, started at) -> the running test of that run.
        self._tests: dict[tuple[str, str, datetime | None], asyncio.Task[InstanceTestRead]] = {}
        self._round_limit = 2 * settings.ssh_connect_timeout
        # In a container, what this machine can't see of its host, by part (see local.container_hints).
        this_machine = config.kind is ServerKind.THIS_MACHINE
        self._hints = local.container_hints() if this_machine else {}
        self._in_container = this_machine and local.in_container()
        self._runs_as_service = this_machine and local.runs_as_service()
        # Set when run() has ended for good.
        self.stopped_at: datetime | None = None
        self._state = WatchState.CHECKING
        self._since: datetime | None = None
        self._message: str | None = None
        self._docker = DockerAccess(DockerStatus.UNKNOWN, None, None)
        self._systemd = SystemdStatus.UNKNOWN
        self._systemd_message: str | None = None
        # The systemd scopes the latest discovery read.
        self._systemd_read: frozenset[InstanceSource] = frozenset()
        # instance_keys of every systemd unit counted: from the database at the first discovery, then
        # each one counted since. Asked about by name, so a stopped, unloaded unit stays "stopped".
        self._known: set[str] = set()
        self._known_loaded = False
        self._known_failing = False
        self._user_scope_logged = False
        # instance_key -> framework, for what the current discovery found.
        self._found: dict[str, Framework] = {}
        self._instances: dict[str, _Instance] = {}
        self._gpus: list[Gpu] | None = None
        self._gpu_message: str | None = None
        self._found_at: datetime | None = None
        self._read_at: datetime | None = None
        self._last_discovery: datetime | None = None
        self._discovery_due = True
        # Until then every round looks for instances: an action may still be finishing on the server.
        self._looking_until: datetime | None = None
        # How many discoveries have begun, and that number as of the last finished round: a waiter can wake
        # after the next round has begun another.
        self._discoveries = 0
        self._discoveries_done = 0
        self._wake = asyncio.Event()
        self._round_done = asyncio.Event()

    # Running

    async def run(self) -> None:
        """Watch until cancelled, or until a sign-in problem that retrying won't fix."""
        # Out of step with the other servers, so they don't all poll on the same second.
        await asyncio.sleep(random.uniform(0, self._settings.usage_interval_seconds))
        wait = RECONNECT_FIRST
        while True:
            raise_lost_cancel()
            async with AsyncExitStack() as stack:
                shell = await self._connect(stack)
                if shell is not None:
                    wait = RECONNECT_FIRST
                    await self._watch(shell)
                    continue
            if self.stopped_at is not None:
                return
            raise_lost_cancel()
            await asyncio.sleep(wait)
            wait = min(wait * 2, RECONNECT_MAX)

    async def refresh(self) -> None:
        """Look for instances and read usage now; return once that round is done."""
        if self._state is not WatchState.CONNECTED:
            return
        if self._last_discovery is not None and utcnow() - self._last_discovery < REFRESH_GAP:
            return
        self._discovery_due = True
        done = self._round_done
        self._wake.set()
        try:
            await asyncio.wait_for(done.wait(), self._round_limit)
        except TimeoutError:
            pass

    async def look_again(self, reread_logs: str | None = None) -> bool:
        """Look for instances now. True once a discovery that began after this call is done; False when the
        server can't be read. `reread_logs` is an instance_key whose newest output is read into the store
        in the same round."""
        if self._shell is None:
            return False
        if reread_logs is not None:
            self._log_read_at.pop(reread_logs, None)
        loop = asyncio.get_running_loop()
        before = self._discoveries
        self._discovery_due = True
        deadline = loop.time() + 2 * self._round_limit
        while (left := deadline - loop.time()) > 0:
            done = self._round_done
            self._wake.set()
            try:
                await asyncio.wait_for(done.wait(), left)
            except TimeoutError:
                break
            if self._shell is None or self._state is not WatchState.CONNECTED:
                return False
            if self._discoveries_done > before:
                return True
        return False

    def keep_looking(self) -> None:
        """An action whose end vservx didn't see may still finish on the server: look for instances at every round,
        for as long as an action may take."""
        self._looking_until = utcnow() + timedelta(seconds=self._settings.action_timeout_seconds)

    def _set_state(self, state: WatchState, message: str | None) -> None:
        # "since" is when the state began: an unreachable server stays unreachable since its first failure.
        if state is not self._state:
            self._since = utcnow()
        self._state = state
        self._message = message
        self._record_server_state()

    async def _connect(self, stack: AsyncExitStack) -> ServerShell | None:
        if self.config.kind is ServerKind.THIS_MACHINE:
            self._set_state(WatchState.CONNECTED, None)
            return local.LocalShell(self._settings.ssh_connect_timeout)
        async with self._limiter:
            result = await connect_chain(self.config.hops, self._settings.ssh_connect_timeout, stack)
        if result.connection is not None:
            self._set_state(WatchState.CONNECTED, None)
            return Shell(result.connection, self._settings.ssh_connect_timeout)
        failed = result.outcomes[-1]
        stop = _STOPS.get(failed.reason) if failed.reason else None
        self._set_state(stop or WatchState.UNREACHABLE, failed.message)
        if stop is not None:
            self.stopped_at = utcnow()
        return None

    async def _watch(self, shell: ServerShell) -> None:
        """Rounds until the connection fails."""
        self._shell = shell
        try:
            await self._rounds(shell)
        finally:
            self._shell = None
            # No round follows on this connection: whoever waits for one is told now.
            self._round_done.set()
            self._round_done = asyncio.Event()

    async def _rounds(self, shell: ServerShell) -> None:
        loop = asyncio.get_running_loop()
        while True:
            raise_lost_cancel()
            started = loop.time()
            try:
                async with self._limiter:
                    await asyncio.wait_for(self._round(shell), self._round_limit)
            except TimeoutError:
                self._set_state(WatchState.UNREACHABLE, f"No answer within {self._round_limit:g} seconds")
                return
            except (asyncssh.Error, OSError) as exc:
                self._set_state(WatchState.UNREACHABLE, str(exc) or "The connection was lost")
                return
            finally:
                self._round_done.set()
                self._round_done = asyncio.Event()
            remaining = self._settings.usage_interval_seconds - (loop.time() - started)
            try:
                await asyncio.wait_for(self._wake.wait(), max(0.0, remaining))
            except TimeoutError:
                pass
            self._wake.clear()

    async def _round(self, shell: ServerShell) -> None:
        overdue = (self._last_discovery is None or utcnow() - self._last_discovery
                   >= timedelta(seconds=self._settings.discovery_interval_seconds))
        unsettled = self._looking_until is not None and utcnow() < self._looking_until
        looking = self._discovery_due or overdue or unsettled
        if looking:
            await self._discover(shell)
        await self._probe_all(shell, [instance for instance in self._instances.values()
                                      if instance.container.status == "running"])
        await self._read_gpus(shell, retry=overdue)
        # Together, so slow output can't use up the round's time twice.
        await _side_by_side(self._logs_due(shell) + (self._causes_due(shell) if looking else []))
        self._record_states()
        self._read_at = utcnow()
        self._discoveries_done = self._discoveries

    # Looking for instances

    async def _discover(self, shell: ServerShell) -> None:
        self._discovery_due = False
        self._discoveries += 1
        self._last_discovery = utcnow()
        await self._resume()
        self._found = {}
        # Source -> what it holds now, for each source read this time.
        read: dict[InstanceSource, list[Container]] = {}
        if (docker := await self._discover_docker(shell)) is not None:
            read[InstanceSource.DOCKER] = docker
        if (units := await self._discover_systemd(shell)) is not None:
            for source in self._systemd_read:
                read[source] = [unit for unit in units if unit.source is source]
        if not read:
            return  # nothing could be read: keep what's known
        self._sources_read |= read.keys()
        self._check_ended(read)
        containers = [container for found in read.values() for container in found]
        found = set()
        for container in containers:
            key = instance_key(container.source, container.name)
            framework = self._found[key]
            found.add(key)
            known = self._instances.get(key)
            if known is None or known.container.started_at != container.started_at:
                # New, or restarted: it has to become healthy again, and its version may have changed.
                self._instances[key] = _Instance(
                    container, framework, framework.describe(container), self._state_of(container, None, False))
                continue
            known.container, known.spec = container, framework.describe(container)
            if container.status != "running":
                known.state, known.message = self._state_of(container, None, known.ever_ready), None
        for key, instance in list(self._instances.items()):
            # A source that wasn't read keeps what's known of it.
            if instance.container.source in read and key not in found:
                del self._instances[key]
                self._histories.pop(key, None)
                self._tails.pop(key, None)
                self._causes.pop(key, None)
        self._found_at = utcnow()
        kept = [instance.container for instance in self._instances.values() if instance.container.source not in read]
        await self._record(shell, containers + kept, frozenset(read))

    async def _discover_docker(self, shell: ServerShell) -> list[Container] | None:
        """The vLLM containers; None when Docker couldn't be read this time."""
        sudo_password = self.config.sudo_password
        if self._docker.status in _SETTLED:
            return None
        ps = None
        if self._docker.prefix is not None:
            ps = await run_docker(shell, self._docker, PS_ARGS, sudo_password)
        if ps is None or ps.exit_status != 0:
            # Not known yet, or the way that worked has stopped working (group or sudoers changed).
            self._docker, ps = await probe_docker(shell, sudo_password)
            if ps is None and "docker" in self._hints:
                self._docker = replace(self._docker, message=self._hints["docker"])
        if ps is None:
            return None
        frameworks = {entry.name: framework for entry in parse_ps(ps.stdout)
                      if (framework := framework_for(entry.image, entry.command))}
        if not frameworks:
            return []
        inspected = await self._inspect(shell, list(frameworks))
        if inspected.exit_status != 0 and not inspected.stdout.strip():
            return None  # keep what's known rather than lose every instance's history to one bad answer
        containers = []
        for container in parse_inspect(inspected.stdout, env_values_hidden=self._env_names_only):
            if (framework := frameworks.get(container.name)) is not None and not is_passing(container):
                self._found[instance_key(container.source, container.name)] = framework
                containers.append(container)
        return containers

    async def _inspect(self, shell: ServerShell, names: list[str]) -> CommandResult:
        """docker inspect, falling back for good to env names only when Docker can't run the filter."""
        sudo_password = self.config.sudo_password
        result = await run_docker(shell, self._docker, inspect_args(names, not self._env_names_only), sudo_password)
        if not self._env_names_only and is_template_error(result):
            logger.warning("Server %s: Docker cannot run the env filter, so env values will not be shown",
                           self.config.server_id)
            self._env_names_only = True
            result = await run_docker(shell, self._docker, inspect_args(names, False), sudo_password)
        return result

    # Acting on instances

    def action_host(self) -> ActionHost | None:
        """The open connection for an action to run over; None while not connected."""
        return ActionHost(self._shell, self._docker, self._sudo) if self._shell is not None else None

    def action_target(self, key: str) -> ActionTarget | None:
        """The instance as last found."""
        instance = self._instances.get(key)
        return self._target(instance) if instance is not None else None

    def watched(self) -> dict[str, Watched]:
        """Every instance as last found, by instance_key, for the checks before a start."""
        return {key: Watched(each.container, each.framework, each.info.version if each.info else None,
                             self._image_defaults.get(each.container.image_id))
                for key, each in self._instances.items()}

    def _target(self, instance: _Instance) -> ActionTarget:
        container = instance.container
        compose = None
        if container.source is InstanceSource.DOCKER:
            compose = read_source(container, self._image_defaults.get(container.image_id))
            if self._runs_as_service and not isinstance(compose, str):
                compose = RUNS_AS_SERVICE
        secrets = (instance.spec.api_key,) if instance.spec.api_key else ()
        return ActionTarget(container, instance.state, compose, secrets)

    def ending(self, key: str) -> EndedRun | None:
        """vservx is about to end the instance's run. None when it has ended already: how it reads doesn't change."""
        instance = self._instances.get(key)
        if instance is None or (instance.state in _ENDED and instance.container.status != "stopping"):
            return None
        run = self._ended[key] = EndedRun(instance.container.id, instance.container.started_at)
        return run

    def ended(self, key: str, run: EndedRun, outcome: Outcome, stays_down: bool) -> None:
        """How the action that `ending` was called for went. `stays_down`: nothing starts it again, as after a stop
        or a kill."""
        if not outcome.ok and not outcome.unsettled:
            # It wasn't ended after all: its exit code decides.
            self._ended.pop(key, None)
            return
        if outcome.unsettled:
            run.until = utcnow() + timedelta(seconds=self._settings.action_timeout_seconds)
        elif stays_down:
            run.done_at = utcnow()
        # Put back when a discovery meanwhile saw another run and dropped it.
        self._ended[key] = run

    def _check_ended(self, read: dict[InstanceSource, list[Container]]) -> None:
        """Keep only the ended runs that this discovery's containers are still at, and that would read as a crash."""
        containers = {instance_key(source, container.name): container
                      for source, found in read.items() for container in found}
        for key, run in list(self._ended.items()):
            if split_instance_key(key)[0] not in read:
                continue
            container = containers.get(key)
            if container is None or container.id != run.container_id:
                del self._ended[key]
                continue
            state = instance_state(container, None, False)
            over = state in _ENDED
            if run.done_at is not None:
                if self._last_discovery is None or self._last_discovery < run.done_at:
                    continue  # read before the action was done
                run.done_at = None
                if over:
                    run.started_at = container.started_at
            given_up = run.until is not None and utcnow() >= run.until
            # Kept, it would hide a start that fails before vLLM runs: like an unloaded unit, that has no started_at.
            stopped_cleanly = state is InstanceState.STOPPED and container.status != "stopping"
            if stopped_cleanly or container.started_at != run.started_at or (given_up and not over):
                del self._ended[key]

    def _state_of(self, container: Container, probe: Probe | None, ever_ready: bool) -> InstanceState:
        state = instance_state(container, probe, ever_ready)
        run = self._ended.get(instance_key(container.source, container.name))
        if state is InstanceState.CRASHED and run is not None \
                and (container.id, container.started_at) == (run.container_id, run.started_at):
            return InstanceState.STOPPED
        return state

    # Looking for systemd services

    async def _discover_systemd(self, shell: ServerShell) -> list[Container] | None:
        """The vLLM services, system ones and the signed-in user's own. None when the system scope
        couldn't be read this time; self._systemd_read says which scopes were."""
        self._systemd_read = frozenset()
        listed = await shell.run(list_command(False))
        if listed.exit_status != 0:
            self._systemd, self._systemd_message = self._systemd_failure(listed)
            return None
        if not await self._load_known():
            return None
        units, error = await self._show_units(shell, InstanceSource.SYSTEMD, listed.stdout)
        if units is None:
            self._systemd, self._systemd_message = SystemdStatus.UNAVAILABLE, error or SYSTEMD_UNREADABLE
            return None
        self._systemd, self._systemd_message = SystemdStatus.AVAILABLE, None
        scopes = [(InstanceSource.SYSTEMD, units)]
        # In a container, only the host's system services can be seen.
        if not self._in_container and (user_units := await self._user_units(shell)) is not None:
            scopes.append((InstanceSource.SYSTEMD_USER, user_units))
        self._systemd_read = frozenset(source for source, _ in scopes)
        return await self._unit_containers(shell, scopes)

    def _systemd_failure(self, listed: CommandResult) -> tuple[SystemdStatus, str | None]:
        if listed.exit_status == 127 or any(text in listed.stderr for text in _NO_SYSTEMD):
            if "systemd" in self._hints:
                # It's the host's systemd that can't be seen from this container.
                return SystemdStatus.UNAVAILABLE, self._hints["systemd"]
            return SystemdStatus.MISSING, None
        return SystemdStatus.UNAVAILABLE, _first_line(listed.stderr) or SYSTEMD_UNREADABLE

    async def _load_known(self) -> bool:
        """Fill self._known from the database once per watch. False while it can't be read: without
        it, a stopped unit nobody lists would be taken as removed."""
        if self._known_loaded:
            return True
        if self._recorder is not None:
            try:
                self._known |= await self._recorder.known_systemd(self.config.server_id)
            except Exception:
                if not self._known_failing:
                    logger.exception("Server %s: unable to read its systemd services from the database; "
                                     "trying again at the next discovery", self.config.server_id)
                self._known_failing = True
                return False
        self._known_loaded = True
        return True

    async def _user_units(self, shell: ServerShell) -> list[UnitInfo] | None:
        """The signed-in user's own services. None when they can't be read, as when there's no user
        bus over SSH: skipped without a word to people, and logged once per watch."""
        listed = await shell.run(list_command(True))
        units, error = None, _first_line(listed.stderr)
        if listed.exit_status == 0:
            units, error = await self._show_units(shell, InstanceSource.SYSTEMD_USER, listed.stdout)
        if units is None and not self._user_scope_logged:
            logger.info("Server %s: not reading systemctl --user services: %s", self.config.server_id,
                        error or "no error message")
            self._user_scope_logged = True
        return units

    async def _show_units(self, shell: ServerShell, source: InstanceSource,
                          listed: str) -> tuple[list[UnitInfo] | None, str]:
        """`systemctl show` for the scope's listed units and its known ones, SHOW_BATCH at a time.
        (None, first stderr line) when a batch reads as fewer units than it asked for (it prints one
        block per name, an alias or a not-found one too): systemctl stopped partway, and its own exit
        status is lost in the pipe to awk."""
        prefix = f"{source}:"
        known = sorted(key.removeprefix(prefix) for key in self._known if key.startswith(prefix))
        names = list(dict.fromkeys([*parse_unit_names(listed), *known]))
        user = source is InstanceSource.SYSTEMD_USER
        units: list[UnitInfo] = []
        for start in range(0, len(names), SHOW_BATCH):
            chunk = names[start:start + SHOW_BATCH]
            result = await shell.run(show_command(chunk, user))
            batch = parse_show(result.stdout)
            if len(batch) < len(chunk):
                return None, _first_line(result.stderr)
            units += batch
        return units, ""

    async def _unit_containers(self, shell: ServerShell,
                               scopes: list[tuple[InstanceSource, list[UnitInfo]]]) -> list[Container]:
        compute_apps: list[dict[int, str] | None] = []

        async def gpu_processes() -> dict[int, str] | None:
            """PID -> GPU UUID, asked once per discovery; None without nvidia-smi."""
            if not compute_apps:
                result = await shell.run(COMPUTE_APPS_COMMAND)
                compute_apps.append(parse_compute_apps(result.stdout) if result.exit_status == 0 else None)
            return compute_apps[0]

        containers = []
        for source, units in scopes:
            for info in units:
                key = instance_key(source, info.name)
                # An alias (list-unit-files lists them) shows as its unit's Id: count each unit once.
                if key in self._found:
                    continue
                counted = await self._count_unit(shell, source, info)
                if counted is None:
                    continue
                argv, framework, pids = counted
                self._known.add(key)
                self._found[key] = framework
                gpus = await self._unit_gpus(shell, info, pids, gpu_processes)
                containers.append(unit_container(info, source, argv, gpus))
        return containers

    async def _count_unit(self, shell: ServerShell, source: InstanceSource,
                          info: UnitInfo) -> tuple[list[str], Framework, list[int] | None] | None:
        """(vLLM's command line, its framework, the unit's PIDs when they were read) when the unit
        runs vLLM; None for anything else."""
        if info.load_state == "not-found" and info.active_state not in _ACTIVE:
            return None  # its unit file is gone
        if docker_wrapped(info.argv):
            return None  # Docker discovery finds its container
        if framework := framework_for("", " ".join(info.argv)):
            return info.argv, framework, None
        key = instance_key(source, info.name)
        confirmed = self._known_framework(key) if key in self._known else None
        running = systemd_state(info)[0] == "running"
        # Known and stopped: still there, whatever its name, even with no ExecStart (a bad setting, masked).
        if confirmed is not None and not running:
            return info.argv, confirmed, None
        # A wrapper script is looked into only when its name says vLLM. A unit that runs without an ExecStart always
        # is: systemd couldn't read its file again after it was started.
        if confirmed is None and (not running or (info.argv and "vllm" not in info.name.lower())):
            return None
        # Whether it runs vLLM, or a container, shows only in its processes.
        command = cgroup_command(info.control_group)
        processes = parse_processes((await shell.run(command)).stdout) if command is not None else []
        if any(docker_wrapped(argv) for _, argv in processes):
            return None
        pids = [pid for pid, _ in processes]
        for _, argv in processes:
            if framework := framework_for("", " ".join(argv)):
                return argv, framework, pids
        # Seen running vLLM before, and not yet at it again (still in the script, say): not removed.
        return (info.argv, confirmed, pids) if confirmed is not None else None

    def _known_framework(self, key: str) -> Framework:
        known = self._instances.get(key)
        return known.framework if known is not None else _WRAPPED

    async def _unit_gpus(self, shell: ServerShell, info: UnitInfo, pids: list[int] | None,
                         gpu_processes: Callable[[], Awaitable[dict[int, str] | None]]) -> list[str] | None:
        """From CUDA_VISIBLE_DEVICES when the unit sets it; otherwise, while it runs, the GPUs its
        processes compute on (vLLM's workers too, not only its main PID)."""
        visible = info.env.get("CUDA_VISIBLE_DEVICES")
        if visible is not None:
            return [part.strip() for part in visible.split(",") if part.strip()]
        if systemd_state(info)[0] != "running":
            return None
        if pids is None:
            command = cgroup_command(info.control_group)
            if command is None:
                return None
            pids = [pid for pid, _ in parse_processes((await shell.run(command)).stdout)]
        apps = await gpu_processes()
        if apps is None:
            return None
        return sorted({apps[pid] for pid in pids if pid in apps})

    # Recording snapshots

    async def _image_settings(self, shell: ServerShell, containers: list[Container], docker_read: bool) -> bool:
        """Read the images' own settings once each. False while one couldn't be read yet: a config
        built without them would hold the image's inherited env and entrypoint, then change once
        they read fine. An image still unreadable after IMAGE_TRIES discoveries is given up on."""
        missing = sorted({c.image_id for c in containers if c.image_id and c.image_id not in self._image_defaults})
        if not missing:
            return True
        if not docker_read:
            return False  # asked at a discovery that reads Docker
        result = await run_docker(shell, self._docker, image_inspect_args(missing, not self._env_names_only),
                                  self.config.sudo_password)
        try:
            found = parse_image_inspect(result.stdout)
        except (ValueError, KeyError):
            found = {}
        known = True
        for image_id in missing:
            if image_id in found:
                self._image_defaults[image_id] = found[image_id]
                self._image_failures.pop(image_id, None)
                continue
            failures = self._image_failures.get(image_id, 0) + 1
            if failures >= IMAGE_TRIES:
                self._image_defaults[image_id] = None
                self._image_failures.pop(image_id, None)
            else:
                self._image_failures[image_id] = failures
                known = False
        return known

    async def _record(self, shell: ServerShell, containers: list[Container], read: frozenset[InstanceSource]) -> None:
        """Hand what was found to the recorder, unless nothing changed since the last write. `read`
        is the sources read this time; `containers` holds what's known of the others too. A failed
        write is tried again at the next discovery; watching carries on regardless."""
        if self._recorder is None:
            return
        if not await self._image_settings(shell, containers, InstanceSource.DOCKER in read):
            return  # tried again at the next discovery
        unit_configs = await self._read_unit_configs(shell, containers, read)
        # A scope with a unit that has no text yet can't be told apart from one whose unit vanished.
        read = read - {c.source for c in containers
                       if c.source is not InstanceSource.DOCKER and instance_key(c.source, c.name) not in unit_configs}
        seen = []
        for container in containers:
            key = instance_key(container.source, container.name)
            if container.source is InstanceSource.DOCKER:
                config: Config = launch_config(container, self._image_defaults.get(container.image_id))
            elif key in unit_configs:
                config = unit_configs[key]
            else:
                continue
            spec = self._instances[key].spec
            key_fingerprint, key_id = fingerprint(spec.api_key) if spec.api_key else (None, None)
            seen.append(Seen(
                name=container.name, container_id=container.id, created_at=container.created_at,
                started_at=container.started_at, restart_count=container.restart_count, image_id=container.image_id,
                model=spec.model, config=config, key_fingerprint=key_fingerprint, key_id=key_id,
                source=container.source,
            ))
        signature = {instance_key(s.source, s.name): (s.container_id, s.config, s.key_fingerprint) for s in seen}
        # A source read again after a miss may have lost instances the last write couldn't mark removed.
        if signature == self._recorded and read == self._recorded_read:
            return
        try:
            recorded = await self._recorder.record(self.config.server_id, seen, utcnow(), read)
        except Exception:
            if not self._record_failing:
                logger.exception("Server %s: unable to save launch snapshots; trying again at the next discovery",
                                 self.config.server_id)
            self._record_failing = True
            return
        self._record_failing = False
        self._recorded, self._recorded_read = signature, read
        self._changed_at, self._removed = recorded.changed_at, recorded.removed

    async def _read_unit_configs(self, shell: ServerShell, containers: list[Container],
                                 read: frozenset[InstanceSource]) -> dict[str, UnitConfig]:
        """instance_key -> masked unit text, for each systemd container that has one. Units of a scope
        read this time are asked with `systemctl cat`; a failed or empty answer keeps the text held.
        Never logged."""
        units = [c for c in containers if c.source is not InstanceSource.DOCKER]
        at_once = asyncio.Semaphore(PROBES_AT_ONCE)

        async def cat(container: Container) -> None:
            if container.source not in read:
                return
            async with at_once:
                result = await shell.run(cat_command(container.name, container.source is InstanceSource.SYSTEMD_USER))
            if result.exit_status == 0 and result.stdout.strip():
                self._unit_configs[instance_key(container.source, container.name)] = UnitConfig(
                    mask_unit_text(result.stdout), container.source)

        try:
            async with asyncio.TaskGroup() as group:
                for container in units:
                    group.create_task(cat(container))
        except ExceptionGroup as failed:
            raise failed.exceptions[0] from None
        keys = {instance_key(c.source, c.name) for c in units}
        self._unit_configs = {key: config for key, config in self._unit_configs.items() if key in keys}
        return dict(self._unit_configs)

    async def _fill_version(self, instance: _Instance) -> None:
        if self._recorder is None or instance.info is None or not instance.info.version:
            return
        try:
            await self._recorder.record_version(self.config.server_id, instance.container.source,
                                                instance.container.name, instance.container.id,
                                                instance.info.version, utcnow())
        except Exception:
            logger.exception("Server %s: unable to save instance %s's vLLM version", self.config.server_id,
                             instance.container.name)

    # Reading usage

    async def _probe_all(self, shell: ServerShell, instances: list[_Instance]) -> None:
        await _side_by_side([partial(self._probe, shell, instance) for instance in instances])

    async def _probe(self, shell: ServerShell, instance: _Instance) -> None:
        host, port = target(instance.container, instance.spec.port, instance.spec.host)

        async def get(path: str, headers: dict[str, str]) -> HttpResponse:
            return await shell.http_get(host, port, path, headers)

        health_path = instance.framework.health_path
        message = problem = None
        try:
            health = await get(health_path, {})
            probe = Probe.HEALTHY if health.status == 200 else Probe.UNHEALTHY
            if probe is Probe.UNHEALTHY:
                problem = f"GET {health_path} on {host}:{port} answered {health.status or 'without an HTTP status line'}"
        except PortClosed as exc:
            probe, problem = Probe.PORT_CLOSED, f"nothing accepts connections on {host}:{port} ({exc})"
        except CantReachPort as exc:
            probe, message = Probe.CANT_REACH, str(exc)
            problem = message
        except TimeoutError as exc:
            probe, problem = Probe.UNHEALTHY, str(exc) or f"GET {health_path} on {host}:{port} timed out"
        was_ready = instance.state is InstanceState.READY
        if probe is Probe.HEALTHY:
            instance.ever_ready = True
            try:
                if instance.info is None:
                    instance.info = await instance.framework.read_info(get, instance.spec)
                    await self._fill_version(instance)
                metrics = await get(instance.framework.metrics_path, {})
                if metrics.status == 200:
                    history = self._histories.setdefault(self._key(instance), UsageHistory(self._history_length))
                    point = history.add(instance.framework.read_metrics(metrics.body), utcnow())
                    self._write(UsageReading(self._series(self._key(instance)), point))
                else:
                    problem = f"GET {instance.framework.metrics_path} answered {metrics.status}"
            except (PortClosed, CantReachPort, TimeoutError) as exc:
                # A hiccup between the health check and the metrics; the next round reads them.
                problem = f"unable to read usage: {exc or type(exc).__name__}"
        instance.state = self._state_of(instance.container, probe, instance.ever_ready)
        if probe is Probe.PORT_CLOSED and self._in_container:
            message = USE_HOST_NETWORKING
        instance.message = message
        self._log_problem(instance, problem)
        if was_ready and instance.state is not InstanceState.READY:
            # It may have stopped: see what Docker says at the next round, not in a minute.
            self._discovery_due = True

    @staticmethod
    def _key(instance: _Instance) -> str:
        return instance_key(instance.container.source, instance.container.name)

    def _log_problem(self, instance: _Instance, problem: str | None) -> None:
        """Say what went wrong reading an instance, once each time that changes, so a log isn't
        flooded every round."""
        if problem == instance.problem:
            return
        name = instance.container.name
        if problem is not None:
            logger.warning("Server %s, instance %s (%s): %s", self.config.server_id, name, instance.state, problem)
        else:
            logger.warning("Server %s, instance %s: reading it again", self.config.server_id, name)
        instance.problem = problem

    async def _read_gpus(self, shell: ServerShell, retry: bool) -> None:
        # A server without nvidia-smi is asked again only when instances are looked for.
        if self._gpus is None and self._gpu_message is not None and not retry:
            return
        result = await shell.run(GPU_COMMAND)
        if result.exit_status == 0:
            self._gpus, self._gpu_message = parse_gpus(result.stdout), None
            at = utcnow()
            for gpu in self._gpus:
                self._write(GpuReading(self.config.server_uid, at, gpu.index, gpu.utilization, gpu.memory_used,
                                       gpu.memory_total, gpu.temperature))
            return
        self._gpus = None
        if result.exit_status == 127:
            self._gpu_message = NO_GPUS
        else:
            reason = next((line.strip() for line in (result.stderr + result.stdout).splitlines() if line.strip()), "")
            self._gpu_message = f"nvidia-smi failed: {reason}" if reason else NO_GPUS
        if "gpus" in self._hints:
            self._gpu_message = self._hints["gpus"]

    # Keeping history

    def _write(self, record: Record) -> None:
        if self._history is not None:
            self._history.write(record)

    def _series(self, key: str) -> SeriesRef:
        source, name = split_instance_key(key)
        return SeriesRef(self.config.server_uid, source, name)

    async def _resume(self) -> None:
        """Read back the states the last run stored, once. Until that works, state changes aren't
        written: tried again at each discovery."""
        if self._history is None or self._resumed:
            return
        try:
            point = await self._history.resume(self.config.server_uid)
        except Exception as exc:
            if not self._resume_failing:
                if isinstance(exc, HistoryUnavailable):
                    logger.warning("Server %s: the history store cannot answer, so state changes are not kept "
                                   "yet; trying again at the next discovery", self.config.server_id)
                else:
                    logger.exception("Server %s: unable to read its last states from the history store; "
                                     "trying again at the next discovery", self.config.server_id)
            self._resume_failing = True
            return
        self._resumed, self._resume_failing = True, False
        self._stored_server, self._stored = point.server_state, dict(point.instance_states)
        self._log_cursors = dict(point.log_cursors)
        self._record_server_state()

    def _record_server_state(self) -> None:
        """Write the server's state when it differs from the stored one.

        - Checking isn't a state of the server: nothing is written to or from it.
        - With nothing stored yet, the first state is only remembered.
        """
        if self._history is None or not self._resumed or self._state is WatchState.CHECKING:
            return
        state = str(self._state)
        if state == self._stored_server:
            return
        if self._stored_server is not None:
            self._write(StateChange(self.config.server_uid, None, utcnow(), self._stored_server, state, self._message))
        self._stored_server = state

    def _record_states(self) -> None:
        """Write each instance whose state differs from the stored one.

        - Not stored: first seen (from_state None).
        - Stored but gone from a source that was read: removed (to_state None).
        """
        if self._history is None or not self._resumed:
            return
        now = utcnow()
        for key, instance in self._instances.items():
            state = str(instance.state)
            if state != self._stored.get(key):
                self._write(StateChange(self.config.server_uid, self._series(key), now, self._stored.get(key), state,
                                        instance.message))
                self._stored[key] = state
        for key in [key for key in self._stored if key not in self._instances]:
            if split_instance_key(key)[0] in self._sources_read:
                self._write(StateChange(self.config.server_uid, self._series(key), now, self._stored.pop(key), None,
                                        None))

    # Reading output

    def _logs_due(self, shell: ServerShell) -> list[Callable[[], Awaitable[None]]]:
        """The calls that read the new output of each instance that's due, and store it.

        - Only with a persistent store, and once resume has said where the last run stopped.
        - Due: not read yet by this watch; running, and log_interval_seconds since the last read; or it
          left READY or its container stopped since the round before, so a crash's last lines are kept.
        """
        if self._history is None or not self._history.persistent or not self._resumed:
            return []
        for gone in [key for key in self._log_was if key not in self._instances]:
            for kept in (self._log_read_at, self._log_levels, self._log_was, self._log_messages):
                kept.pop(gone, None)
            self._log_failing.discard(gone)
        now = utcnow()
        interval = timedelta(seconds=self._settings.log_interval_seconds)
        due = []
        for key, instance in self._instances.items():
            running = instance.container.status == "running"
            ready = instance.state is InstanceState.READY
            last, was = self._log_read_at.get(key), self._log_was.get(key)
            stopped = was is not None and ((was[0] and not running) or (was[1] and not ready))
            if last is None or (running and now - last >= interval) or stopped:
                due.append(partial(self._read_log, shell, key, instance))
            self._log_was[key] = (running, ready)
        return due

    async def _read_log(self, shell: ServerShell, key: str, instance: _Instance) -> None:
        """One read. A read that times out fails alone: the round, and the server's state, go on."""
        try:
            await self._read_log_once(shell, key, instance)
        except TimeoutError:
            self._log_unreadable(key, CommandResult(-1, "", LOG_READ_TIMED_OUT), None)

    async def _read_log_once(self, shell: ServerShell, key: str, instance: _Instance) -> None:
        container = instance.container
        cursor = self._log_cursors.get(key)
        first = cursor is None or cursor.at is None
        lines = self._log_limits.first_read_lines if first else self._log_limits.lines_per_read
        journal = None
        if container.source is InstanceSource.DOCKER:
            if self._docker.prefix is None:
                return  # Docker can't be reached now: tried again next round
            args = docker_logs_args(container.name, cursor, container.started_at, lines)
            result = await run_docker(shell, self._docker, args, self.config.sudo_password)
            if result.exit_status != 0:
                self._log_unreadable(key, result, log_driver_problem(result, container.log_driver))
                return
            raw = new_lines(parse_docker_logs(result.stdout, result.stderr), cursor)
        else:
            if "journal" in self._hints:
                self._journal_message = self._hints["journal"]
                return
            after = cursor.journal if cursor else None
            since = cursor.at if cursor and cursor.at else container.started_at
            user = container.source is InstanceSource.SYSTEMD_USER
            result = await shell.run(journal_command(container.name, user, after, since,
                                                     self._log_limits.first_read_lines))
            if not user:
                username = self.config.hops[-1].username if self.config.hops else _local_user()
                problem = journal_problem(result.stderr, username)
                if problem is not None and self._in_container:
                    problem = JOURNAL_CONTAINER_HINT
                self._journal_message = NO_JOURNALCTL if result.exit_status == 127 else problem
            if result.exit_status != 0:
                if after is not None:
                    # The journal may have been rotated past the cursor: the next read goes by time.
                    self._log_cursors[key] = replace(cursor, journal=None)
                self._log_unreadable(key, result, None)
                return
            parsed, journal = parse_journal(result.stdout)
            # After journald's own cursor, every entry is new.
            raw = parsed if after is not None else new_lines(parsed, cursor)
        self._log_read_at[key] = utcnow()
        self._log_messages.pop(key, None)
        if key in self._log_failing:
            self._log_failing.discard(key)
            logger.warning("Server %s, instance %s: reading its output again", self.config.server_id,
                           container.name)
        if raw or (journal is not None and journal != (cursor.journal if cursor else None)):
            self._store_lines(key, instance, cursor, raw, journal)

    def _store_lines(self, key: str, instance: _Instance, cursor: LogCursor | None, raw: list[RawLine],
                     journal: str | None) -> None:
        cleaned = clean(raw, self._policy(instance, self.config.keep_request_logs), self._log_levels.get(key))
        if cleaned.lines:
            self._log_levels[key] = cleaned.lines[-1].level
        moved = advance(cursor, raw, journal)
        self._log_cursors[key] = moved
        self._write(LogLines(self._series(key), _numbered(cleaned.lines, cursor), moved))

    def _log_unreadable(self, key: str, result: CommandResult, message: str | None) -> None:
        """A failed read: shown when there's something to do about it, and logged once until a read works."""
        self._log_read_at[key] = utcnow()
        if message is not None:
            self._log_messages[key] = message
        if key not in self._log_failing:
            self._log_failing.add(key)
            reason = _first_line(result.stderr + result.stdout) or f"exit status {result.exit_status}"
            logger.warning("Server %s, instance %s: unable to read its output: %s", self.config.server_id,
                           split_instance_key(key)[1], reason)

    def _policy(self, instance: _Instance, keep_requests: bool) -> CleanPolicy:
        return CleanPolicy(keep_requests, (instance.spec.api_key,) if instance.spec.api_key else (), self._log_limits)

    async def _newest_output(self, shell: ServerShell, container: Container, lines: int, since: datetime | None = None,
                             until: datetime | None = None) -> list[RawLine] | None:
        """An instance's newest lines, oldest first. None when they can't be read."""
        if container.source is InstanceSource.DOCKER:
            if self._docker.prefix is None:
                return None
            args = docker_logs_args(container.name, None, since, lines, until)
            result = await run_docker(shell, self._docker, args, self.config.sudo_password)
            return parse_docker_logs(result.stdout, result.stderr) if result.exit_status == 0 else None
        if "journal" in self._hints:
            return None
        user = container.source is InstanceSource.SYSTEMD_USER
        result = await shell.run(journal_command(container.name, user, None, since, lines, until))
        return parse_journal(result.stdout)[0] if result.exit_status == 0 else None

    def _causes_due(self, shell: ServerShell) -> list[Callable[[], Awaitable[None]]]:
        """The calls that find out why an instance's run failed, for each run not read yet."""
        due = []
        for key, instance in self._instances.items():
            run, kept = _failed_run(instance), self._causes.get(key)
            if run is None:
                self._causes.pop(key, None)
            elif kept is None or kept[0] != run:
                due.append(partial(self._read_cause, shell, key, instance, run))
        return due

    async def _read_cause(self, shell: ServerShell, key: str, instance: _Instance, run: _FailedRun) -> None:
        """One read. What can't be read isn't kept, so the next discovery tries again."""
        since, until = (None, run.started_at) if run.before else (run.started_at, None)
        try:
            raw = await self._newest_output(shell, instance.container, self._log_limits.tail_lines, since, until)
        except TimeoutError:
            return
        if raw is None:
            return
        # Request lines are only read here, never shown: they tell which errors it survived.
        lines = clean(raw, self._policy(instance, True)).lines
        framework = instance.framework
        self._causes[key] = (run, framework.cause(_since_healthy(lines, framework.health_path)))

    async def tail(self, key: str, lines: int) -> list[LogLine]:
        """The instance's newest `lines` lines of output, cleaned, oldest first: read through the open
        connection, not stored.

        - One read serves every ask for log_tail_seconds, so a page polling it runs few commands.
        - [] while not connected, for an instance not found, or when the output can't be read.
        """
        loop = asyncio.get_running_loop()
        cached = self._tails.get(key)
        if cached is not None and cached[0] == lines and loop.time() - cached[1] < self._log_limits.tail_seconds:
            return cached[2]
        shell, instance = self._shell, self._instances.get(key)
        if shell is None or instance is None:
            return []
        try:
            raw = await self._newest_output(shell, instance.container, lines) or []
        except (asyncssh.Error, OSError, TimeoutError):
            return []
        policy = self._policy(instance, self.config.keep_request_logs)
        # A journald entry of several lines counts once in -n: keep the newest `lines` lines.
        tailed = list(_numbered(clean(raw[-lines:], policy).lines, None))
        self._tails[key] = (lines, loop.time(), tailed)
        return tailed

    # Testing an instance

    async def test(self, key: str) -> InstanceTestRead | None:
        """Ask the instance's model one tiny question, and say what came of it. None for an instance not found.

        - Raises NotTestable while not connected, and for an instance that isn't ready.
        - One test at a time runs per run of an instance: whoever asks meanwhile gets that test's result.
        """
        shell, instance = self._shell, self._instances.get(key)
        if shell is None:
            raise NotTestable("vservx is not connected to this server.")
        if instance is None:
            return None
        if instance.state is not InstanceState.READY:
            state = instance.state.replace("_", " ")
            raise NotTestable(f"Only a ready instance can be tested. This instance is {state}.")
        run = (key, instance.container.id, instance.container.started_at)
        running = self._tests.get(run)
        if running is None:
            running = self._tests[run] = asyncio.create_task(self._ask(shell, key, instance))
            running.add_done_callback(lambda _: self._tests.pop(run, None))
        # Shielded: one person leaving doesn't end it for the others.
        return await asyncio.shield(running)

    async def _ask(self, shell: ServerShell, key: str, instance: _Instance) -> InstanceTestRead:
        began, spec, info = utcnow(), instance.spec, instance.info

        def usage() -> list[UsagePoint]:
            history = self._histories.get(key)
            return [point for point in history.points if point.at > began] if history else []

        host, port = target(instance.container, spec.port, spec.host)
        return await ask(shell, host, port, instance.framework, (info.model if info else None) or spec.model,
                         spec.api_key, usage, self._settings.instance_test_timeout_seconds,
                         self._settings.instance_test_max_tokens)

    # Reading back

    def _instance_read(self, instance: _Instance) -> WatchedInstanceRead:
        container, spec, info = instance.container, instance.spec, instance.info
        key = self._key(instance)
        history = self._histories.get(key)
        latest = history.latest if history else None
        target = self._target(instance)
        # Kept for a run that's over, until the next discovery drops it.
        run, cause = self._causes.get(key, (None, None))
        if cause is not None and run != _failed_run(instance):
            cause = None
        return WatchedInstanceRead(
            name=container.name,
            source=container.source,
            framework=instance.framework.name,
            state=instance.state,
            message=instance.message,
            image=container.image,
            model=(info.model if info and info.model else None) or spec.model,
            port=spec.port,
            max_model_len=spec.max_model_len or (info.max_model_len if info else None),
            version=info.version if info else None,
            gpus=container.gpus,
            started_at=container.started_at,
            finished_at=container.finished_at,
            exit_code=container.exit_code,
            oom_killed=container.oom_killed,
            restart_count=container.restart_count,
            usage=usage_read(latest) if latest and instance.state is InstanceState.READY else None,
            running_trend=[point.running for point in history.points] if history else [],
            changed_at=self._changed_at.get(key),
            log_message=self._log_messages.get(key),
            container_id=container.id,
            actions=actions_for(target),
            redeploy_message=target.compose if isinstance(target.compose, str) else None,
            cause=CauseRead(text=cause.text, line=cause.line) if cause is not None else None,
        )

    def view(self) -> ServerWatchRead:
        instances = sorted(self._instances.values(), key=lambda instance: instance.container.name)
        gpus = None
        if self._gpus is not None:
            users = gpu_users(self._gpus, [instance.container for instance in instances])
            gpus = [GpuRead(index=gpu.index, name=gpu.name, utilization_percent=gpu.utilization,
                            memory_used_mib=gpu.memory_used, memory_total_mib=gpu.memory_total,
                            temperature_c=gpu.temperature, instances=users.get(gpu.index, []))
                    for gpu in self._gpus]
        since = utcnow() - timedelta(days=REMOVED_ROW_DAYS)
        removed = [row for row in self._removed
                   if row.removed_at >= since and instance_key(row.source, row.name) not in self._instances]
        return ServerWatchRead(
            server_id=self.config.server_id, state=self._state, since=self._since, message=self._message,
            docker=self._docker.status, docker_message=self._docker.message,
            systemd=self._systemd, systemd_message=self._systemd_message,
            found_at=self._found_at, read_at=self._read_at,
            instances=[self._instance_read(instance) for instance in instances],
            removed=removed,
            gpus=gpus, gpu_message=self._gpu_message,
            usage_interval_seconds=self._settings.usage_interval_seconds,
            history_minutes=self._settings.history_minutes,
            log_message=self._journal_message,
        )

    def summary(self) -> WatchSummaryRead:
        counts = Counter(instance.state for instance in self._instances.values())
        return WatchSummaryRead(server_id=self.config.server_id, state=self._state, since=self._since,
                                docker=self._docker.status, counts=dict(counts))
