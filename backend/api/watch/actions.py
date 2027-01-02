"""Starting, stopping, restarting, force killing and redeploying an instance: what each state offers, the
commands that do it, and what to say when they fail."""

import asyncio
import contextlib
import shlex
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import asyncssh

from api.config import Settings
from api.enums import DockerStatus, InstanceAction, InstanceSource, InstanceState
from api.history.clean import mask, strip_ansi
from api.watch.docker import SUDO_NEEDS_TTY, SUDO_PASSWORD_REJECTED, DockerAccess, run_docker
from api.watch.frameworks import Container
from api.watch.shell import CommandResult, ServerShell
from api.watch.systemd import needs_reload_command, safe_unit

if TYPE_CHECKING:
    from api.watch.compose import ComposeSource

LOST = "The connection to the server was lost. The action may still finish."
NO_MESSAGE = "The action failed without a message."
UNEXPECTED = "vservx encountered an error. Its log contains the details."
NO_DOCKER = "vservx is unable to run docker on this server."
SYSTEMD_NEEDS_SUDO = ("This server needs sudo to control system services. Add the sudo password in the server's "
                      "settings, or allow the command in sudoers.")

# What systemctl prints, in lower case, when it did nothing because this user may not.
_REFUSED = ("authentication required", "access denied", "permission denied", "not permitted", "polkit")

_RUNNING = (InstanceAction.RESTART, InstanceAction.STOP, InstanceAction.KILL)
_OFFERED = {
    InstanceState.READY: _RUNNING,
    InstanceState.STARTING: _RUNNING,
    InstanceState.NOT_RESPONDING: _RUNNING,
    InstanceState.UNREACHABLE: _RUNNING,
    InstanceState.PAUSED: _RUNNING,
    # Docker or systemd is restarting it already.
    InstanceState.RESTARTING: (InstanceAction.STOP, InstanceAction.KILL),
    InstanceState.STOPPED: (InstanceAction.START,),
    InstanceState.CRASHED: (InstanceAction.START,),
}


@dataclass
class SudoState:
    password: str | None = field(repr=False)
    # Not tried again after a refusal: repeated wrong sudo passwords can lock the account.
    rejected: bool = False
    # Until sudo has taken it once, only one command at a time tries it, for the same reason.
    accepted: bool = False
    first_try: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)


@dataclass(frozen=True)
class ActionHost:
    """The server an action runs on, as the watch reaches it now."""

    shell: ServerShell
    docker: DockerAccess
    sudo: SudoState


@dataclass(frozen=True)
class ActionTarget:
    """The instance an action is for, as the watch last found it."""

    container: Container
    state: InstanceState
    # What a redeploy uses, or why it can't. None for a systemd service, which redeploys from its unit file.
    compose: "ComposeSource | str | None"
    # Masked wherever they appear in output.
    secrets: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str | None = None
    # The command may still finish on the server.
    unsettled: bool = False


def offered(state: InstanceState, can_redeploy: bool) -> list[InstanceAction]:
    """The actions an instance in this state can take."""
    return [*_OFFERED[state], *([InstanceAction.REDEPLOY] if can_redeploy else [])]


def actions_for(target: ActionTarget) -> list[InstanceAction]:
    """What vservx can do to this instance now."""
    container = target.container
    if container.source is not InstanceSource.DOCKER:
        if not safe_unit(container.name):
            return []
        # It reads Stopped, but vLLM may still hold its GPU.
        if container.status == "stopping":
            return [InstanceAction.KILL]
    return offered(target.state, can_redeploy=not isinstance(target.compose, str))


def failure_text(result: CommandResult, secrets: Sequence[str], lines: int) -> str:
    """The last lines a failed command printed, with secrets masked."""
    text = mask(strip_ansi(f"{result.stderr}\n{result.stdout}"), secrets)
    kept = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(kept[-lines:]).strip() or NO_MESSAGE


async def attempt(command: Awaitable[CommandResult], limit: float) -> CommandResult | Outcome:
    """The command's result, or how the action ends when the server didn't give one. `limit` is what the
    message calls its time limit."""
    try:
        result = await command
    except TimeoutError:
        return Outcome(False, f"Still running after {limit:g} seconds. The action may still finish.", unsettled=True)
    except asyncssh.ChannelOpenError as exc:
        # The command never started.
        return Outcome(False, f"Unable to start the command: {exc.reason}")
    except (asyncssh.Error, OSError):
        return Outcome(False, LOST, unsettled=True)
    return Outcome(False, LOST, unsettled=True) if result.exit_status == -1 else result


