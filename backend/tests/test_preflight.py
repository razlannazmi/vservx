import asyncio
import json
import shutil
import subprocess
from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api.config import Settings
from api.enums import DockerStatus, InstanceSource, WorkspaceRole
from api.schemas.action import PreflightCheckRead
from api.watch.actions import ActionHost, SudoState
from api.watch.compose import SETTINGS_FILTER
from api.watch.docker import DockerAccess, ImageDefaults, parse_inspect
from api.watch.frameworks import Container, Mount, Planned
from api.watch.gpu_memory import GpuMemory, GpuProcess, check_memory, parse_gpu_processes, parse_memory
from api.watch.model_cache import (
    ContainerFiles, File, Listing, Unreadable, find_model, parse_ls, parse_tar, weight_files,
)
from api.watch.planned import from_compose, from_container, from_unit
from api.watch.ports import Address, Neighbour, check_ports, parse_listeners
from api.watch.shell import CommandResult
from api.watch.vllm import VLLM
from tests.helpers import (
    CONTAINER_ID, DEFAULT_HOST, VLLM_API_KEY, FakeVLLM, Sshd, SystemdHost, inspect_line, listening, ready_instance,
    wait_for, watched_server,
)

LLAMA = "vllm serve Qwen/Qwen3-8B --port 8000"


def _planned(command: str = LLAMA, **fields: Any) -> Planned:
    base = Planned(source=InstanceSource.DOCKER, image="vllm/vllm-openai:latest", command=tuple(command.split()),
                   env={}, env_complete=True, host_network=False, published=(("", 8000),), gpus="all", mounts=(),
                   home="/root")
    return replace(base, **fields)


# --- What an instance will start with, and what vLLM needs for it


@pytest.mark.parametrize(("version", "options", "share"), [
    ("0.19.1", "", 0.9),
    ("0.20.0", "", 0.92),
    ("0.33.0", "--gpu_memory_utilization=0.5", 0.5),
    ("0.34.0", "--gpu-memory-utilization 0.5", None),
    ("0.36.0", "--kv-cache-memory-bytes 100", 0.92),
    ("0.36.0", "--no-enable-extensible-kv-cache --gpu-memory-utilization 0.5", 0.5),
    (None, "", None),
    # What vLLM calls itself when it's built without its tags.
    ("0.1.dev11+g1a2b3c", "", None),
])
def test_memory_rule_follows_the_version(version: str | None, options: str, share: float | None) -> None:
    assert VLLM().needs(_planned(f"{LLAMA} {options}"), version).memory_share == share


def test_needs() -> None:
    command = ("vllm serve org/M -tp 2 --pipeline_parallel_size 2 --revision v1 --served-model-name x "
               "--download-dir /w")
    needs = VLLM().needs(_planned(command, image="ghcr.io/vllm/vllm-openai:v0.11.0"), None)
    assert (needs.gpu_count, needs.memory_share, needs.model, needs.revision, needs.cache_dir, needs.port) \
        == (4, 0.9, "org/M", "v1", "/w", 8000)
    # A tag of somebody's own image isn't vLLM's version.
    assert VLLM().needs(_planned(image="mine/vllm:0.5.0"), None).memory_share is None


def test_options_that_cannot_be_read_are_never_guessed() -> None:
    script = VLLM().needs(_planned("/start.sh"), "0.11.0")
    assert script.port is None and "not on the command line" in script.gpu_unknown and script.model_unknown
    # The file may hold --download-dir too, so only a folder can be looked up.
    config = VLLM().needs(_planned("vllm serve --config /c.yaml --model org/M"), "0.11.0")
    assert config.port is None and "--config" in config.gpu_unknown and "--config" in config.model_unknown
    assert VLLM().needs(_planned("vllm serve /m --config /c.yaml"), "0.11.0").model_unknown is None
    # A shell fills these in.
    shell = VLLM().needs(_planned("vllm serve $MODEL --port $PORT"), "0.11.0")
    assert shell.port is None and shell.model_unknown


@pytest.mark.parametrize(("options", "says"), [
    ("--nnodes 2", "several servers"), ("--distributed-executor-backend ray", "Ray"),
])
def test_gpus_of_other_servers(options: str, says: str) -> None:
    assert says in VLLM().needs(_planned(f"{LLAMA} {options}"), "0.11.0").gpu_unknown


