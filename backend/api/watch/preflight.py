"""The checks before a start, restart or redeploy: the port, the GPU memory and the model.

- They only read, they warn, and they never block: a check that can't be made says why.
- They run side by side within one time limit, and one that fails or is slow leaves the others.
"""

import asyncio
import ipaddress
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace

import asyncssh

from api.config import Settings
from api.enums import InstanceAction, InstanceSource, PreflightKind, PreflightResult
from api.schemas.action import PreflightCheckRead
from api.watch import compose, systemd
from api.watch.actions import NO_DOCKER, UNEXPECTED, ActionHost
from api.watch.docker import ImageDefaults
from api.watch.frameworks import Container, Framework, Planned, StartNeeds
from api.watch.gpu_memory import (
    MEMORY_COMMAND,
    PROCESSES_COMMAND,
    check_memory,
    parse_gpu_processes,
    parse_memory,
)
from api.watch.model_cache import ContainerFiles, ServerFiles, find_model
from api.watch.planned import from_compose, from_container, from_unit
from api.watch.ports import LISTENERS_COMMAND, Address, Neighbour, check_ports, parse_listeners
from api.watch.shell import CommandResult, CommandRunner, answered

logger = logging.getLogger(__name__)

# Commands at the same moment. sshd allows 10 per connection by default (MaxSessions), and the watch uses it too.
AT_ONCE = 3

TOO_SLOW = "The server did not answer in time."
UNIT_CHANGED = "The unit file changed since systemd loaded it."
NO_SETTINGS = "vservx was unable to read the compose file's settings."
NO_LISTENERS = "vservx was unable to read which ports are in use."
NO_NVIDIA_SMI = "nvidia-smi is not available on this server."


class CantPlan(Exception):
    """What the instance would start with can't be read; str(exc) says why, for people."""


@dataclass(frozen=True)
class Watched:
    """An instance as the watch last found it."""

    container: Container
    framework: Framework
    # The version it says it runs; None until it has answered.
    version: str | None
    # Its image's own settings; None when they aren't known.
    image: ImageDefaults | None


# A paused container keeps its port and its memory.
_HOLDING = frozenset({"running", "paused"})


class _Limited:
    """The server's shell, with at most AT_ONCE commands at a time."""

    def __init__(self, shell: CommandRunner) -> None:
        self._shell, self._slots = shell, asyncio.Semaphore(AT_ONCE)

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        async with self._slots:
            return await self._shell.run(command, stdin, timeout)


def _unknown(kind: PreflightKind, text: str) -> PreflightCheckRead:
    return PreflightCheckRead(kind=kind, result=PreflightResult.NOT_CHECKED, text=text)


def _all_unknown(text: str) -> list[PreflightCheckRead]:
    return [_unknown(kind, text) for kind in PreflightKind]


async def preflight(host: ActionHost, action: InstanceAction, key: str, watched: Mapping[str, Watched],
                    source: compose.ComposeSource | None, version: str | None,
                    settings: Settings) -> list[PreflightCheckRead]:
    """What would make the action's start fail, in the order it's shown.

    - `source`: for a compose redeploy, where its files are.
    - `version`: the one the instance ran last, for when it isn't running.
    - Raises CantPlan, or like the shell when the connection is lost.
    """
    deadline = asyncio.get_running_loop().time() + settings.preflight_timeout_seconds
    host = replace(host, shell=_Limited(host.shell))  # type: ignore[arg-type]
    own = watched[key]
    try:
        async with asyncio.timeout_at(deadline):
            planned = await _plan(host, action, own, source)
    except TimeoutError:
        return _all_unknown(TOO_SLOW)
    except (CantPlan, asyncssh.Error, OSError):
        raise
    except Exception:
        logger.exception("Instance %s: reading what it would start with failed", own.container.name)
        return _all_unknown(UNEXPECTED)
    if isinstance(planned, str):
        return _all_unknown(planned)
    known = own.version or version
    needs = own.framework.needs(planned, known if planned.image == own.container.image else None)
    replaced = _replaced(key, watched, redeploys_service=source is not None) if action is not InstanceAction.START else {}
    return await _run_checks(host, _Start(own.container, planned, needs, source is not None), replaced, watched, deadline)


async def _plan(host: ActionHost, action: InstanceAction, own: Watched,
                source: compose.ComposeSource | None) -> Planned | str:
    """What the instance will start with, or why no check can be made."""
    container = own.container
    if container.source is not InstanceSource.DOCKER:
        command = systemd.settings_command(container.name, container.source is InstanceSource.SYSTEMD_USER)
        planned, changed = from_unit(container, answered(await host.shell.run(command)).stdout)
        return UNIT_CHANGED if changed and action is InstanceAction.REDEPLOY else planned
    if host.docker.prefix is None:
        raise CantPlan(host.docker.message or NO_DOCKER)
    current = from_container(container)
    if source is None:
        return current
    text, problem = await compose.service_settings(host, source)
    if problem is not None:
        raise CantPlan(problem)
    return from_compose(text, source.project, current, own.image) or NO_SETTINGS