async def run_action(host: ActionHost, target: ActionTarget, action: InstanceAction, settings: Settings) -> Outcome:
    """Run the action's commands, one after another, and wait for them up to its time limit. The first that
    fails ends it. A container's redeploy has its own way: compose.redeploy."""
    container = target.container
    limit = (settings.redeploy_timeout_seconds if action is InstanceAction.REDEPLOY
             else settings.action_timeout_seconds)
    clock = asyncio.get_running_loop().time
    deadline = clock() + limit
    # Force killing a unit, once its stop was accepted: that goes on by itself, whatever becomes of the kill.
    stopping = False
    for args in _commands(container, action):
        if container.source is InstanceSource.DOCKER:
            if host.docker.prefix is None:
                return Outcome(False, host.docker.message or NO_DOCKER)
            command = run_docker(host.shell, host.docker, args, host.sudo.password, deadline - clock())
        else:
            user = container.source is InstanceSource.SYSTEMD_USER
            command = run_systemctl(host, args, user, deadline - clock())
        result = await attempt(command, limit)
        if isinstance(result, Outcome):
            return replace(result, unsettled=result.unsettled or stopping)
        if result.exit_status != 0:
            if stopping and "not loaded" in result.stderr:
                break  # it has stopped already
            return Outcome(False, failure_text(result, target.secrets, settings.action_output_lines),
                           unsettled=stopping)
        stopping = action is InstanceAction.KILL
    return Outcome(True)


def _commands(container: Container, action: InstanceAction) -> list[str]:
    """What to give docker or systemctl, in order.

    - A container goes by its full ID: another one that took its name is never touched.
    - Force killing a unit stops it first, without waiting, so its Restart= doesn't bring it back.
    - Redeploying a unit has systemd read its file again before the restart.
    """
    if container.source is InstanceSource.DOCKER:
        return [f"{action.value} -- {shlex.quote(container.id)}"]
    unit = shlex.quote(container.name)
    if action is InstanceAction.KILL:
        return [f"stop --no-block -- {unit}", f"kill -s SIGKILL -- {unit}"]
    if action is InstanceAction.REDEPLOY:
        return ["daemon-reload", f"restart -- {unit}"]
    return [f"{action.value} -- {unit}"]


async def run_systemctl(host: ActionHost, args: str, user: bool, timeout: float) -> CommandResult:
    """`systemctl <args>`: plainly, then through sudo without a password, then through sudo with one.

    - Only a refusal moves on to the next way, so nothing runs twice.
    - The signed-in user's own services (`user`) never need sudo.
    - A rejected password isn't tried again.
    """
    if user:
        return await host.shell.run(f"LC_ALL=C systemctl --user --no-ask-password {args}", None, timeout)
    command = f"systemctl --no-ask-password {args}"
    plain = await host.shell.run(f"LC_ALL=C {command}", None, timeout)
    if plain.exit_status == 0 or not any(text in plain.stderr.lower() for text in _REFUSED):
        return plain
    no_password = await host.shell.run(f"LC_ALL=C sudo -n {command}", None, timeout)
    if "must have a tty" in no_password.stderr:
        return CommandResult(1, "", SUDO_NEEDS_TTY)
    if no_password.exit_status == 0 or "password is required" not in no_password.stderr:
        return no_password
    if host.sudo.password is None:
        return CommandResult(1, "", SYSTEMD_NEEDS_SUDO)
    async with contextlib.nullcontext() if host.sudo.accepted else host.sudo.first_try:
        if host.sudo.rejected or host.docker.status is DockerStatus.SUDO_PASSWORD_REJECTED:
            return CommandResult(1, "", SUDO_PASSWORD_REJECTED)
        with_password = await host.shell.run(f"LC_ALL=C sudo -S -p '' {command}", host.sudo.password + "\n", timeout)
        host.sudo.rejected = with_password.exit_status != 0 and any(
            text in with_password.stderr for text in ("incorrect password", "Sorry, try again"))
        # A lost connection (-1) says nothing about the password.
        host.sudo.accepted = not host.sudo.rejected and with_password.exit_status != -1
    return CommandResult(1, "", SUDO_PASSWORD_REJECTED) if host.sudo.rejected else with_password


async def unit_changed(host: ActionHost, container: Container) -> bool | None:
    """Whether the unit's file changed since systemd loaded it; None when systemd doesn't say."""
    user = container.source is InstanceSource.SYSTEMD_USER
    result = await host.shell.run(needs_reload_command(container.name, user))
    return {"NeedDaemonReload=yes": True, "NeedDaemonReload=no": False}.get(result.stdout.strip())