@pytest.mark.parametrize(("model", "env"), [
    ("org/M", {"VLLM_USE_MODELSCOPE": "True"}), ("s3://bucket/m", {}), ("org/M:Q4_K_M", {}),
])
def test_models_from_elsewhere(model: str, env: dict[str, str]) -> None:
    assert "Hugging Face" in VLLM().needs(_planned(f"vllm serve {model}", env=env), None).model_unknown


def test_stopped_container_keeps_its_ports_and_gpus() -> None:
    bindings = {"8000/tcp": [{"HostIp": "", "HostPort": "8001"}], "9000/tcp": [{"HostIp": "", "HostPort": ""}]}
    planned = from_container(parse_inspect(inspect_line(
        ports={}, host=DEFAULT_HOST | {"port_bindings": bindings}, env=["HF_HOME=/hf", "HF_TOKEN", None],
        device_requests=[{"Driver": "", "Count": 2, "DeviceIDs": None, "Capabilities": [["gpu"]]}],
        mounts=[{"Type": "volume", "Name": "hf", "Source": "/var/lib/docker/volumes/hf/_data", "Destination": "/hf"},
                {"Type": "bind", "Source": "/srv/m", "Destination": "/m"}]))[0])
    assert (planned.published, planned.gpus, planned.env, planned.home) == ((("", 8001),), 2, {"HF_HOME": "/hf"}, "/root")
    assert [(mount.kind, mount.source, mount.target) for mount in planned.mounts] \
        == [("volume", "hf", "/hf"), ("bind", "/srv/m", "/m")]


def test_unit() -> None:
    unit = Container(
        name="vllm.service", image="", command=LLAMA.split(), status="running", exit_code=None, oom_killed=False,
        restart_count=0, started_at=None, finished_at=None, network_mode="host", published={}, addresses=[],
        gpus=None, env={}, source=InstanceSource.SYSTEMD)
    start = f"ExecStart={{ path=/v/bin/vllm ; argv[]={LLAMA} ; ignore_errors=no ; start_time=[n/a] ; pid=0 }}\n"
    planned, changed = from_unit(unit, f"{start}User=llm\nEnvironment=HF_HOME=/data/hf\nEnvironmentFiles=\n"
                                       "NeedDaemonReload=no\nHome=/home/llm\n")
    assert (planned.env["HF_HOME"], planned.home, planned.host_network, planned.env_complete, changed) \
        == ("/data/hf", "/home/llm", True, True, False)
    planned, changed = from_unit(unit, f"{start}EnvironmentFiles=/etc/llm.env (ignore_errors=no)\nNeedDaemonReload=yes\n")
    assert (planned.env_complete, planned.home, changed) == (False, None, True)
    # A script that starts vLLM can set variables too.
    assert not from_unit(unit, "ExecStart={ path=/start.sh ; argv[]=/start.sh ; ignore_errors=no ; pid=0 }\n")[0].env_complete


@pytest.mark.parametrize(("command", "env", "complete"), [
    (["bash", "-c", "export CUDA_VISIBLE_DEVICES=1; vllm serve org/M"], {"HF_HOME": "/hf"}, False),
    (["/usr/bin/env", "CUDA_VISIBLE_DEVICES=1", "vllm", "serve", "org/M"], {"HF_HOME": "/hf"}, False),
    (["bash", "-c", ". /opt/vllm/bin/activate && exec vllm serve org/M"],
     {"HF_HOME": "/hf", "CUDA_VISIBLE_DEVICES": "0"}, False),
    (["bash", "-lc", "vllm serve org/M"], {"HF_HOME": "/hf", "CUDA_VISIBLE_DEVICES": "0"}, False),
    # Nothing here sets a variable, and an option's value isn't one.
    (["sh", "-c", "pip install x==1 && vllm serve org/M --config-format a=b"],
     {"HF_HOME": "/hf", "CUDA_VISIBLE_DEVICES": "0"}, True),
])
def test_variables_set_on_the_command_line(command: list[str], env: dict[str, str], complete: bool) -> None:
    [container] = parse_inspect(inspect_line(path=command[0], args=command[1:],
                                             env=["HF_HOME=/hf", "CUDA_VISIBLE_DEVICES=0", None]))
    planned = from_container(container)
    assert (planned.env, planned.env_complete) == (env, complete)


# --- The compose file's settings, without its secrets

