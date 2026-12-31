"""Running actions on instances: who may start one now, one at a time per instance, in the background,
and recorded in the database and the audit.

- The database row is written before the command runs, so an action always leaves a trace.
- "Done" means the command worked and the instance has been looked at again.
"""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime

import asyncssh
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.config import Settings
from api.db.base import utcnow
from api.enums import ActionResult, ActionsOff, InstanceAction, InstanceSource, ServerKind, WatchState
from api.history.types import AuditEntry, HistoryStore
from api.models import ActionHistory, Instance, Server, User
from api.schemas.action import ActionAsk, ActionRead, RedeployCheckRead
from api.watch import local
from api.watch.actions import NO_DOCKER_REDEPLOY, ActionTarget, Outcome, actions_for, run_action, unit_changed
from api.watch.frameworks import instance_key
from api.watch.server import ServerWatch
from api.watch.watcher import Watcher

logger = logging.getLogger(__name__)

LABELS = {
    InstanceAction.START: "Start",
    InstanceAction.STOP: "Stop",
    InstanceAction.RESTART: "Restart",
    InstanceAction.KILL: "Force kill",
    InstanceAction.REDEPLOY: "Redeploy",
}
_OFF = {
    ActionsOff.DISABLED: "Actions are turned off in vservx's settings (VSERVX_ACTIONS_ENABLED).",
    ActionsOff.READ_ONLY: "vservx runs in a container with read-only access to this machine.",
    ActionsOff.NOT_ALLOWED: "Actions are off for this server.",
    ActionsOff.NOT_CONNECTED: "vservx isn't connected to this server.",
}
REPLACED = "This instance was replaced since you opened it. Look again and retry."
CHANGED = "It changed before the action could run. Look again and retry."
CANT_READ = "vservx couldn't read the server again, so nothing was changed."
CANT_CHECK = "vservx couldn't read the server. Try again."
UNEXPECTED = "vservx hit an error; its log says more."


class ActionRefused(Exception):
    """The action can't be started now; str(exc) says why, for people."""


class InstanceNotWatched(Exception):
    """vservx doesn't see that instance on the server."""


def actions_off(server: Server, state: WatchState, settings: Settings) -> ActionsOff | None:
    """Why none of the server's instances offers an action, or None when they do."""
    if not settings.actions_enabled:
        return ActionsOff.DISABLED
    if server.kind is ServerKind.THIS_MACHINE and local.in_container():
        return ActionsOff.READ_ONLY
    if not server.allow_actions:
        return ActionsOff.NOT_ALLOWED
    return None if state is WatchState.CONNECTED else ActionsOff.NOT_CONNECTED


@dataclass
class _Run:
    """One action being carried out."""

    server_id: int
    server_uid: str
    key: str
    ask: ActionAsk
    read: ActionRead
    entry: AuditEntry
    row_id: int = 0
    # What the row's detail starts with when no instance row could be linked.
    unlinked_name: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)


