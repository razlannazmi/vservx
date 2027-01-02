"""Redeploying a container from its own docker compose file: where that file is, whether it can be used, and
the redeploy itself.

- The checks change nothing.
- compose's resolved file holds secret values. What leaves the server of what `config` prints is its hash, and the
  parts of one service that SETTINGS_FILTER lets through.
"""

import asyncio
import contextlib
import hmac
import json
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_hex

import asyncssh

from api.config import Settings
from api.db.crypto import current_key
from api.snapshots.secrets import awk_secret_test
from api.watch.actions import NO_DOCKER, ActionHost, ActionTarget, Outcome, attempt, failure_text
from api.watch.docker import DockerAccess, ImageDefaults, run_docker
from api.watch.frameworks import Container
from api.watch.shell import CommandResult, answered

NOT_COMPOSE = "Redeploy is only for containers started by docker compose."
ONE_OFF = "This is a one-off container from docker compose run, which docker compose up does not replace."
NO_FILE = "docker compose did not record a file with a full path on the server."
IMAGE_UNKNOWN = "vservx was unable to read the image's own settings, which it checks before a redeploy."
IMAGE_LABELS = "The image itself sets where the compose file is, so that location cannot be trusted."
RUNS_AS_SERVICE = ("vservx runs on this machine as a systemd service, so restarting vservx could interrupt a "
                   "redeploy. Add this machine over SSH to redeploy.")

NO_PLUGIN = ("docker compose is not available on this server. Redeploy requires the compose plugin, not "
             "docker-compose.")
CANT_CHECK = "vservx was unable to check the compose files again, so nothing was changed."
FILES_CHANGED = "The compose files changed since you checked them. Open Redeploy again."
OLD_ONE_GONE = "The old container no longer exists. Its settings are in Snapshots."

# What docker compose allows in the names of projects and services.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class ComposeSource:
    """What docker compose wrote on a container when it started it."""

    project: str
    service: str
    directory: str
    files: tuple[str, ...]
    # From --env-file at the last deploy. Empty: compose reads .env in the directory, if there is one.
    env_files: tuple[str, ...]


def read_source(container: Container, image: ImageDefaults | None) -> ComposeSource | str:
    """Where a container's compose file is, or why Redeploy isn't offered."""
    labels = container.launch.compose if container.launch is not None else {}
    project, service = labels.get("project", ""), labels.get("service", "")
    if not (labels.get("config_files") and _NAME.fullmatch(project) and _NAME.fullmatch(service)):
        return NOT_COMPOSE
    if labels.get("oneoff") != "False":
        return ONE_OFF
    directory = labels.get("working_dir", "")
    files = tuple(labels["config_files"].split(","))
    env_files = tuple(filter(None, labels.get("environment_file", "").split(",")))
    if not all(_is_path(path) for path in (directory, *files, *env_files)):
        return NO_FILE
    if image is None:
        return IMAGE_UNKNOWN
    # A container inherits its image's labels, and compose only replaces the ones it sets itself. An image could
    # name a file it can write, such as one in a mounted cache folder, and have it run as root.
    if image.compose_paths:
        return IMAGE_LABELS
    return ComposeSource(project, service, directory, files, env_files)


def service_of(container: Container) -> tuple[str, str] | None:
    """The compose project and service a container belongs to, if any."""
    labels = container.launch.compose if container.launch is not None else {}
    project, service = labels.get("project"), labels.get("service")
    return (project, service) if project and service else None


def _is_path(path: str) -> bool:
    return path.startswith("/") and path.isprintable()


# While compose replaces a container, the new one is called this and the old one's name.
_TEMPORARY_NAME = re.compile(r"[0-9a-f]{12}_")
# The containers vservx itself starts to try a service, before it replaces anything.
TRIAL_PREFIX = "vservx-check-"


def is_passing(container: Container) -> bool:
    """Whether a container is only there during a redeploy."""
    if container.name.startswith(TRIAL_PREFIX):
        return True
    service = container.launch.compose.get("service") if container.launch is not None else None
    return bool(service) and container.status == "created" and _TEMPORARY_NAME.match(container.name) is not None


def compose_args(source: ComposeSource) -> str:
    """`compose` with the project, folder and files the container was started with."""
    return shlex.join(["compose", f"--project-name={source.project}", f"--project-directory={source.directory}",
                       *(f"--file={path}" for path in source.files),
                       *(f"--env-file={path}" for path in source.env_files)])


# Who can change a file