IMAGE = ImageDefaults(("vllm", "serve"), None, frozenset({"HF_HOME=/image", "LANG=C"}), "", "")
RESOLVED = {"name": "llm", "services": {
    "other": {"environment": {"PLAIN": "SECRET-1"}},
    "web": {
        "command": ["--model", "org/M", "--port", "8000"],
        "deploy": {"labels": {"x": "SECRET-5"}, "resources": {"reservations": {"devices": [
            {"capabilities": ["gpu"], "driver": "nvidia", "device_ids": ["1"]}]}}},
        "entrypoint": None,
        "environment": {"HF_HOME": "/cache", "HF_TOKEN": "SECRET-2", "db_password": "SECRET-3",
                        "NOTE": "a\n      \"x\": 1"},
        "image": "vllm/vllm-openai:v0.12.0",
        "labels": {"auth": "SECRET-4"},
        "ports": [{"target": 8000, "published": "8001", "protocol": "tcp"}, {"target": 7000, "protocol": "tcp"}],
        "volumes": [{"type": "volume", "source": "hf", "target": "/cache"}],
    }},
    "volumes": {"hf": {"name": "llm_hf", "driver_opts": {"o": "password=SECRET-6"}}}}


@pytest.mark.skipif(shutil.which("awk") is None, reason="needs awk")
def test_filter_keeps_secrets_on_the_server(tmp_path: Path) -> None:
    (tmp_path / "in.json").write_text(json.dumps(RESOLVED, indent=2), newline="\n")
    shown = subprocess.run(["awk", "-v", "svc=web", SETTINGS_FILTER, "in.json"], cwd=tmp_path, capture_output=True,
                           text=True).stdout
    assert "web" not in shown and "SECRET" not in shown
    planned = from_compose(shown, "llm", _planned(image="vllm/vllm-openai:v0.11.0"), IMAGE)
    assert planned.command == ("vllm", "serve", "--model", "org/M", "--port", "8000")
    assert (planned.published, planned.gpus, planned.home) == ((("", 8001),), ("1",), "/root")
    assert planned.env == {"HF_HOME": "/cache", "LANG": "C", "NOTE": "a\n      \"x\": 1"}
    assert planned.mounts == (Mount("volume", "llm_hf", "/cache"),)


def test_entrypoint_of_another_image_is_not_guessed() -> None:
    shown = json.dumps({"service": {"image": "mine/llm:2", "command": ["--port", "1"]}})
    planned = from_compose(shown, "llm", _planned(), IMAGE)
    assert VLLM().needs(planned, None).port is None and not planned.env_complete
    # The same image as now, with a newer tag, and vLLM's own image, keep theirs.
    assert VLLM().needs(from_compose(shown, "llm", _planned(image="mine/llm:1"), IMAGE), None).port == 1
    assert VLLM().needs(from_compose(shown.replace("mine/llm", "vllm/vllm-openai"), "llm", _planned(image="x"), None),
                        None).port == 1
    assert from_compose("", "llm", _planned(), None) is None


def test_compose_keeps_a_volume_without_a_name() -> None:
    unnamed, named = Mount("volume", "a" * 64, "/cache"), Mount("volume", "llm_old", "/old")
    shown = json.dumps({"service": {"volumes": [{"type": "volume", "target": "/cache"}], "gpus": [{"count": -1}]}})
    planned = from_compose(shown, "llm", _planned(mounts=(unnamed, named)), IMAGE)
    assert (planned.mounts, planned.gpus) == ((unnamed,), "all")


# --- Ports


def test_listeners() -> None:
    assert parse_listeners(
        "  sl  local_address rem_address   st\n"
        "   0: 00000000:1F40 00000000:0000 0A 0:0\n   1: 0100007F:1F41 00000000:0000 0A 0:0\n"
        "   2: 0100007F:1F42 0100007F:C350 01 0:0\n"
        "   0: 00000000000000000000000000000000:1F43 00000000000000000000000000000000:0000 0A 0:0\n"
        "   1: 0000000000000000FFFF00000100007F:1F44 00000000000000000000000000000000:0000 0A 0:0\n"
    ) == {("0.0.0.0", 8000), ("127.0.0.1", 8001), ("::", 8003), ("127.0.0.1", 8004)}


EMBED = Neighbour("vllm-embed", (("", 8000),), host_network=False)


