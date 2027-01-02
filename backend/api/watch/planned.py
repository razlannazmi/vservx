"""What an instance will start with, in one shape for a container, a systemd unit and a compose file.

Pure functions, no I/O. Command lines and variables are never logged: a command line can hold --api-key.
"""

import json
import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, Literal

from api.watch.docker import ImageDefaults, gpus_given
from api.watch.frameworks import Container, Mount, Planned
from api.watch.systemd import env_entries, exec_argv
from api.watch.vllm import image_entrypoint

_ROOT_USERS = ("", "root", "0", "0:0", "root:root")
# What the Container Device Interface puts before an NVIDIA GPU's index or UUID.
_CDI_GPU = "nvidia.com/gpu="
# What Docker calls a volume that has no name of its own.
_UNNAMED_VOLUME = re.compile(r"[0-9a-f]{64}")
# The comma that compose.SETTINGS_FILTER leaves where it drops what comes last.
_LAST_COMMA = re.compile(r",(\n\s*[}\]])")

# Where vLLM starts on a command line, which may be a shell's.
_VLLM = re.compile(r"(?:^|[\s/;&|(])vllm\s+serve\b|\bvllm\.entrypoints\b")
# What can set variables before that: NAME=value, a file the shell reads, and a shell that reads its profile.
_ASSIGNED = re.compile(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(?!=)")
_SOURCED = re.compile(r"(?:^|[\s;&|(])(?:source|\.|eval)\s")
_PROFILE = re.compile(r"(?:^|/)(?:ba|da|z|a)?sh\s+(?:-\S+\s+)*(?:--login\b|-[a-z]*[li])")

_Gpus = Literal["all"] | int | tuple[str, ...] | None


def _env(entries: Iterable[str]) -> dict[str, str]:
    """K=V entries. One without a value is a secret that stayed on the server."""
    return {name: value for name, sep, value in (entry.partition("=") for entry in entries) if sep}


def _as_started(planned: Planned) -> Planned:
    """Without the variables that its command line sets itself, and env_complete False when that sets any."""
    line = " ".join(planned.command)
    vllm = _VLLM.search(line)
    before = line[:vllm.start()] if vllm else line
    assigned = set(_ASSIGNED.findall(before))
    if not assigned and not _SOURCED.search(before) and not _PROFILE.search(before):
        return planned
    return replace(planned, env={name: value for name, value in planned.env.items() if name not in assigned},
                   env_complete=False, home=None if "HOME" in assigned else planned.home)


def _home(env: Mapping[str, str], user: str) -> str | None:
    return env.get("HOME") or ("/root" if user in _ROOT_USERS else None)


def _gpus(requests: Iterable[Mapping[str, Any]], given: list[str] | None) -> _Gpus:
    """`given`: what Docker or NVIDIA_VISIBLE_DEVICES says when the container itself asks for none."""
    return _requested_gpus(requests) or ("all" if given == ["all"] else None if given is None else tuple(given))


def _requested_gpus(requests: Iterable[Mapping[str, Any]]) -> _Gpus:
    """What a container asks for, in the order Docker gives its GPUs; None when it asks for none this way."""
    ids: list[str] = []
    for request in requests:
        count = request.get("Count") or 0
        if count:
            return "all" if count < 0 else count
        ids += [name.removeprefix(_CDI_GPU) for name in request.get("DeviceIDs") or ()]
    return "all" if "all" in ids else tuple(ids) or None


def _bound_ports(bindings: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    """Docker's PortBindings. A port that Docker picks at the start has no number here, and can't clash."""
    return tuple((each.get("HostIp") or "", int(each["HostPort"]))
                 for key, hosts in bindings.items() if key.endswith("/tcp")
                 for each in hosts or () if (each.get("HostPort") or "").isdigit())


def from_container(container: Container) -> Planned:
    """A start or restart of this container, which keeps its settings. Its ports come from what it was created with:
    Docker reports none as published while it's stopped."""
    launch = container.launch
    env = _env(launch.env) if launch else {}
    host = launch.host if launch else {}
    return _as_started(Planned(
        source=container.source,
        image=container.image,
        command=tuple(container.command),
        env=env,
        env_complete=launch is not None and not launch.env_values_hidden,
        host_network=container.network_mode == "host",
        published=_bound_ports(host.get("port_bindings") or {}),
        gpus=_gpus(host.get("device_requests") or (), container.gpus),
        mounts=tuple(Mount(mount["Type"], mount["Name"] if mount["Type"] == "volume" else mount["Source"],
                           mount["Destination"])
                     for mount in (launch.mounts if launch else ()) if mount.get("Type") in ("bind", "volume")),
        home=_home(env, launch.user) if launch else None,
    ))


def from_unit(container: Container, shown: str) -> tuple[Planned, bool]:
    """A start of this systemd unit, from what systemd.settings_command printed; and whether the unit's file changed
    since systemd loaded it."""
    lines = [line.partition("=")[::2] for line in shown.splitlines()]
    # EnvironmentFiles has a line for each file.
    files = any(value for name, value in lines if name == "EnvironmentFiles")
    settings = dict(lines)
    env = _env(env_entries(settings.get("Environment", "")))
    # A script that starts vLLM can set variables too.
    direct = exec_argv(settings.get("ExecStart", "")) == container.command
    return _as_started(Planned(
        source=container.source, image="", command=tuple(container.command), env=env,
        env_complete=direct and not files, host_network=True, published=(), gpus="all", mounts=(),
        home=env.get("HOME") or settings.get("Home") or None,
    )), settings.get("NeedDaemonReload") == "yes"


def from_compose(text: str, project: str, current: Planned, image: ImageDefaults | None) -> Planned | None:
    """The service as its compose file is now, from what compose.SETTINGS_FILTER printed; None when that holds no
    service. `current` is the container it replaces, and `image` the settings of the image that one runs."""
    try:
        found = json.loads(_LAST_COMMA.sub(r"\1", text))
    except ValueError:
        return None
    service = found.get("service")
    if service is None:
        return None
    name = service.get("image") or current.image
    # A newer tag of the same image is taken to have the same settings. Another image's aren't known.
    same = image if _repository(name) == _repository(current.image) else None
    env = _env(same.env if same else ()) | {
        key: str(value) for key, value in (service.get("environment") or {}).items() if value is not None}
    command = _command(service, name, same)
    user = service.get("user") or (same.user if same else "")
    return _as_started(replace(
        current,
        image=name,
        command=command,
        env=env,
        env_complete=same is not None or bool(image_entrypoint(name)),
        host_network=service.get("network_mode") == "host",
        published=tuple((port.get("host_ip") or "", int(port["published"])) for port in service.get("ports") or ()
                        if port.get("protocol", "tcp") == "tcp" and str(port.get("published", "")).isdigit()),
        gpus=_gpus(_device_requests(service), gpus_given(None, env)),
        mounts=tuple(_mounts(service.get("volumes") or (), found.get("volumes") or {}, project, current)),
        home=_home(env, user),
    ))


def _repository(image: str) -> str:
    """An image's name without its tag and digest."""
    name = image.partition("@")[0]
    folder, slash, last = name.rpartition("/")
    return folder + slash + last.partition(":")[0]


def _command(service: Mapping[str, Any], name: str, image: ImageDefaults | None) -> tuple[str, ...]:
    """Entrypoint and command, as Docker joins them: an entrypoint in the file drops the image's own command."""
    entrypoint, command = service.get("entrypoint"), service.get("command")
    if entrypoint is None:
        entrypoint = (image.entrypoint if image else image_entrypoint(name)) or ()
        if command is None:
            command = image.cmd if image else None
    return (*entrypoint, *(command or ()))


def _device_requests(service: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The GPUs a service asks for, as Docker's DeviceRequests. Without a count or IDs, it's all of them."""
    reserved = ((service.get("deploy") or {}).get("resources") or {}).get("reservations") or {}
    asked = [*(service.get("gpus") or ()),
             *(device for device in reserved.get("devices") or () if "gpu" in (device.get("capabilities") or ()))]
    return [{"Count": device.get("count", 0 if device.get("device_ids") else -1), "DeviceIDs": device.get("device_ids")}
            for device in asked]


def _mounts(given: Iterable[Mapping[str, Any]], volumes: Mapping[str, Any], project: str,
            current: Planned) -> Iterable[Mount]:
    targets = set()
    for mount in given:
        kind, source, target = mount.get("type"), mount.get("source"), posixpath.normpath(mount.get("target") or "/")
        if kind in ("bind", "volume") and source:
            targets.add(target)
            if kind == "volume":
                source = (volumes.get(source) or {}).get("name") or f"{project}_{source}"
            yield Mount(kind, source, target)
    # Compose hands a volume without a name on to the new container.
    for mount in current.mounts:
        if mount.kind == "volume" and _UNNAMED_VOLUME.fullmatch(mount.source) and mount.target not in targets:
            yield mount