# Prints, separated by tabs:
# - the sign-in user's ID
# - for each file, its path, then a row for every folder on the way to it and for the file itself, with its
#   rights, owner, group and last change
# - what came of it: the file's SHA-256, or that it's missing or can't be read; and how far it got
#
# It follows each link itself, as the kernel does, so whoever could swap one on the way is seen. A link to a
# name with a line break or tab in it counts as unreadable: it could add rows of its own.
_FILES_SCRIPT = r"""t=$(printf '%%a\t%%u\t%%U\t%%G\t%%Y\t%%n'); printf 'user\t%s\n' "$(id -u)"
row() {
  a=$(ls -ld -- "$1"); case ${a%% *} in *+) a=+;; *) a=-;; esac
  o=$(stat -c "$t" -- "$1") && printf '%s\t%s\n' "$a" "$o"
}
for f in {paths}; do
  printf 'path\t%s\n' "$f"; d=/ rest=$f n=0 k=file
  while [ -n "$rest" ]; do
    c=${rest%%/*}; case $rest in */*) rest=${rest#*/};; *) rest=;; esac
    case $c in ''|.) continue;; ..) d=$(dirname -- "$d"); continue;; esac
    row "$d"; p=${d%/}/$c
    if [ -L "$p" ]; then
      l=$(readlink -- "$p"; printf .); l=${l%??}; n=$((n + 1))
      case $l in *[[:cntrl:]]*) k=unreadable; break;; /*) d=/;; esac
      [ "$n" -le 40 ] || { k=unreadable; break; }
      rest=$l/$rest
    elif [ -e "$p" ]; then d=$p
    else [ -x "$d" ] && k=missing || k=unreadable; break; fi
  done
  if [ $k = file ]; then
    row "$d"
    if [ -f "$d" ] && [ -r "$d" ]; then
      s=$(sha256sum < "$d"); printf 'file\t%s\t%s\n' "${s%% *}" "$d"; continue
    fi
    k=unreadable
  fi
  printf '%s\t%s\n' "$k" "$d"
done"""
_ROW = re.compile(r"([+-])\t([0-7]+)\t(\d+)\t([^\t]*)\t([^\t]*)\t(-?\d+)\t(/[^\t]*)")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# The hash of no output at all.
_NOTHING = sha256(b"").hexdigest()
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class FileCheck:
    path: str
    sha256: str
    owner: str
    changed_at: datetime
    # Who, besides root and the sign-in user, can change it, a folder above it or a link on the way.
    writable_by: tuple[str, ...]


@dataclass(frozen=True)
class _Rights:
    """One row. With `listed`, an access list gives people of their own rights to it."""

    listed: bool
    mode: int
    owner_id: str
    owner: str
    group: str
    changed: int
    path: str


@dataclass
class _Walk:
    """What was seen on the way to one file, and what came of it."""

    rows: list[_Rights] = field(default_factory=list)
    end: str = ""
    sha256: str = ""
    # Past every link: the file itself, or the last folder reached when there's none.
    real: str = ""


def files_command(paths: Sequence[str]) -> str:
    return _FILES_SCRIPT.replace("{paths}", " ".join(shlex.quote(path) for path in paths))


def parse_files(stdout: str, paths: Sequence[str], optional: Collection[str] = ()) -> tuple[list[FileCheck], str | None]:
    """What files_command printed about `paths`: the files, and what's wrong with them. Only a file in
    `optional` may be missing. What the server didn't say counts as a problem."""
    user, walks = _read_walks(stdout)
    files, problem = [], None
    for path in paths:
        walk = walks.get(path, _Walk())
        found = {row.path: row for row in walk.rows}
        if everyone := next((row.path for row in walk.rows if row.mode & 0o002), None):
            problem = problem or (f"Everyone on the server can change {everyone}, so any user there could make vservx "
                                  "run their own containers. Remove that permission "
                                  f"(chmod o-w {everyone}) and check again.")
        absent = walk.end == "missing" and path in optional
        if walk.end in ("missing", "unreadable") and not absent:
            problem = problem or f"vservx cannot read {path} on this server, so it cannot check who can change it."
        elif (user is None or not (absent or _SHA256.fullmatch(walk.sha256))
              or not found.keys() >= set(_with_folders(walk.real))):
            problem = problem or f"vservx was unable to check who can change {path}."
        elif not absent:
            file = found[walk.real]
            files.append(FileCheck(path, walk.sha256, file.owner, _time(file.changed),
                                   tuple(dict.fromkeys(_others(path, walk.rows, user)))))
    return files, problem