@pytest.mark.parametrize(("held", "listeners", "neighbours", "on_host", "result", "says"), [
    ([], [], [], False, "passed", "Port 8000 is free."),
    ([], [("127.0.0.1", 8000)], [], False, "warning", "already used by another program"),
    ([], [("::", 8000)], [EMBED], False, "warning", "already used by vllm-embed"),
    ([("", 8000)], [("0.0.0.0", 8000)], [], True, "passed", "stays with this instance"),
    ([("", 8000)], [("0.0.0.0", 8000)], [replace(EMBED, host_network=True)], True, "warning", "reach either model"),
])
def test_port(held: list[Address], listeners: list[Address], neighbours: list[Neighbour], on_host: bool, result: str,
              says: str) -> None:
    found = check_ports([("", 8000)], held, listeners, neighbours, on_host)
    assert found.result == result and says in found.text


def test_several_ports() -> None:
    wanted = [("0.0.0.0", 8000), ("::", 8000), ("", 8001)]
    assert check_ports(wanted, [], [], [], False).text == "Ports 8000 and 8001 are free."
    assert check_ports(wanted, wanted[:2], [], [], False).text \
        == "Port 8000 stays with this instance. Port 8001 is free."
    clash = check_ports(wanted, [], [("::", 8000), ("::", 8001)], [], False)
    assert (clash.text, clash.details) == ("Port 8000 is already used by another program.",
                                           ["Port 8001 is already used by another program."])
    # Different addresses don't clash.
    assert check_ports([("10.0.0.1", 8000)], [], [("127.0.0.1", 8000)], [], False).result == "passed"


# --- GPU memory

# 24 GiB each. MINE and THEIRS are containers' IDs, and THEIRS is vllm-embed.
GPUS = [GpuMemory(0, "GPU-a", "RTX 4090", 1024, 24576, False), GpuMemory(1, "GPU-b", "RTX 4090", 24000, 24576, False)]
MINE, THEIRS = "a1" * 32, "b2" * 32


def _memory(*processes: GpuProcess, on: Sequence[GpuMemory] = GPUS, version: str = "0.11.0", command: str = LLAMA,
            freed: Collection[str] = (MINE,), weights: int | None = None, **planned: Any) -> PreflightCheckRead:
    plan = _planned(command, **planned)
    return check_memory(on, processes, plan, VLLM().needs(plan, version), freed, {THEIRS: "vllm-embed"}, weights)


def test_restart_counts_its_own_memory_as_free() -> None:
    found = _memory(GpuProcess("GPU-a", 22528, MINE))
    assert (found.result, found.text) == ("passed", "GPU 0 will have 23.0 GiB free. This instance needs 21.6 GiB.")


def test_too_little_memory_names_who_uses_it() -> None:
    processes = (GpuProcess("GPU-a", 8192, MINE), GpuProcess("GPU-a", 14336, THEIRS), GpuProcess("GPU-a", 512, ""))
    found = _memory(*processes)
    assert (found.result, found.text) == ("warning", "GPU 0 will have 9.0 GiB free. This instance needs 21.6 GiB.")
    assert found.details == ["Also on GPU 0: vllm-embed (14.0 GiB), other programs (0.5 GiB)."]
    found = _memory(*processes, command=f"{LLAMA} -tp 2")
    assert (found.result, found.text) == (
        "warning", "GPUs 0 and 1 will have 9.0 GiB and 23.4 GiB free. This instance needs 21.6 GiB on each.")


def test_memory_nobody_is_named_for_is_no_warning() -> None:
    for processes in ((), (GpuProcess("GPU-a", None, MINE),), (GpuProcess("GPU-a", 22528, ""),)):
        assert _memory(*processes).result == "not_checked"
    assert _memory(freed=()).result == "warning"  # a Start gives nothing back: what's free decides
    assert _memory(on=[GPUS[1]]).result == "passed"  # enough without knowing its share


def test_new_vllm_only_needs_its_weights() -> None:
    assert _memory(version="0.36.0", freed=(), weights=16 * 1024**3).result == "warning"
    found = _memory(version="0.36.0", freed=(), weights=512 * 1024**2)
    assert (found.result, found.text) == (
        "passed", "GPU 0 has 1.0 GiB free. The model's weights alone need 0.5 GiB.")
    found = _memory(version="0.36.0", freed=())
    assert (found.result, found.text) == (
        "not_checked", "GPU 0 has 1.0 GiB free. The size of the model is not known.")


