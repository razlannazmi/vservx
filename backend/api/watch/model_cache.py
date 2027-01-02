"""Whether the model an instance will load is already on its server, whole, and how large it is.

- No weights are read: only folder listings, the name a revision stands for, and the start of a weight index.
- In a container, a folder that holds the weights themselves isn't listed: Docker would read them.
- Names and paths come from a container, so they're quoted, and what's read of them is limited.
"""

import posixpath
import re
import shlex
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol

from api.enums import PreflightKind, PreflightResult
from api.schemas.action import PreflightCheckRead
from api.watch.actions import ActionHost
from api.watch.docker import run_docker
from api.watch.frameworks import Planned, StartNeeds
from api.watch.shell import CommandResult, ServerShell, answered

# The most that is read: of a folder's listing, of a file, and of one file's entry in a tar archive.
_LISTING_BYTES = 1024 * 1024
_HEAD_BYTES = 4096
_ENTRY_BYTES = 1024
# A link to a link, and so on, is followed this far.
_LINKS = 5

# Where a file in Hugging Face's cache leads.
_TO_BLOB = re.compile(r"(?:\.\./)+blobs/\w+")

_MISSING = ("No such file or directory", "Not a directory", "Could not find the file", "no such file or directory")
_DENIED = "ermission denied"

CACHE_UNKNOWN = "vservx does not know where this instance keeps its models."
NEW_IMAGE = "The new image was not checked for the model."
NOT_LISTED = "Docker is unable to list the model's files without reading all of them."
NEW_VOLUME = "The model's volume is not in use by the current container."
IN_CACHE = "The model is in the server's cache."
INSIDE = "The model is stored inside the container, which a redeploy removes."


@dataclass(frozen=True)
class File:
    # None for a link, whose own file wasn't looked at.
    size: int | None
    link: str | None = None


@dataclass(frozen=True)
class Listing:
    """What a folder holds. A path that is a file lists that file."""

    files: Mapping[str, File]
    # False when it was cut before its end.
    whole: bool = True


class Unreadable(Exception):
    """str(exc) says why, for people."""


class Files(Protocol):
    """Files somewhere on a server. Each answers None when nothing is there, and raises Unreadable when that can't
    be told."""

    async def list(self, path: str) -> Listing | None: ...

    async def head(self, path: str) -> str | None: ...

    async def written_later(self, path: str) -> bool:
        """Whether a container wrote this itself, so it isn't in its image."""
        ...


def _checked(path: str) -> str:
    if not path.startswith("/") or not path.isprintable():
        raise Unreadable("vservx cannot read the path of the model.")
    return shlex.quote(path)


class ServerFiles:
    """The server's own files, as the sign-in user sees them."""

    def __init__(self, shell: ServerShell) -> None:
        self._shell = shell

    async def _run(self, command: str, path: str) -> str | None:
        result = answered(await self._shell.run(f"LC_ALL=C {command}"))
        if _DENIED in result.stderr:
            raise Unreadable(f"The sign-in user cannot read {path}.")
        if result.stdout or not result.stderr:
            return result.stdout
        if any(text in result.stderr for text in _MISSING):
            return None
        raise Unreadable(f"vservx was unable to read {path} on the server.")

    async def list(self, path: str) -> Listing | None:
        # -L gives the sizes of the files behind links.
        shown = await self._run(f"ls -lnL -- {_checked(path)} | head -c {_LISTING_BYTES}", path)
        if shown is None:
            return None
        files = parse_ls(shown)
        if files is None:
            raise Unreadable(f"A link in {path} leads nowhere on the server.")
        return Listing({posixpath.basename(name): file for name, file in files.items()}, len(shown.encode()) < _LISTING_BYTES)

    async def head(self, path: str) -> str | None:
        return await self._run(f"head -c {_HEAD_BYTES} -- {_checked(path)}", path)

    async def written_later(self, path: str) -> bool:
        return False