def _read_walks(stdout: str) -> tuple[str | None, dict[str, _Walk]]:
    """The sign-in user's ID, and each path's walk."""
    user = None
    walks: dict[str, _Walk] = {}
    walk = _Walk()
    for line in stdout.split("\n"):
        kind, *rest = line.split("\t")
        if row := _ROW.fullmatch(line):
            walk.rows.append(_Rights(row[1] == "+", int(row[2], 8), row[3], row[4], row[5], int(row[6]), row[7]))
        elif kind == "user" and user is None and rest:
            user = rest[0]
        elif kind == "path" and rest:
            walk = walks.setdefault(rest[0], _Walk())
        elif kind in ("missing", "unreadable") and len(rest) == 1:
            walk.end, walk.real = kind, rest[0]
        elif kind == "file" and len(rest) == 2:
            walk.end, walk.sha256, walk.real = kind, *rest
    return user, walks


def _time(seconds: int) -> datetime:
    try:
        return _EPOCH + timedelta(seconds=seconds)
    except OverflowError:  # `touch` can set any year
        return _EPOCH


def _with_folders(path: str) -> Iterator[str]:
    yield path
    while path not in ("/", ""):
        path = posixpath.dirname(path)
        yield path


def _others(path: str, rows: Collection[_Rights], user: str | None) -> Iterator[str]:
    for row in rows:
        where = "" if row.path == path else f" ({row.path})"
        if row.owner_id not in ("0", user):
            yield row.owner + where
        # A group named after the owner is their own private one.
        if row.mode & 0o020 and row.group not in ("root", row.owner):
            yield f"group {row.group}{where}"
        # With an access list, the group's bits say what anyone in the list may have at most.
        if row.mode & 0o020 and row.listed:
            yield f"people in its access list{where}"


# What a service is set to

# Reads `config --format json`, one value a line, and prints {"service": {…}, "volumes": {…}, "end": true}:
# - of the service `svc`, only the fields named here, and of `deploy` only its resources
# - of its environment, no variable with a secret's name
# - of the file's volumes, only their names: their options can hold a password
# A comma is left before a closing bracket where something was dropped.
SETTINGS_FILTER = r"""
function key(k) { k = $0; sub(/^ *"/, "", k); sub(/".*/, "", k); return k }
function has(list, word) { return index(" " list " ", " " word " ") > 0 }
BEGIN { print "{" }
END { print "\"end\": true}" }
/^  "services": \{$/ { part = 1; next }
/^  "volumes": \{$/ { part = 2; print "\"volumes\": {"; next }
/^  [^ ]/ { if (part == 2) print "},"; part = 0; next }
part == 2 && (/^    [^ ]/ || (/^      "/ && key() == "name")) { print; next }
part != 1 { next }
/^    "/ { on = key() == svc; if (on) print "\"service\": {"; next }
/^    [^ ]/ { if (on) print "},"; on = 0; next }
!on { next }
/^      "/ { field = key(); sub_field = ""; keep = has("command deploy entrypoint environment gpus image network_mode ports runtime user volumes", field) }
/^        "/ { sub_field = key() }
/^      [^ ]/ { if (keep) print; next }
!keep { next }
field == "deploy" && sub_field != "resources" { next }
field == "environment" { n = toupper(sub_field); if (""" + awk_secret_test("n") + r""") next }
{ print }
"""


async def read_files(host: ActionHost, source: ComposeSource) -> tuple[list[FileCheck], str | None]:
    """The files a redeploy reads, and what's wrong with them."""
    # Without --env-file, compose reads .env in the project's folder when there is one.
    default_env = () if source.env_files else (posixpath.join(source.directory, ".env"),)
    paths = (*source.files, *source.env_files, *default_env)
    listed = answered(await host.shell.run(files_command(paths)))
    return parse_files(listed.stdout, paths, default_env)


async def service_settings(host: ActionHost, source: ComposeSource) -> tuple[str, str | None]:
    """What SETTINGS_FILTER prints for the service as the files are now, or why they can't be used. Compose only
    reads files that read_files finds nothing wrong with. Raises like the shell when the server can't be reached."""
    _, problem = await read_files(host, source)
    if problem is not None:
        return "", problem
    service = shlex.quote(source.service)
    shown = await _docker(host, f"{compose_args(source)} --profile '*' config --format json {service}"
                                f" | awk -v svc={service} {shlex.quote(SETTINGS_FILTER)}")
    return shown.stdout, None


# The checks

# What a dry run says when compose would replace a network whose settings changed.
_NETWORK_REPLACED = re.compile(r"Network (\S+)\s+Remov(?:ing|ed)")
_UNSET = re.compile(r'The \\?"([^"\\]+)\\?" variable is not set')
_FINGERPRINT_LABEL = b"vservx compose files v1"