def test_which_gpus() -> None:
    assert _memory(freed=(), gpus=("GPU-b",)).result == "passed"
    assert _memory(freed=(), env={"CUDA_VISIBLE_DEVICES": "1"}).result == "passed"
    assert _memory(freed=(), gpus=("1",), env={"CUDA_VISIBLE_DEVICES": "0"}).result == "passed"
    found = _memory(command=f"{LLAMA} -tp 4")
    assert (found.result, found.text) == ("warning", "This instance needs 4 GPUs and can use 2.")


def test_gpus_that_cannot_be_told_apart() -> None:
    mixed = [GPUS[0], replace(GPUS[1], name="A100")]
    for found in (_memory(on=[replace(GPUS[0], split=True)]), _memory(on=mixed), _memory(gpus=None),
                  _memory(on=mixed, freed=(), env={"CUDA_VISIBLE_DEVICES": "1"}), _memory(gpus=("MIG-1",)),
                  _memory(gpus=("7",)), _memory(env_complete=False), _memory(on=[replace(GPUS[0], free=None)], freed=())):
        assert found.result == "not_checked"
    # Told apart by UUID, or numbered as nvidia-smi does.
    assert _memory(on=mixed, freed=(), env={"CUDA_VISIBLE_DEVICES": "GPU-b"}).result == "passed"
    assert _memory(on=mixed, freed=(), env={"CUDA_DEVICE_ORDER": "PCI_BUS_ID"}).result == "warning"


def test_reading_nvidia_smi() -> None:
    assert parse_memory("0, GPU-a, RTX 4090, 1024, 24576, [N/A]\n1, GPU-b, A100, 1, 2, Enabled\n"
                        "2, GPU-c, GB10, [N/A], [N/A], Disabled\n") == [
        GPUS[0], GpuMemory(1, "GPU-b", "A100", 1, 2, True), GpuMemory(2, "GPU-c", "GB10", None, None, False)]
    rows = (f"GPU-a\t100\t0::/system.slice/docker-{MINE}.scope|\nGPU-a\t[N/A]\t0::/system.slice/vllm.service|\n"
            "GPU-b\t5\t0::/user.slice/user-1000.slice/user@1000.service/app.slice/vllm.service|"
            "1:cpu:/user.slice/user-1000.slice/user@1000.service|\nGPU-b\t7\t\n")
    assert [(each.owner, each.mib) for each in parse_gpu_processes(rows)] == [
        (MINE, 100), ("systemd:vllm.service", None), ("systemd-user:vllm.service", 5), ("", 7)]


# --- The model

HUB = "/root/.cache/huggingface/hub"
REPO = f"{HUB}/models--Qwen--Qwen3-8B"
SHARDS = [f"model-0000{n}-of-00004.safetensors" for n in range(1, 5)]


class Fake:
    """Files from a dict, by path: a Listing, a file's text, or an Unreadable to raise."""

    def __init__(self, found: dict[str, Any], later: bool = False) -> None:
        self.found, self.later = found, later

    async def _get(self, path: str) -> Any:
        if isinstance(answer := self.found.get(path), Unreadable):
            raise answer
        return answer

    list = head = _get

    async def written_later(self, path: str) -> bool:
        return self.later


def _cached(*names: str, under: str = REPO) -> dict[str, Any]:
    links = {name: File(None, f"../../blobs/{name}") for name in names}
    return {f"{under}/refs/main": "abc", f"{under}/snapshots/abc": Listing(links)}


def _find(command: str = LLAMA, server: dict | None = None, container: dict | None = None, later: bool = False,
          current: Planned | None = None, **planned: Any) -> tuple[str, str, int | None]:
    plan = _planned(command, **planned)
    check, size = asyncio.run(find_model(plan, VLLM().needs(plan, None), Fake(server or {}),
                                         Fake(container or {}, later), current))
    return check.result, check.text, size


@pytest.mark.parametrize(("found", "env", "result", "says"), [
    (_cached("config.json", *SHARDS), {}, "passed", "in the server's cache"),
    (_cached("config.json", *SHARDS[:2]), {}, "warning", "Only 2 of the model's 4 weight files are in the cache. vLLM"),
    (_cached("config.json"), {}, "warning", "vLLM downloads it first"),
    ({}, {}, "warning", "vLLM downloads it first"),
    ({}, {"HF_HUB_OFFLINE": "1"}, "warning", "HF_HUB_OFFLINE prevents a download"),
    (_cached("config.json", *SHARDS, under="/hf/hub/models--Qwen--Qwen3-8B"), {"HF_HOME": "/hf"}, "passed", "cache"),
])
def test_model_in_the_cache(found: dict[str, Any], env: dict[str, str], result: str, says: str) -> None:
    got = _find(container=found, env=env)
    assert got[0] == result and says in got[1]


