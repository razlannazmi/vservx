"""Whether the GPUs an instance will use have enough free memory for it to start."""

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from api.enums import InstanceSource, PreflightKind, PreflightResult
from api.schemas.action import PreflightCheckRead
from api.watch.frameworks import Planned, StartNeeds, instance_key
from api.watch.gpus import number
from api.watch.ports import listed

MEMORY_COMMAND = ("nvidia-smi --query-gpu=index,uuid,name,memory.free,memory.total,mig.mode.current "
                  "--format=csv,noheader,nounits")
# For each process on each GPU, separated by tabs: the GPU's UUID, its memory in MiB, and its control groups on one
# line. Those say which container or service it belongs to, and every user can read them.
PROCESSES_COMMAND = (
    "nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits | "
    "while IFS=', ' read -r pid gpu mib; do case $pid in ''|*[!0-9]*) continue;; esac; "
    "printf '%s\\t%s\\t%s\\n' \"$gpu\" \"$mib\" \"$(tr '\\n' '|' 2>/dev/null < \"/proc/$pid/cgroup\")\"; done")

_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_SERVICE = re.compile(r"/([^/|]+\.service)(?=[/|]|$)")
_MIB = 1024**2

GPUS_UNKNOWN = "vservx does not know which GPUs this instance can use."
SPLIT = "The GPU is split into parts (MIG)."
MIXED = "The server has different GPU models, and vLLM may number them differently."
NO_NUMBERS = "nvidia-smi does not report this GPU's memory."
SHARE_UNKNOWN = "nvidia-smi does not report how much memory this instance uses."


@dataclass(frozen=True)
class GpuMemory:
    index: int
    uuid: str
    name: str
    # MiB. None when nvidia-smi doesn't say, as for a GPU that shares the computer's memory.
    free: float | None
    total: float | None
    # Into parts (MIG), which have their own memory.
    split: bool


@dataclass(frozen=True)
class GpuProcess:
    uuid: str
    mib: float | None
    # A container's full ID, a unit's instance_key, or "".
    owner: str


def parse_memory(stdout: str) -> list[GpuMemory]:
    gpus = []
    for line in stdout.splitlines():
        fields = [field.strip() for field in line.split(",")]
        if len(fields) >= 6 and fields[0].isdigit():
            index, uuid, name, free, total, split = fields[:6]
            gpus.append(GpuMemory(int(index), uuid, name, number(free), number(total), split == "Enabled"))
    return gpus


def parse_gpu_processes(stdout: str) -> list[GpuProcess]:
    processes = []
    for line in stdout.splitlines():
        uuid, sep, rest = line.partition("\t")
        if sep:
            mib, _, groups = rest.partition("\t")
            processes.append(GpuProcess(uuid, number(mib), _owner(groups)))
    return processes


def _owner(groups: str) -> str:
    if container := _CONTAINER_ID.search(groups):
        return container[0]
    # A user's services run under that user's own manager, a service called user@1000.service.
    services = [name for name in _SERVICE.findall(groups) if not name.startswith("user@")]
    if not services:
        return ""
    return instance_key(InstanceSource.SYSTEMD_USER if "/user@" in groups else InstanceSource.SYSTEMD, services[-1])


def _unknown(text: str) -> PreflightCheckRead:
    return PreflightCheckRead(kind=PreflightKind.GPU_MEMORY, result=PreflightResult.NOT_CHECKED, text=text)


def _usable(gpus: Sequence[GpuMemory], planned: Planned, count: int) -> list[GpuMemory] | str:
    """The GPUs the instance can use, as vLLM numbers them, or why that can't be told. It uses the first `count`."""
    visible = planned.env.get("CUDA_VISIBLE_DEVICES")
    if planned.gpus is None or (visible is None and not planned.env_complete):
        return GPUS_UNKNOWN
    seen = list(gpus)
    if isinstance(planned.gpus, int):
        seen = seen[:planned.gpus]
    elif planned.gpus != "all":
        # A container sees its GPUs in the server's order, whatever order they're given in.
        picked = _pick(gpus, planned.gpus)
        if isinstance(picked, str):
            return picked
        seen = [gpu for gpu in gpus if gpu in picked]
    if any(gpu.split for gpu in seen):
        return SPLIT
    names = None if visible is None else [name for name in map(str.strip, visible.split(",")) if name]
    # CUDA numbers the fastest GPU first, unless it's told to go by the server's order.
    by_number = names is None or any(name.isdigit() for name in names)
    if (by_number and count < len(seen) and len({gpu.name for gpu in seen}) > 1
            and planned.env.get("CUDA_DEVICE_ORDER") != "PCI_BUS_ID"):
        return MIXED
    return seen if names is None else _pick(seen, names)