@dataclass(frozen=True)
class ComposeCheck:
    # Why it can't be redeployed now, for people.
    problem: str | None
    files: tuple[FileCheck, ...] = ()
    # The service's other containers, which compose replaces or removes with it.
    others: tuple[str, ...] = ()
    # Variables the files use that aren't set, so the new container gets them blank.
    unset: tuple[str, ...] = ()
    # Stands for the files as they are now. None with a problem.
    fingerprint: str | None = None


async def check(host: ActionHost, source: ComposeSource, own_name: str, secrets: Sequence[str],
                settings: Settings) -> ComposeCheck:
    """Whether the container `own_name` can be redeployed from its files now, stopping at the first problem.
    Raises like the shell when the server can't be reached."""
    if host.docker.prefix is None:
        return ComposeCheck(host.docker.message or NO_DOCKER)
    if (await _docker(host, "compose version")).exit_status != 0:
        return ComposeCheck(NO_PLUGIN)
    files, problem = await read_files(host, source)
    if problem is not None:
        return ComposeCheck(problem, tuple(files))
    args = compose_args(source)
    valid = await _docker(host, f"{args} config --quiet")
    if valid.exit_status != 0:
        return ComposeCheck(failure_text(valid, secrets, settings.action_output_lines), tuple(files))
    # Every profile is on: a service in one of them is found too.
    hashed = await _docker(host, f"{args} --profile '*' config --hash={shlex.quote(source.service)}")
    if "no such service" in hashed.stderr:
        return ComposeCheck(f"The service {source.service} is no longer in the compose file.", tuple(files))
    if hashed.exit_status != 0:
        return ComposeCheck(failure_text(hashed, secrets, settings.action_output_lines), tuple(files))
    # What the files bring in from elsewhere (include, extends, env_file) is in the whole resolved file. compose 2
    # leaves the contents of an env_file out of the service's own hash.
    resolved = await _docker(host, f"{args} --profile '*' config | sha256sum")
    checksum = resolved.stdout.split(" ")[0]
    if not _SHA256.fullmatch(checksum) or checksum == _NOTHING:
        return ComposeCheck("vservx was unable to read the configuration docker compose builds from the files.",
                            tuple(files))
    # Before it starts a service, compose 2 replaces a changed network under every container that's on it.
    dry_run = await _docker(host, trial_args(source, f"{TRIAL_PREFIX}dry-run", dry_run=True) + _no_input(host.docker))
    if replaced := _NETWORK_REPLACED.search(dry_run.stdout + dry_run.stderr):
        return ComposeCheck(f"The settings of the network {replaced[1]} changed in the compose file. To apply them, "
                            "compose would disconnect every container on it. Run docker compose up for the whole "
                            "project first, then redeploy here.", tuple(files))
    filters = (f"project={source.project}", f"service={source.service}", "oneoff=False")
    containers = await _docker(host, "ps -a " + " ".join(
        f"--filter label=com.docker.compose.{each}" for each in filters) + " --format '{{.Names}}'")
    others = [name for name in containers.stdout.split() if name != own_name and not _TEMPORARY_NAME.match(name)]
    return ComposeCheck(None, tuple(files), tuple(sorted(others)),
                        tuple(dict.fromkeys(_UNSET.findall(valid.stderr + hashed.stderr))),
                        _fingerprint(files, checksum))


async def _docker(host: ActionHost, args: str) -> CommandResult:
    return answered(await run_docker(host.shell, host.docker, args, host.sudo.password))


def _fingerprint(files: Sequence[FileCheck], resolved: str) -> str:
    """Keyed, so it can't be used to guess what an env file holds."""
    seen = json.dumps([[[file.path, file.sha256] for file in files], resolved])
    key = hmac.new(current_key(), _FINGERPRINT_LABEL, sha256).digest()
    return hmac.new(key, seen.encode(), sha256).hexdigest()


def agreed(found: ComposeCheck, fingerprint: str | None) -> bool:
    """Whether the files are still the ones a person agreed to redeploy from."""
    return found.fingerprint is not None and hmac.compare_digest(
        found.fingerprint.encode(), (fingerprint or "").encode())


# The redeploy

# What a trial container fails with that says nothing about the service:
# - its image has no `true`
# - the old container still holds the fixed IP address both have
# - `true` ended before the service's post_start hook ran
_PASSED_ANYWAY = re.compile(r"""exec: \\?"true\\?": executable file not found|executable file `true` not found"""
                            r"""|Address already in use|[Cc]ontainer [0-9a-f]{12,64} is not running""")


def _no_input(docker: DockerAccess) -> str:
    """Answers no to whatever compose asks, such as whether to recreate a volume and lose its data. SSH leaves a
    command's input open, so compose would wait for an answer. After sudo's password, it ends by itself."""
    return "" if docker.wants_password else " </dev/null"