def test_unknown_cache_folder() -> None:
    for hidden in ({"home": None}, {"env_complete": False}):
        assert _find(container=_cached("config.json", *SHARDS), **hidden)[0] == "not_checked"


def test_folder_of_real_files() -> None:
    bind = {"mounts": (Mount("bind", "/srv/models", "/models"),)}
    files = {"config.json": File(3), **{name: File(5) for name in SHARDS}}
    assert _find("vllm serve /models/q/", server={"/srv/models/q": Listing(files)}, **bind) \
        == ("passed", "The model is in /models/q.", 20)
    del files[SHARDS[3]]
    assert "Only 3 of the model's 4 weight files are in /models/q." \
        in _find("vllm serve /models/q", server={"/srv/models/q": Listing(files)}, **bind)[1]
    assert _find("vllm serve /models/q")[:2] \
        == ("warning", "The folder /models/q does not exist or has no config.json.")
    cut, unread = {"/srv/models/q": Listing(files, whole=False)}, {"/models/q": Unreadable("")}
    assert _find("vllm serve /models/q", server=cut, container=unread, **bind)[1] == "vservx read only a part of /srv/models/q."


class Copying:
    """A server whose `docker cp` answers from a dict: what tar makes of each path."""

    def __init__(self, found: dict[str, str]) -> None:
        self.found, self.copied = found, []

    async def run(self, command: str, stdin: str | None = None, timeout: float | None = None) -> CommandResult:
        path = command.split(" - | ")[0].partition(":")[2]
        self.copied.append(path)
        if path in self.found:
            return CommandResult(0, self.found[path], "")
        return CommandResult(2, "", f"Error response from daemon: Could not find the file {path} in container x\n")


def _find_copied(command: str, found: dict[str, str]) -> tuple[str, str, int | None, list[str]]:
    plan, server = _planned(command), Copying(found)
    host = ActionHost(server, DockerAccess(DockerStatus.PLAIN, "docker", None), SudoState(None))
    check, size = asyncio.run(find_model(plan, VLLM().needs(plan, None), Fake({}), ContainerFiles(host, "x")))
    return check.result, check.text, size, server.copied


def test_weights_in_a_container_are_never_copied() -> None:
    # Docker reads all it's asked to copy, even for a command that ended, and keeps the container locked meanwhile.
    link, file = "lrwxrwxrwx 0/0 0 2027-01-02 00:52 {} -> ../../blobs/c1\n", "-rw-r--r-- 0/0 9 2027-01-02 00:52 {}\n"
    refs, folder = f"{REPO}/refs/main", f"{REPO}/snapshots/abc"
    rows = link.format("abc/config.json") + link.format("abc/model.safetensors")
    linked = {refs: "abc", f"{folder}/config.json": link.format("config.json"), folder: rows}
    assert _find_copied(LLAMA, linked) \
        == ("passed", "The model is in the server's cache.", None, [refs, f"{folder}/config.json", folder])
    # Without links, the folder holds the weights themselves.
    result, text, _, copied = _find_copied(LLAMA, linked | {f"{folder}/config.json": file.format("config.json")})
    assert (result, text) == ("not_checked", "Docker is unable to list the model's files without reading all of them.")
    assert folder not in copied
    assert _find_copied("vllm serve /models/q", {"/models/q/config.json": file.format("config.json")})[0] == "not_checked"
    # Another program's link says nothing about the files next to it.
    elsewhere = "lrwxrwxrwx 0/0 0 2027-01-02 00:52 config.json -> /etc/q.json\n"
    assert _find_copied("vllm serve /models/q", {"/models/q/config.json": elsewhere})[0] == "not_checked"
    assert _find_copied("vllm serve /models/q", {})[0] == "warning"


def test_redeploy_of_a_model_without_a_mount() -> None:
    files = _cached("config.json", *SHARDS)
    assert _find(container=files, current=_planned())[0] == "passed"  # in the image
    assert "which a redeploy removes" in _find(container=files, later=True, current=_planned())[1]
    assert _find(container=files, later=True)[0] == "passed"  # a Restart keeps it
    assert _find(container=files, current=_planned(image="mine/llm:1"))[0] == "not_checked"