class ContainerFiles:
    """A container's files, with its volumes, through `docker cp`, which also reads a stopped one.

    - Docker reads whatever it's asked to copy to its end, even when the command has ended before.
    - Until then it keeps the container locked, so that nothing can stop, restart or inspect it.
    - So only small files and folders of links are copied, never weights.
    """

    def __init__(self, host: ActionHost, container_id: str) -> None:
        self._host, self._id = host, container_id

    async def _docker(self, args: str) -> CommandResult:
        return answered(await run_docker(self._host.shell, self._host.docker, args, self._host.sudo.password))

    async def _archive(self, path: str, limit: int, tar: str) -> CommandResult | None:
        """The path's archive, cut at `limit` bytes and read by `tar`; None when nothing is there."""
        source = shlex.quote(f"{self._id}:") + _checked(path)
        result = await self._docker(f"cp {source} - | head -c {limit} | LC_ALL=C tar {tar} -")
        if result.stdout:
            return result
        if any(text in result.stderr for text in _MISSING):
            return None
        raise Unreadable(f"Docker was unable to read {path} in the container.")

    async def list(self, path: str) -> Listing | None:
        """Only for a folder with a model's settings that are a link into Hugging Face's cache, where every file is one."""
        for name in _CONFIGS:
            result = await self._archive(f"{path}/{name}", _ENTRY_BYTES, "tvf")
            if result is None:
                continue
            link = _LINK_ITSELF.match(result.stdout)
            if link is None or not _TO_BLOB.fullmatch(link[1]):
                raise Unreadable(NOT_LISTED)
            return await self._links(path)
        return None

    async def _links(self, path: str) -> Listing | None:
        """`docker cp` gives a link itself, so one that leads to the folder is followed here."""
        for _ in range(_LINKS):
            result = await self._archive(path, _LISTING_BYTES, "tvf")
            if result is None:
                return None
            link = _LINK_ITSELF.match(result.stdout)
            if link is None:
                return Listing(parse_tar(result.stdout), result.exit_status == 0)
            path = posixpath.normpath(posixpath.join(posixpath.dirname(path), link[1]))
        raise Unreadable(f"vservx was unable to follow the links to {path}.")

    async def head(self, path: str) -> str | None:
        # An archive has a header before the file, or two when its name is long.
        result = await self._archive(path, _HEAD_BYTES + _ENTRY_BYTES, "xOf")
        return result.stdout[:_HEAD_BYTES] if result else None

    async def written_later(self, path: str) -> bool:
        # A for everything added since the container was created. Of a folder it prints the whole content too.
        find = '$1 == "A" && index(ENVIRON["P"] "/", substr($0, 3) "/") == 1 { print "A"; exit }'
        result = await self._docker(f"diff {shlex.quote(self._id)} | P={_checked(path)} awk {shlex.quote(find)}")
        return bool(result.stdout.strip())


def parse_ls(stdout: str) -> dict[str, File] | None:
    """`ls -lnL`: the files, with their sizes. None when a link leads nowhere: ls prints only question marks."""
    files = {}
    for line in stdout.splitlines():
        fields = line.split(None, 8)
        if line.startswith("l?"):
            return None
        if line.startswith("-") and len(fields) == 9 and fields[4].isdigit():
            files[fields[8]] = File(int(fields[4]))
    return files


# When the path itself is a link, `tar tv` prints only that: no folder is in front of its name.
_LINK_ITSELF = re.compile(r"l(?:\S+\s+){5}[^/\n]+ -> (.+)")
# What `tar tv` prints between a link's name and where it leads, by the row's first letter.
_LEADS_TO = {"l": " -> ", "h": " link to "}


def parse_tar(stdout: str) -> dict[str, File]:
    """`tar tv` of one path: the files and links, without the path's own name in front."""
    files = {}
    for line in stdout.splitlines():
        fields = line.split(None, 5)
        if len(fields) < 6 or line[0] not in "-lh" or not fields[2].isdigit():
            continue
        name, link = fields[5], None
        if line[0] in _LEADS_TO:
            name, _, link = name.partition(_LEADS_TO[line[0]])
        size = int(fields[2]) if line[0] == "-" else None
        files[name.partition("/")[2] or name] = File(size, link if line[0] == "l" else None)
    return files


_WEIGHTS = (".safetensors", ".bin", ".pt")
# Files with such endings that vLLM doesn't load as the model's weights.
_NO_WEIGHTS = ("training_args.", "optimizer.", "scheduler.", "adapter_model.")
_NUMBERED = re.compile(r"(.+-)(\d+)(-of-(\d+)\.\w+)")
_TOTAL_SIZE = re.compile(r'"total_size"\s*:\s*(\d+)')
_CONFIGS = ("config.json", "params.json")
_SNAPSHOT = re.compile(r"\w[\w.-]*")


