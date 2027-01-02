"""Reading vLLM's output: `docker logs` for containers and `journalctl` for systemd services, and
where each read resumes.

- A cursor holds the newest line's time and how many lines at exactly that time were already read,
  since `docker logs --since` includes lines at its time.
- journald has its own cursor, kept beside it.
"""

import json
import re
import shlex
from datetime import UTC, datetime, timedelta

from api.history.clean import RawLine
from api.history.types import LogCursor
from api.watch.shell import CommandResult

# A Docker log line: an RFC 3339 time with up to nanoseconds, a space, then the text.
_DOCKER_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d) ?(.*)$")
JOURNAL_HINT = "Unable to read system service logs: add {user} to the systemd-journal group"
JOURNAL_CONTAINER_HINT = ("Unable to read system service logs: add the host's systemd-journal group to vservx's "
                          "container (group_add in compose.yaml)")
LOG_DRIVER_PROBLEM = "Docker cannot read this container's logs (log driver {driver})"
_JOURNAL_DENIED = ("insufficient permissions", "not seeing messages from other users")


def _rfc3339(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def docker_logs_args(name: str, cursor: LogCursor | None, started_at: datetime | None, lines: int,
                     until: datetime | None = None) -> str:
    """`docker logs` arguments for at most the newest `lines` lines after `cursor`.

    - With a cursor: from a second before its time; new_lines drops what it already covered.
    - Without one: since the container started (or with no start, the newest `lines`).
    - `--tail` makes Docker read from the end of its log, so a long backlog can't make a read slow.
    - `until` leaves out what came after it. Docker counts `lines` first, so fewer may be left.
    """
    args = "logs --timestamps"
    if cursor is not None and cursor.at is not None:
        args += f" --since {_rfc3339(cursor.at - timedelta(seconds=1))}"
    elif started_at is not None:
        args += f" --since {_rfc3339(started_at)}"
    if until is not None:
        args += f" --until {_rfc3339(until)}"
    return f"{args} --tail {lines} {shlex.quote(name)}"


def _docker_time(date: str, fraction: str | None, offset: str) -> datetime:
    # Nanoseconds are cut to microseconds, which is all datetime holds.
    micro = (fraction or "")[:6].ljust(6, "0")
    return datetime.fromisoformat(f"{date}.{micro}{'+00:00' if offset == 'Z' else offset}").astimezone(UTC)


def parse_docker_logs(stdout: str, stderr: str) -> list[RawLine]:
    """Both streams' lines, by time. Lines with the same time keep their order, stdout's first.
    A line without a time (sudo's, Docker's own errors) isn't the container's and is left out."""
    lines = []
    for stream, text in (("stdout", stdout), ("stderr", stderr)):
        for raw in text.splitlines():
            found = _DOCKER_LINE.match(raw.rstrip("\r"))
            if found:
                lines.append(RawLine(_docker_time(found[1], found[2], found[3]), stream, found[4]))
    return sorted(lines, key=lambda line: line.at)


def new_lines(lines: list[RawLine], cursor: LogCursor | None) -> list[RawLine]:
    """The lines the cursor doesn't cover: those after its time, and at its time, all but the first at_count."""
    if cursor is None or cursor.at is None:
        return list(lines)
    fresh, seen = [], 0
    for line in lines:
        if line.at < cursor.at:
            continue
        if line.at == cursor.at and seen < cursor.at_count:
            seen += 1
            continue
        fresh.append(line)
    return fresh


def advance(cursor: LogCursor | None, lines: list[RawLine], journal: str | None = None) -> LogCursor:
    """The cursor after reading `lines`, the new lines new_lines returned. `journal` is journalctl's
    newest cursor, when it gave one."""
    journal = journal or (cursor.journal if cursor else None)
    if not lines:
        return LogCursor(cursor.at if cursor else None, cursor.at_count if cursor else 0, journal)
    last = lines[-1].at
    count = sum(1 for line in lines if line.at == last)
    if cursor is not None and cursor.at == last:
        count += cursor.at_count
    return LogCursor(last, count, journal)


def journal_command(unit: str, user: bool, cursor: str | None, since: datetime | None, lines: int,
                    until: datetime | None = None) -> str:
    """journalctl for a unit's lines as JSON: after `cursor`, or the newest `lines` (since `since`, and to the end
    of the second `until` is in)."""
    command = f"journalctl{' --user' if user else ''} -u {shlex.quote(unit)} -o json --no-pager"
    if cursor is not None:
        return f"{command} --after-cursor {shlex.quote(cursor)}"
    if since is not None:
        command += f" --since @{int(since.timestamp())}"
    if until is not None:
        command += f" --until @{int(until.timestamp()) + 1}"
    return f"{command} -n {lines}"


def _message(value: object) -> str:
    # journald gives a message that isn't valid UTF-8 as a list of byte values.
    if isinstance(value, list):
        return bytes(value).decode(errors="replace")
    return value if isinstance(value, str) else ""


def parse_journal(stdout: str) -> tuple[list[RawLine], str | None]:
    """The entries' lines, and the newest entry's cursor. A message holding several lines gives one each."""
    lines: list[RawLine] = []
    cursor = None
    for raw in stdout.splitlines():
        try:
            entry = json.loads(raw)
            at = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000, UTC)
        except (ValueError, KeyError, TypeError):
            continue
        priority = entry.get("PRIORITY")
        for text in _message(entry.get("MESSAGE")).splitlines() or [""]:
            lines.append(RawLine(at, "stdout", text, int(priority) if str(priority).isdigit() else None))
        cursor = entry.get("__CURSOR") or cursor
    return lines, cursor


def journal_problem(stderr: str, username: str) -> str | None:
    """The fix to show when journalctl may read only the signed-in user's own entries."""
    return JOURNAL_HINT.format(user=username) if any(text in stderr for text in _JOURNAL_DENIED) else None


def log_driver_problem(result: CommandResult, driver: str) -> str | None:
    """What to show when the container's log driver keeps its logs elsewhere."""
    return LOG_DRIVER_PROBLEM.format(driver=driver or "unknown") if "does not support reading" in result.stderr else None