def test_which_side_is_read() -> None:
    bind, volume = Mount("bind", "/srv/hf", HUB), Mount("volume", "llm_hf", HUB)
    in_container = _cached("config.json", *SHARDS)
    on_server = _cached("config.json", *SHARDS, under="/srv/hf/models--Qwen--Qwen3-8B")
    assert _find(server=on_server, mounts=(bind,))[0] == "passed"
    denied = {path: Unreadable("The sign-in user cannot read /srv/hf.") for path in on_server}
    assert _find(server=denied, container=in_container, mounts=(bind,))[0] == "passed"
    assert _find(server=denied, mounts=(bind,), current=_planned())[:2] \
        == ("not_checked", "The sign-in user cannot read /srv/hf.")
    assert _find(container=in_container, mounts=(volume,))[0] == "passed"
    assert _find(container=in_container, mounts=(volume,), current=_planned())[0] == "not_checked"
    assert _find(container=in_container, mounts=(volume,), current=_planned(mounts=(volume,)))[0] == "passed"


def test_size_without_reading_weights() -> None:
    index = {f"{REPO}/blobs/model.safetensors.index.json": '{"metadata": {"total_size": 16381470720}, "weight_map": {'}
    sharded = _cached("config.json", "model.safetensors.index.json", *SHARDS)
    assert _find(container=sharded | index)[2] == 16381470720


def test_weight_files() -> None:
    assert weight_files(["model.safetensors", "pytorch_model.bin", "training_args.bin"]) == (["model.safetensors"], 1)
    assert weight_files(["training_args.bin", "adapter_model.safetensors", "original/x.pt"]) == ([], 0)
    assert weight_files(["model-00001-of-000163.safetensors", "mtp-1-of-2.safetensors"]) \
        == (["model-00001-of-000163.safetensors"], 163)


def test_listings() -> None:
    assert parse_ls("total 2936\n-rw-r--r-- 1 0 0       3 Jan  1 16:52 config.json\n"
                    "-rw-r--r-- 1 0 0 3000000 Jan  1 16:52 a b.safetensors\ndrwxr-xr-x 2 0 0 4096 Jan  1 16:52 x\n"
                    ) == {"config.json": File(3), "a b.safetensors": File(3000000)}
    assert parse_ls("l????????? ? ? ?       ?            ? model.safetensors\n") is None
    assert parse_tar("drwxr-xr-x 0/0 0 2027-01-02 00:52 abc/\n"
                     "lrwxrwxrwx 0/0 0 2027-01-02 00:52 abc/config.json -> ../../blobs/c\n"
                     "-rw-r--r-- 0/0 3000000 2027-01-02 00:52 abc/model.safetensors\n"
                     ) == {"config.json": File(None, "../../blobs/c"), "model.safetensors": File(3000000)}


# --- The checks together, through the API


def _checks(api: TestClient, path: str, action: str) -> dict[str, dict]:
    answer = api.get(f"{path}/preflight", params={"action": action})
    assert answer.status_code == 200, answer.text
    assert VLLM_API_KEY not in answer.text
    return {check["kind"]: check for check in answer.json()}