def weight_files(names: Collection[str]) -> tuple[list[str], int]:
    """The files vLLM loads of these, and how many there should be by their numbers."""
    usable = sorted(name for name in names if "/" not in name and not name.startswith(_NO_WEIGHTS))
    for ending in _WEIGHTS:
        sets: dict[str, list[str]] = defaultdict(list)
        for name in usable:
            if name.endswith(ending):
                numbered = _NUMBERED.fullmatch(name)
                sets[numbered[1] + numbered[3] if numbered else name].append(name)
        if sets:
            found = min(sets.items(), key=lambda each: (not each[0].startswith("model"), each[0]))[1]
            numbered = _NUMBERED.fullmatch(found[0])
            return found, int(numbered[4]) if numbered else 1
    return [], 0


@dataclass(frozen=True)
class _Place:
    files: Files
    path: str
    # Inside the container itself, on no mount.
    inside: bool = False


@dataclass(frozen=True)
class _Found:
    """A model's folder, as far as it's there."""

    place: _Place
    folder: str
    weights: int
    weights_expected: int
    config: bool
    size: int | None


def _check(result: PreflightResult, text: str) -> PreflightCheckRead:
    return PreflightCheckRead(kind=PreflightKind.MODEL, result=result, text=text)


def _unknown(text: str) -> tuple[PreflightCheckRead, None]:
    return _check(PreflightResult.NOT_CHECKED, text), None


async def find_model(planned: Planned, needs: StartNeeds, server: Files, container: Files | None,
                     current: Planned | None = None) -> tuple[PreflightCheckRead, int | None]:
    """The check, and the size of the model's weights in bytes when it's known.

    - `container`: the instance's own container; None for a unit.
    - `current`: for a compose redeploy, what that container runs with now.
    """
    if needs.model is None or needs.model_unknown is not None:
        return _unknown(needs.model_unknown or "")
    in_cache = not needs.model.startswith("/")
    if in_cache:
        cache = _cache_folder(planned, needs)
        if cache is None:
            return _unknown(CACHE_UNKNOWN)
        path = posixpath.join(cache, f"models--{needs.model.replace('/', '--')}")
    else:
        path = posixpath.normpath(needs.model)
    try:
        found = await _look(path, needs.revision if in_cache else None, planned, server, container, current)
        # Only what the container wrote itself goes with it. What's in its image comes back.
        removed = bool(found and current and found.place.inside
                       and await found.place.files.written_later(found.folder))
    except Unreadable as exc:
        return _unknown(str(exc))
    result, text = _judge(found, removed, None if in_cache else path, _offline(planned))
    return _check(result, text), found.size if found else None


def _offline(planned: Planned) -> str | None:
    """The variable that keeps Hugging Face from downloading, when one is set."""
    return next((name for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
                 if planned.env.get(name, "").lower() in ("1", "true", "yes", "on")), None)


def _judge(found: _Found | None, removed: bool, folder: str | None, offline: str | None) -> tuple[PreflightResult, str]:
    """`folder` is the one the instance names itself; None when the model comes from the cache."""
    warning = PreflightResult.WARNING
    blocked = f", and {offline} prevents a download."
    if folder is not None:
        if found is None:
            return warning, f"The folder {folder} does not exist or has no config.json."
        if not found.weights:
            return warning, f"The folder {folder} holds no model weights."
        if found.weights < found.weights_expected:
            return warning, f"Only {found.weights} of the model's {found.weights_expected} weight files are in {folder}."
        if not found.config:
            return warning, f"The folder {folder} has no config.json."
        return (warning, INSIDE) if removed else (PreflightResult.PASSED, f"The model is in {folder}.")
    if found is None or not found.weights:
        return warning, "The model is not in the cache" + (
            blocked if offline else ". vLLM downloads it first, and the instance reads Starting until then.")
    if found.weights < found.weights_expected:
        return warning, f"Only {found.weights} of the model's {found.weights_expected} weight files are in the cache" + (
            blocked if offline else ". vLLM downloads the rest first.")
    if not found.config:
        return warning, "The model's config.json is not in the cache" + (
            blocked if offline else ". vLLM downloads it first.")
    if removed:
        return warning, INSIDE.removesuffix(".") + blocked if offline else f"{INSIDE} vLLM downloads it again."
    return PreflightResult.PASSED, IN_CACHE