def _replaced(key: str, watched: Mapping[str, Watched], redeploys_service: bool) -> dict[str, Watched]:
    """The containers whose port and memory the action gives back: the instance's own, and with a compose
    redeploy its service's others."""
    service = compose.service_of(watched[key].container) if redeploys_service else None
    return {each: other for each, other in watched.items() if other.container.status in _HOLDING
            and (each == key or (service is not None and compose.service_of(other.container) == service))}


def _listens(planned: Planned, needs: StartNeeds) -> tuple[Address, ...]:
    """The server's ports it takes. None for an instance on the host's network whose port isn't known."""
    if not planned.host_network:
        return planned.published
    return ((_address(needs.host), needs.port),) if needs.port is not None else ()


def _address(host: str | None) -> str:
    """The IP address a --host stands for; "" for every address, and for a name that isn't known here."""
    if host == "localhost":
        return "127.0.0.1"
    try:
        return str(ipaddress.ip_address(host or ""))
    except ValueError:
        return ""


def _owner(key: str, container: Container) -> str:
    """How gpu_memory names who a process belongs to."""
    return container.id or key


@dataclass(frozen=True)
class _Start:
    """The start to check. `container` is the one there is now."""

    container: Container
    planned: Planned
    needs: StartNeeds
    replaces_container: bool


async def _run_checks(host: ActionHost, start: _Start, replaced: Mapping[str, Watched], watched: Mapping[str, Watched],
                      deadline: float) -> list[PreflightCheckRead]:
    planned, needs = start.planned, start.needs
    # Set once the model check is over, for the memory check.
    weights: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()

    async def ports() -> PreflightCheckRead:
        if planned.host_network and needs.port is None:
            return _unknown(PreflightKind.PORT, needs.port_unknown or "")
        listeners = parse_listeners(answered(await host.shell.run(LISTENERS_COMMAND)).stdout)
        if not listeners:
            # The sign-in itself came through a port that listens.
            return _unknown(PreflightKind.PORT, NO_LISTENERS)
        held: list[Address] = []
        neighbours = []
        for key, each in watched.items():
            if each.container.status not in _HOLDING:
                continue
            runs = from_container(each.container)
            runs_with = each.framework.needs(runs, None)
            taken = _listens(runs, runs_with)
            if key not in replaced:
                neighbours.append(Neighbour(each.container.name, taken, runs.host_network))
            elif runs.host_network and not taken:
                # Its own port would read as another program's.
                return _unknown(PreflightKind.PORT, runs_with.port_unknown or "")
            held += taken if key in replaced else ()
        return check_ports(_listens(planned, needs), held, listeners, neighbours, planned.host_network)

    async def memory() -> PreflightCheckRead:
        gpus, processes = await asyncio.gather(host.shell.run(MEMORY_COMMAND), host.shell.run(PROCESSES_COMMAND))
        if answered(gpus).exit_status == 127:
            return _unknown(PreflightKind.GPU_MEMORY, NO_NVIDIA_SMI)
        found = parse_memory(gpus.stdout)
        if gpus.exit_status != 0 or not found:
            said = next(filter(None, map(str.strip, f"{gpus.stderr}\n{gpus.stdout}".splitlines())), "it found no GPU.")
            return _unknown(PreflightKind.GPU_MEMORY, f"nvidia-smi failed: {said}")
        return check_memory(
            found, parse_gpu_processes(answered(processes).stdout), planned, needs,
            [_owner(key, each.container) for key, each in replaced.items()],
            {_owner(key, each.container): each.container.name for key, each in watched.items()},
            await weights if needs.memory_share is None else None)

    async def model() -> PreflightCheckRead:
        size = None
        try:
            own = start.container
            check, size = await find_model(
                planned, needs, ServerFiles(host.shell),
                ContainerFiles(host, own.id) if own.source is InstanceSource.DOCKER else None,
                from_container(own) if start.replaces_container else None)
            return check
        finally:
            # Out of time, the memory check has stopped waiting for it already.
            if not weights.done():
                weights.set_result(size)

    checks: dict[PreflightKind, Callable[[], Awaitable[PreflightCheckRead]]] = {
        PreflightKind.PORT: ports, PreflightKind.GPU_MEMORY: memory, PreflightKind.MODEL: model}
    if not planned.host_network and not planned.published:
        del checks[PreflightKind.PORT]
    tasks = [asyncio.create_task(_within(deadline, kind, check, start.container.name)) for kind, check in checks.items()]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        # When one lost the connection, the others have nothing left to read.
        for task in tasks:
            task.cancel()


async def _within(deadline: float, kind: PreflightKind, check: Callable[[], Awaitable[PreflightCheckRead]],
                  name: str) -> PreflightCheckRead:
    try:
        async with asyncio.timeout_at(deadline):
            return await check()
    except TimeoutError:
        return _unknown(kind, TOO_SLOW)
    except (asyncssh.Error, OSError):
        raise
    except Exception:
        logger.exception("Instance %s: the %s check encountered an error", name, kind)
        return _unknown(kind, UNEXPECTED)