def test_restart_is_checked(watching: None, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    host, path, view = ready_instance(api, w, sshd, fake_vllm)
    checks = _checks(api, path, "restart")
    # Its own port is open and its own process fills the GPU: neither is a warning.
    assert checks["port"]["text"] == f"Port {fake_vllm.port} stays with this instance."
    assert checks["gpu_memory"]["text"] == "GPU 0 will have 79.6 GiB free. This instance needs 71.7 GiB."
    assert (checks["model"]["result"], checks["model"]["details"]) == ("warning", [])
    assert list(checks) == ["port", "gpu_memory", "model"]
    # A paused container keeps both.
    host.pause()
    wait_for(view, lambda v: v["instances"][0]["state"] == "paused")
    paused = _checks(api, path, "restart")
    assert (paused["port"], paused["gpu_memory"]) == (checks["port"], checks["gpu_memory"])
    host.gpu_memory = "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.\n"
    assert _checks(api, path, "restart")["gpu_memory"]["result"] == "not_checked"


def test_redeploy_is_checked_with_the_edited_file(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                  fake_vllm: FakeVLLM) -> None:
    host, path, view = ready_instance(api, w, sshd, fake_vllm)
    host.compose()
    wait_for(view, lambda v: v["instances"][0]["redeploy_message"] is None)
    service = {"image": "vllm/vllm-openai:v0.36.0", "command": ["serve", "org/M", "--port", "9100"],
               "network_mode": "host", "gpus": [{"count": -1}]}
    host.settings = json.dumps({"service": service})
    host.listeners = listening(fake_vllm.port, 9100)
    checks = _checks(api, path, "redeploy")
    assert checks["port"]["text"] == "Port 9100 is already used by another program."
    # The new image's version counts, not the one that runs now.
    assert checks["gpu_memory"]["text"] == "GPU 0 will have 79.6 GiB free. The size of the model is not known."
    host.settings = "{"
    assert {check["text"] for check in _checks(api, path, "redeploy").values()} \
        == {"vservx was unable to read the compose file's settings."}


def test_slow_check_leaves_the_others(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd,
                                      fake_vllm: FakeVLLM, monkeypatch: pytest.MonkeyPatch) -> None:
    host, path, _ = ready_instance(api, w, sshd, fake_vllm)
    monkeypatch.setattr(client.app.state.actions, "_settings",
                        Settings(_env_file=None, preflight_timeout_seconds=1))
    host.memory_delay = 2.0
    checks = _checks(api, path, "restart")
    assert (checks["gpu_memory"]["result"], checks["gpu_memory"]["text"]) \
        == ("not_checked", "The server did not answer in time.")
    assert checks["port"]["result"] == "passed"


def test_start_of_a_stopped_container(watching: None, api: TestClient, w: str, sshd: Sshd,
                                      fake_vllm: FakeVLLM) -> None:
    host, path, view = ready_instance(api, w, sshd, fake_vllm)
    host.exit(CONTAINER_ID, 137)
    wait_for(view, lambda v: v["instances"][0]["state"] in ("stopped", "crashed"))
    # Something else took its port and its memory meanwhile. Its version comes from its snapshot.
    host.gpu_processes = f"GPU-aaa\t74100\t0::/system.slice/docker-{THEIRS}.scope|\n"
    checks = _checks(api, path, "start")
    assert checks["port"]["text"] == f"Port {fake_vllm.port} is already used by another program."
    assert (checks["gpu_memory"]["text"], checks["gpu_memory"]["details"]) == (
        "GPU 0 has 7.3 GiB free. This instance needs 71.7 GiB.", ["Also on GPU 0: other programs (72.4 GiB)."])


def test_systemd_service_is_checked(watching: None, api: TestClient, w: str, sshd: Sshd,
                                    fake_vllm: FakeVLLM) -> None:
    host = SystemdHost(fake_vllm)
    server = f"{w}/servers/{watched_server(api, w, sshd(password='ssh-pw', commands=host))}"
    api.patch(server, json={"allow_actions": True})
    wait_for(lambda: api.get(f"{server}/watch").json()["instances"], lambda found: found and found[0]["version"])
    path, ask = f"{server}/instances/vllm-llama.service/preflight", {"source": "systemd", "action": "redeploy"}
    port, memory, model = api.get(path, params=ask).json()
    assert port["text"] == f"Port {fake_vllm.port} stays with this instance."
    assert memory["text"] == "GPU 0 will have 79.6 GiB free. This instance needs 71.7 GiB."
    assert model["text"].startswith("The model is not in the cache.")
    # systemd hasn't read the edited file yet, so neither has vservx.
    host.needs_reload = True
    assert {check["text"] for check in api.get(path, params=ask).json()} \
        == {"The unit file changed since systemd loaded it."}


def test_who_may_ask(watching: None, client: TestClient, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM,
                     member_headers) -> None:
    _, path, _ = ready_instance(api, w, sshd, fake_vllm)
    url, ask = f"{path}/preflight", {"action": "restart"}
    assert client.get(url, params=ask, headers=member_headers(WorkspaceRole.VIEWER)).status_code == 403
    assert api.get(url, params={"action": "stop"}).status_code == 422
    assert api.get(url, params={"action": "start"}).status_code == 409  # it's running
    assert api.get(url.replace("vllm-llama", "gone"), params=ask).status_code == 404
    api.patch(path.rsplit("/instances", 1)[0], json={"allow_actions": False})
    assert api.get(url, params=ask).status_code == 409