def _cache_folder(planned: Planned, needs: StartNeeds) -> str | None:
    """Where Hugging Face keeps models, as its own library decides it; None when that can't be told."""
    env, home = planned.env, planned.home
    given = needs.cache_dir or env.get("HF_HUB_CACHE") or env.get("HUGGINGFACE_HUB_CACHE")
    if not given and env.get("HF_HOME"):
        given = f"{env['HF_HOME']}/hub"
    if not given and env.get("XDG_CACHE_HOME"):
        given = f"{env['XDG_CACHE_HOME']}/huggingface/hub"
    if not given and planned.env_complete:
        given = "~/.cache/huggingface/hub"
    if given and given.startswith("~/"):
        given = f"{home}{given[1:]}" if home else None
    return posixpath.normpath(given) if given and given.startswith("/") else None


def _places(path: str, planned: Planned, server: Files, container: Files | None,
            current: Planned | None) -> Iterator[_Place]:
    """Where a path of the new instance can be read, the best first. What the current container has mounted at the
    same place, it can read too."""
    if container is None:
        yield _Place(server, path)
        return
    mounts = [mount for mount in planned.mounts if f"{path}/".startswith(f"{mount.target.rstrip('/')}/")]
    mount = max(mounts, key=lambda each: len(each.target), default=None)
    shared = current is None or mount in current.mounts
    if mount is None:
        if current is not None and current.image != planned.image:
            raise Unreadable(NEW_IMAGE)
        yield _Place(container, path, inside=True)
        return
    if mount.kind == "bind":
        yield _Place(server, posixpath.normpath(mount.source + path[len(mount.target.rstrip("/")):]))
    elif not shared:
        raise Unreadable(NEW_VOLUME)
    if shared:
        yield _Place(container, path)


async def _look(path: str, revision: str | None, planned: Planned, server: Files, container: Files | None,
                current: Planned | None) -> _Found | None:
    """The model in the first place that has it. None when a place could be read and none has it."""
    missing, unreadable = False, None
    for place in _places(path, planned, server, container, current):
        try:
            found = await _look_in(place, revision)
        except Unreadable as exc:
            unreadable = unreadable or exc
            continue
        if found is not None:
            return found
        missing = True
    if unreadable is not None and not missing:
        raise unreadable
    return None


async def _look_in(place: _Place, revision: str | None) -> _Found | None:
    """With a revision, the path is a model's folder in Hugging Face's cache, which has a folder for each commit."""
    files, folder = place.files, place.path
    if revision is not None:
        # Without a file of its own, the revision is a commit.
        commit = (await files.head(f"{folder}/refs/{revision}") or revision).strip()
        if not _SNAPSHOT.fullmatch(commit):
            return None
        folder = f"{folder}/snapshots/{commit}"
    listing = await files.list(folder)
    if listing is None:
        return None
    if not listing.whole:
        raise Unreadable(f"vservx read only a part of {folder}.")
    single = list(listing.files) == [posixpath.basename(folder)]
    if single:
        # The path is a file, as for a .gguf.
        return _Found(place, folder, 1, 1, True, listing.files[posixpath.basename(folder)].size)
    names, expected = weight_files(listing.files)
    sizes = {name: listing.files[name].size for name in names}
    config = any(name in listing.files for name in _CONFIGS)
    return _Found(place, folder, len(sizes), expected, config, await _size(files, folder, listing, sizes, expected))


async def _size(files: Files, folder: str, listing: Listing, sizes: Mapping[str, int | None],
                expected: int) -> int | None:
    """The weights' size: what the listing says, or else the weight index. None for a single file behind a link."""
    known = [size for size in sizes.values() if size is not None]
    if expected and len(known) == expected:
        return sum(known)
    ending = posixpath.splitext(next(iter(sizes), ""))[1]
    index = next((name for name in sorted(listing.files) if ending and name.endswith(f"{ending}.index.json")), None)
    if index is None:
        return None
    try:
        text = await files.head(posixpath.normpath(posixpath.join(folder, listing.files[index].link or index)))
    except Unreadable:
        return None
    total = _TOTAL_SIZE.search(text or "")
    return int(total[1]) if total else None