class ActionRunner:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, watcher: Watcher,
                 history: HistoryStore) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._watcher = watcher
        self._history = history
        # By (server uid, instance_key): a deleted server's id can be given to a new one, its uid can't.
        self._running: dict[tuple[str, str], _Run] = {}
        self._ended: dict[tuple[str, str], ActionRead] = {}

    async def start(self) -> None:
        """Mark what the last run of vservx left running: nobody waits for it any more."""
        async with self._sessionmaker() as session:
            await session.execute(
                update(ActionHistory)
                .where(ActionHistory.action.like("instance.%"), ActionHistory.result == ActionResult.RUNNING)
                .values(result=ActionResult.INTERRUPTED))
            await session.commit()

    async def stop(self) -> None:
        tasks = [run.task for run in self._running.values() if run.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._running.clear()

    def off(self, server: Server, state: WatchState) -> ActionsOff | None:
        return actions_off(server, state, self._settings)

    def latest(self, server_uid: str) -> list[ActionRead]:
        """Each instance's running action, or else the last one that ended, newest first."""
        reads = self._ended | {slot: run.read for slot, run in self._running.items()}
        return sorted((read for (uid, _), read in reads.items() if uid == server_uid),
                      key=lambda read: read.started_at, reverse=True)

    async def run(self, server: Server, user: User, source: InstanceSource, name: str, action: InstanceAction,
                  ask: ActionAsk, entry: AuditEntry) -> ActionRead:
        """Start the action in the background and return at once. `entry` is its audit entry; its time and
        result are filled in when it ends. Raises ActionRefused or InstanceNotWatched."""
        key = instance_key(source, name)
        slot = (server.uid, key)
        _, target = self._find(server, key)
        if (other := self._running.get(slot)) is not None:
            raise ActionRefused(f"{LABELS[other.read.action]} is already running on this instance, "
                                f"started by {other.read.by}.")
        if target.container.id != ask.container_id:
            raise ActionRefused(REPLACED)
        self._require_offered(target, action)
        # Claimed before the first await, so two requests can't both get here.
        run = _Run(server.id, server.uid, key, ask,
                   ActionRead(source=source, name=name, action=action, by=user.name, started_at=utcnow(),
                              result=ActionResult.RUNNING), entry)
        self._running[slot] = run
        try:
            await self._insert_row(run, user.id)
        except BaseException:
            del self._running[slot]
            raise
        run.task = asyncio.create_task(self._carry_out(run), name=f"action-{action}-{run.row_id}")
        return run.read

    async def check(self, server: Server, source: InstanceSource, name: str) -> RedeployCheckRead:
        """What redeploying the instance would do now. Raises like `run`."""
        watch, target = self._find(server, instance_key(source, name))
        self._require_offered(target, InstanceAction.REDEPLOY)
        host = watch.action_host()
        if host is None:
            raise ActionRefused(_OFF[ActionsOff.NOT_CONNECTED])
        try:
            return RedeployCheckRead(unit_changed=await unit_changed(host, target.container))
        except (TimeoutError, asyncssh.Error, OSError):
            raise ActionRefused(CANT_CHECK) from None

    def _find(self, server: Server, key: str) -> tuple[ServerWatch, ActionTarget]:
        """The instance, on a server whose actions are on."""
        if off := self.off(server, self._watcher.summary(server.id).state):
            raise ActionRefused(_OFF[off])
        watch = self._watch(server.id, server.uid)
        target = watch.action_target(key) if watch is not None else None
        if watch is None or target is None:
            raise InstanceNotWatched
        return watch, target

    @staticmethod
    def _require_offered(target: ActionTarget, action: InstanceAction) -> None:
        if action is InstanceAction.REDEPLOY and target.container.source is InstanceSource.DOCKER:
            raise ActionRefused(NO_DOCKER_REDEPLOY)
        if action not in actions_for(target.container, target.state):
            raise ActionRefused(f"{LABELS[action]} isn't possible while the instance is "
                                f"{target.state.replace('_', ' ')}.")

    def _watch(self, server_id: int, server_uid: str) -> ServerWatch | None:
        watch = self._watcher.watch(server_id)
        return watch if watch is not None and watch.config.server_uid == server_uid else None

    async def _insert_row(self, run: _Run, user_id: int) -> None:
        async with self._sessionmaker() as session:
            instance_id = await session.scalar(select(Instance.id).where(
                Instance.server_id == run.server_id, Instance.source == run.read.source,
                Instance.name == run.read.name))
            run.unlinked_name = run.read.name if instance_id is None else None
            row = ActionHistory(created_at=run.read.started_at, user_id=user_id, server_id=run.server_id,
                                instance_id=instance_id, action=f"instance.{run.read.action}",
                                result=ActionResult.RUNNING, detail=run.unlinked_name)
            session.add(row)
            await session.commit()
            run.row_id = row.id

    async def _carry_out(self, run: _Run) -> None:
        try:
            outcome = await self._act(run)
        except asyncio.CancelledError:
            # vservx is stopping. The row is marked at the next start, as it is after a crash of vservx.
            self._audit(run, utcnow(), ActionResult.INTERRUPTED)
            raise
        except Exception:
            logger.exception("Server %s, instance %s: %s hit an error", run.server_id, run.read.name, run.read.action)
            outcome = Outcome(False, UNEXPECTED)
        ended = run.read.model_copy(update={
            "ended_at": utcnow(), "message": outcome.message,
            "result": ActionResult.OK if outcome.ok else ActionResult.FAILED})
        await self._record(run, ended)
        # Shown as ended only now, so a finished action never stands beside the state from before it.
        try:
            if (watch := self._watch(run.server_id, run.server_uid)) is not None:
                await watch.look_again()
        finally:
            slot = (run.server_uid, run.key)
            self._ended[slot] = ended
            del self._running[slot]

    async def _act(self, run: _Run) -> Outcome:
        action, key = run.read.action, run.key
        watch = self._watch(run.server_id, run.server_uid)
        if action is not InstanceAction.START:
            # What's about to end: its launch settings are saved first, and a redeploy's output, which goes
            # with its container.
            redeploy = action is InstanceAction.REDEPLOY
            seen = watch is not None and await watch.look_again(reread_logs=key if redeploy else None)
            if redeploy and not seen:
                return Outcome(False, CANT_READ)
        # The switch may have been turned off since this was asked for, or the server deleted.
        if off := await self._off_now(run):
            return Outcome(False, _OFF[off])
        watch = self._watch(run.server_id, run.server_uid)
        host = watch.action_host() if watch is not None else None
        if watch is None or host is None:
            return Outcome(False, _OFF[ActionsOff.NOT_CONNECTED])
        target = watch.action_target(key)
        if (target is None or target.container.id != run.ask.container_id
                or action not in actions_for(target.container, target.state)):
            return Outcome(False, CHANGED)
        ending = watch.ending(key) if action is not InstanceAction.START else None
        outcome = await run_action(host, target, action, self._settings)
        if ending is not None:
            watch.ended(key, ending, outcome, stays_down=action in (InstanceAction.STOP, InstanceAction.KILL))
        return outcome

    async def _off_now(self, run: _Run) -> ActionsOff | None:
        async with self._sessionmaker() as session:
            server = await session.scalar(select(Server).where(Server.uid == run.server_uid))
        if server is None:
            return ActionsOff.NOT_CONNECTED
        return self.off(server, self._watcher.summary(server.id).state)

    async def _record(self, run: _Run, ended: ActionRead) -> None:
        """The row's result, and the audit entry. The action has happened by now, so a database that can't
        be written is logged, not raised."""
        detail = ": ".join(part for part in (run.unlinked_name, ended.message) if part) or None
        try:
            async with self._sessionmaker() as session:
                await session.execute(update(ActionHistory).where(ActionHistory.id == run.row_id)
                                      .values(result=ended.result, detail=detail))
                await session.commit()
        except Exception:
            logger.exception("Server %s, instance %s: couldn't save how %s ended", run.server_id, ended.name,
                             ended.action)
        self._audit(run, ended.ended_at, ended.result)

    def _audit(self, run: _Run, at: datetime, result: ActionResult) -> None:
        if self._history.persistent:
            self._history.write(replace(run.entry, at=at, result=result))