def trial_args(source: ComposeSource, name: str, dry_run: bool = False) -> str:
    """The same service, only running `true`. compose publishes none of its ports."""
    return (f"{compose_args(source)}{' --dry-run' if dry_run else ''} run --rm --no-deps -T --interactive=false --name {shlex.quote(name)} "
            f"--entrypoint true -- {shlex.quote(source.service)}")


def up_command(docker: DockerAccess, source: ComposeSource, lines: int) -> str:
    """Replace the service's containers, then print the last lines of what compose said. The output goes to a
    file: writing it to a connection that's gone would stop compose halfway."""
    up = (f"{docker.prefix} {compose_args(source)} up -d --no-deps --force-recreate -- "
          f"{shlex.quote(source.service)}{_no_input(docker)}")
    return f'f=$(mktemp) && {{ {up} >"$f" 2>&1; s=$?; tail -n {lines} "$f"; rm -f "$f"; exit $s; }}'


async def redeploy(host: ActionHost, source: ComposeSource, target: ActionTarget, fingerprint: str | None,
                   settings: Settings, turned_off: Callable[[], Awaitable[str | None]]) -> Outcome:
    """Try the service in a container of its own, then replace the old one. Until that last step nothing changes.

    - The files are checked before each step: both run what's in them, and the trial may pull an image for long.
    - `turned_off` says why actions were switched off meanwhile, if they were.
    """
    if (refusal := await _refusal(host, source, target, fingerprint, settings)) is not None:
        return refusal
    limit = settings.redeploy_timeout_seconds
    clock = asyncio.get_running_loop().time
    deadline = clock() + limit
    if (problem := await _try_out(host, source, target, limit, settings)) is not None:
        return Outcome(False, f"A trial container failed to start, so nothing was changed: {problem}")
    if (reason := await turned_off()) is not None:
        return Outcome(False, reason)
    if (refusal := await _refusal(host, source, target, fingerprint, settings)) is not None:
        return refusal
    command = up_command(host.docker, source, settings.action_output_lines)
    password = f"{host.sudo.password}\n" if host.docker.wants_password and host.sudo.password else None
    result = await attempt(host.shell.run(command, password, deadline - clock()), limit)
    if isinstance(result, Outcome):
        return result
    if result.exit_status == 0:
        return Outcome(True)
    message = failure_text(result, target.secrets, settings.action_output_lines)
    with contextlib.suppress(TimeoutError, asyncssh.Error, OSError):
        old = await _docker(host, f"ps -aq --no-trunc --filter id={shlex.quote(target.container.id)}")
        if old.exit_status == 0 and not old.stdout.strip():
            message += f"\n{OLD_ONE_GONE}"
    return Outcome(False, message)


async def _refusal(host: ActionHost, source: ComposeSource, target: ActionTarget, fingerprint: str | None,
                   settings: Settings) -> Outcome | None:
    """Why the files can't be run as they are now. None when they're the ones that were agreed to."""
    try:
        found = await check(host, source, target.container.name, target.secrets, settings)
    except (TimeoutError, asyncssh.Error, OSError):
        return Outcome(False, CANT_CHECK)
    if found.problem is not None:
        return Outcome(False, found.problem)
    return None if agreed(found, fingerprint) else Outcome(False, FILES_CHANGED)


async def _try_out(host: ActionHost, source: ComposeSource, target: ActionTarget, limit: float,
                   settings: Settings) -> str | None:
    """Start the service in a container that ends at once, while the old one runs on. This proves its image,
    mounts, GPUs and container settings. Returns why it couldn't start."""
    name = TRIAL_PREFIX + token_hex(6)
    try:
        result = await run_docker(host.shell, host.docker, trial_args(source, name) + _no_input(host.docker),
                                  host.sudo.password, limit)
        if result.exit_status == -1:
            return "the connection to the server was lost."
        if result.exit_status == 0 or _PASSED_ANYWAY.search(result.stderr):
            return None
        return failure_text(result, target.secrets, settings.action_output_lines)
    except TimeoutError:
        return f"it was still starting after {limit:g} seconds."
    except asyncssh.ChannelOpenError as exc:
        return exc.reason
    except (asyncssh.Error, OSError):
        return "the connection to the server was lost."
    finally:
        # compose's --rm doesn't get to it when compose is cut off.
        with contextlib.suppress(TimeoutError, asyncssh.Error, OSError):
            await run_docker(host.shell, host.docker, f"rm -f -v -- {name}", host.sudo.password)
