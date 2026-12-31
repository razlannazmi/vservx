"""Starting, stopping, restarting and force killing an instance: what each state offers, the command
that does it, and what to say when it fails."""

import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field

import asyncssh

from api.config import Settings
from api.enums import InstanceAction, InstanceSource, InstanceState
from api.history.clean import mask, strip_ansi
from api.watch.docker import DockerAccess, ImageDefaults, run_docker
from api.watch.frameworks import Container
from api.watch.shell import CommandResult, ServerShell

LOST = "The connection to the server was lost; it may yet finish."
NO_MESSAGE = "It failed without a message."
NO_DOCKER = "vservx can't run docker on this server."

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
    # None when the image's own settings aren't known.
    image: ImageDefaults | None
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


def actions_for(container: Container, state: InstanceState) -> list[InstanceAction]:
    """What vservx can do to this instance now. Only Docker containers can be acted on."""
    return offered(state, can_redeploy=False) if container.source is InstanceSource.DOCKER else []


def failure_text(result: CommandResult, secrets: Sequence[str], lines: int) -> str:
    """The last lines a failed command printed, with secrets masked."""
    text = mask(strip_ansi(f"{result.stderr}\n{result.stdout}"), secrets)
    kept = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(kept[-lines:]) or NO_MESSAGE


async def run_action(host: ActionHost, target: ActionTarget, action: InstanceAction, settings: Settings) -> Outcome:
    """Run the action and wait for it, up to its time limit."""
    limit = settings.action_timeout_seconds
    try:
        result = await _docker(host, target, action, limit)
    except TimeoutError:
        return Outcome(False, f"Still running after {limit:g} seconds; it may yet finish.", unsettled=True)
    except asyncssh.ChannelOpenError as exc:
        # The command never started.
        return Outcome(False, f"Couldn't start the command: {exc.reason}")
    except (asyncssh.Error, OSError):
        return Outcome(False, LOST, unsettled=True)
    if result is None:
        return Outcome(False, host.docker.message or NO_DOCKER)
    if result.exit_status == -1:
        return Outcome(False, LOST, unsettled=True)
    if result.exit_status != 0:
        return Outcome(False, failure_text(result, target.secrets, settings.action_output_lines))
    return Outcome(True)


async def _docker(host: ActionHost, target: ActionTarget, action: InstanceAction, limit: float) -> CommandResult | None:
    """`docker <action>` on the container, by its full ID: another container that took its name is never
    touched. None when docker can't be run here."""
    if host.docker.prefix is None:
        return None
    return await run_docker(host.shell, host.docker, f"{action.value} -- {shlex.quote(target.container.id)}",
                            host.sudo.password, limit)