def _pick(gpus: Sequence[GpuMemory], names: Sequence[str]) -> list[GpuMemory] | str:
    """GPUs by their place in `gpus`, or by UUID, which may be shortened."""
    picked = []
    for name in names:
        if name.startswith("MIG") or ":" in name:
            return SPLIT
        found = [gpu for place, gpu in enumerate(gpus) if name == str(place) or gpu.uuid.startswith(name)]
        if len(found) != 1:
            return GPUS_UNKNOWN
        picked += found
    return picked


def check_memory(gpus: Sequence[GpuMemory], processes: Sequence[GpuProcess], planned: Planned, needs: StartNeeds,
                 freed: Collection[str], names: Mapping[str, str], weights: int | None) -> PreflightCheckRead:
    """
    - `freed`: the owners whose memory the action gives back.
    - `names`: owner -> the instance's name.
    - `weights`: the size of the model's weights in bytes, when it's known.
    """
    if needs.gpu_unknown is not None:
        return _unknown(needs.gpu_unknown)
    usable = _usable(gpus, planned, needs.gpu_count)
    if isinstance(usable, str):
        return _unknown(usable)
    if len(usable) < needs.gpu_count:
        count = needs.gpu_count
        return PreflightCheckRead(
            kind=PreflightKind.GPU_MEMORY, result=PreflightResult.WARNING,
            text=f"This instance needs {count} GPU{'' if count == 1 else 's'} and can use {len(usable)}.")
    used = usable[:needs.gpu_count]
    if any(gpu.free is None or gpu.total is None for gpu in used):
        return _unknown(NO_NUMBERS)
    return _compare(used, processes, needs, freed, names, weights)


def _compare(used: Sequence[GpuMemory], processes: Sequence[GpuProcess], needs: StartNeeds, freed: Collection[str],
             names: Mapping[str, str], weights: int | None) -> PreflightCheckRead:
    now = [gpu.free or 0 for gpu in used]
    own = [process for process in processes if process.owner in freed]
    own_unknown = bool(freed) and (not own or any(process.mib is None for process in own))
    after = now if own_unknown else [
        free + sum(process.mib or 0 for process in own if process.uuid == gpu.uuid)
        for gpu, free in zip(used, now, strict=True)]
    free = f"{_free(used, after, will_have=bool(freed) and not own_unknown)}."
    if needs.memory_share is not None:
        needed = [(gpu.total or 0) * needs.memory_share for gpu in used]
        need = f"This instance needs {_gib(max(needed))}"
    elif weights is not None:
        needed = [weights / _MIB / len(used)] * len(used)
        need = f"The model's weights alone need {_gib(max(needed))}"
    else:
        return _unknown(f"{free} The size of the model is not known.")
    need += " on each." if len(used) > 1 else "."
    if all(has >= wants for has, wants in zip(after, needed, strict=True)):
        return PreflightCheckRead(kind=PreflightKind.GPU_MEMORY, result=PreflightResult.PASSED, text=f"{free} {need}")
    if own_unknown:
        return _unknown(f"{_free(used, now, will_have=False)} now. {SHARE_UNKNOWN}")
    others = [process for process in processes if process.owner not in freed]
    return PreflightCheckRead(
        kind=PreflightKind.GPU_MEMORY, result=PreflightResult.WARNING, text=f"{free} {need}",
        details=[f"Also on GPU {gpu.index}: {users}." for gpu in used if (users := _users(gpu, others, names))])


def _gib(mib: float) -> str:
    return f"{mib / 1024:.1f} GiB"


def _free(gpus: Sequence[GpuMemory], free: Sequence[float], will_have: bool) -> str:
    sizes = [_gib(mib) for mib in free]
    if len(gpus) == 1:
        return f"GPU {gpus[0].index} {'will have' if will_have else 'has'} {sizes[0]} free"
    names = f"GPUs {listed(gpu.index for gpu in gpus)} {'will have' if will_have else 'have'}"
    return f"{names} {sizes[0]} free each" if len(set(sizes)) == 1 else f"{names} {listed(sizes)} free"


def _users(gpu: GpuMemory, processes: Sequence[GpuProcess], names: Mapping[str, str]) -> str:
    """Who uses a GPU's memory, the largest first and what vservx doesn't watch last."""
    sizes: dict[str, float] = defaultdict(float)
    for process in processes:
        if process.uuid == gpu.uuid:
            sizes[names.get(process.owner, "")] += process.mib or 0
    return ", ".join((name or "other programs") + (f" ({_gib(mib)})" if mib else "")
                     for name, mib in sorted(sizes.items(), key=lambda each: (not each[0], -each[1])))
