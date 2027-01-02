"""Why a run of vLLM failed, read from its output."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from api.watch.logs import journal_command
from api.watch.vllm_causes import LINE_LENGTH, find_cause
from tests.helpers import (
    CONTAINER_ID,
    VLLM_API_KEY,
    FakeVLLM,
    Sshd,
    View,
    ready_instance,
    wait_for,
)

CORE = "(EngineCore_DP0 pid=271) ERROR 01-02 10:00:00 [core.py:708] "
START = "(APIServer pid=1) INFO 01-02 09:59:00 [utils.py:233] non-default args: {'model': 'qwen'}"
END = ["(APIServer pid=1) RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}"]
MEMORY = ("ValueError: Free memory on device cuda:0 (9.2/24.0 GiB) on startup is less than desired GPU memory utilization "
          "(0.9, 21.6 GiB). Decrease GPU memory utilization or reduce GPU memory used by other processes.")
SHARED_MEMORY = "RuntimeError: unable to write to file </torch_271_1_0>: No space left on device (28)"


@pytest.mark.parametrize(("line", "text"), [
    (MEMORY, "Not enough free GPU memory: 9.2 GiB free, 21.6 GiB needed."),
    ("ValueError: Free memory on device (9.2/24.0 GiB) on startup is too low.", "Not enough free GPU memory."),
    ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB.", "The GPU ran out of memory."),
    ("ValueError: No available memory for the cache blocks. Try increasing `gpu_memory_utilization` when initializing "
     "the engine.",
     "No GPU memory is left for the KV cache. Raise --gpu-memory-utilization, or use a smaller model."),
    ("ValueError: To serve at least one request with the models's max seq len (32768), (4.50 GiB KV cache is needed, "
     "which is larger than the available KV cache memory (1.20 GiB).",
     "The KV cache is too small for the model's maximum length. Lower --max-model-len, or raise "
     "--gpu-memory-utilization."),
    ("RuntimeError: No CUDA GPUs are available", "vLLM found no GPU."),
    ("RuntimeError: Failed to infer device type, please set the environment variable `VLLM_LOGGING_LEVEL=DEBUG` to turn "
     "on verbose logging to help debug the issue.", "vLLM found no GPU."),
    ("OSError: [Errno 98] Address already in use", "The port is already in use."),
    ("OSError: You are trying to access a gated repo.",
     "Hugging Face refused access to this gated model. Check the token and its access."),
    ("OSError: qwen/qwen9 is not a local folder and is not a valid model identifier listed on "
     "'https://huggingface.co/models'",
     "The model was not found. Check its name, or the token when it is private."),
    ("OSError: qwen/qwen9 is not a local folder or a valid repository name on 'https://hf.co'.",
     "The model was not found. Check its name, or the token when it is private."),
    ("OSError: Repo id must be in the form 'repo_name' or 'namespace/repo_name': '/models/qwen'. Use `repo_type` argument "
     "if needed.", "The model's folder was not found. Check its path, and the mount when vLLM runs in a container."),
    ("OSError: We couldn't connect to 'https://huggingface.co' to load the files, and couldn't find them in the cached "
     "files.", "The model is not in the cache, and the server was unable to download it."),
    ("huggingface_hub.errors.LocalEntryNotFoundError: Cannot find the requested files in the disk cache and outgoing "
     "traffic has been disabled.", "The model is not in the cache, and the server was unable to download it."),
    ("api_server.py: error: unrecognized arguments: --foo 1", "vLLM does not recognise an option: --foo 1"),
    ("Value error, Model architectures ['Qwen9ForCausalLM'] are not supported for now. Supported architectures: []",
     "This vLLM version does not support the model."),
    ("OSError: [Errno 28] No space left on device", "The server's disk is full."),
    # Shared memory is full, not the disk.
    (SHARED_MEMORY, None),
    ("KeyError: 'qwen9'", None),
    ("Value error, User-specified max_model_len (99999) is greater than the derived max_model_len", None),
    ("vllm serve: error: argument --port: invalid int value: 'abc'", None),
])
def test_cause(line: str, text: str | None) -> None:
    found = find_cause([START, CORE + line, *END])
    assert found is not None and (found.text, found.line) == (text, line)


def test_known_cause_goes_before_a_later_error() -> None:
    found = find_cause([START, CORE + MEMORY, CORE + "ValueError: something that followed", *END])
    assert found is not None and found.line == MEMORY


@pytest.mark.parametrize("lines", [
    [],
    [START, *END],
    # vLLM says so itself: it goes on without the file.
    [START, "WARNING 01-02 10:00:00 [hub.py:1] qwen/qwen9 is not a valid model identifier"],
    # Another run's.
    [CORE + MEMORY, *END, START, "(APIServer pid=1) INFO 01-02 10:01:00 [api.py:1] starting"],
])
def test_no_cause(lines: list[str]) -> None:
    assert find_cause(lines) is None


def test_long_line_is_cut() -> None:
    found = find_cause([CORE + "ValueError: " + "x" * 5000])
    assert found is not None and len(found.line) == LINE_LENGTH


# --- Reading it from the server

HEALTHY = '(APIServer pid=1) INFO:     127.0.0.1:41234 - "GET /health HTTP/1.1" 200 OK'


def _printed(*lines: str) -> list[str]:
    return [f"2026-10-29T08:01:00.{number:09}Z {line}" for number, line in enumerate(lines)]


def _instance(view: View) -> dict:
    return view()["instances"][0]


def _looked_again(view: View) -> None:
    """Wait for two more looks at the server's containers."""
    for _ in range(2):
        before = view()["found_at"]
        wait_for(view, lambda v, before=before: v["found_at"] != before)


def test_crash_shows_its_cause(watching: None, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    host, _, view = ready_instance(api, w, sshd, fake_vllm)
    host.logs = _printed(START, f"{CORE}{MEMORY} {VLLM_API_KEY}", *END)
    host.exit(CONTAINER_ID, 1)

    found = wait_for(lambda: _instance(view), lambda each: each["cause"])

    assert found["state"] == "crashed"
    assert found["cause"]["text"].startswith("Not enough free GPU memory")
    assert VLLM_API_KEY not in found["cause"]["line"] and "<VLLM_API_KEY>" in found["cause"]["line"]
    _looked_again(view)
    assert host.log_reads == 1


def test_container_that_keeps_restarting_shows_why_while_it_starts(
        watching: None, api: TestClient, w: str, sshd: Sshd, fake_vllm: FakeVLLM) -> None:
    host, _, view = ready_instance(api, w, sshd, fake_vllm)
    host.logs = _printed(START, CORE + MEMORY, *END)
    fake_vllm.healthy = False
    host.restarted(3, "2026-10-29T08:02:00.5Z")

    found = wait_for(lambda: _instance(view), lambda each: each["cause"])

    assert found["state"] == "starting" and " --until 2026-10-29T08:02:00.500000Z " in host.log_args
    # Once it's up, what went wrong before is over.
    fake_vllm.healthy = True
    assert wait_for(lambda: _instance(view), lambda each: each["state"] == "ready")["cause"] is None


def test_error_that_vllm_survived_is_no_cause(watching: None, api: TestClient, w: str, sshd: Sshd,
                                              fake_vllm: FakeVLLM) -> None:
    host, _, view = ready_instance(api, w, sshd, fake_vllm)
    host.logs = _printed(START, CORE + "ValueError: the prompt is too long", HEALTHY)
    host.exit(CONTAINER_ID, 137)
    wait_for(lambda: host.log_reads, lambda reads: reads > 0)
    _looked_again(view)
    assert (_instance(view)["state"], _instance(view)["cause"]) == ("crashed", None)


def test_failure_before_vllm_ran_shows_no_older_cause(watching: None, api: TestClient, w: str, sshd: Sshd,
                                                      fake_vllm: FakeVLLM) -> None:
    host, _, view = ready_instance(api, w, sshd, fake_vllm)
    host.logs = _printed(START, CORE + MEMORY, *END)
    host.never_ran()
    wait_for(lambda: _instance(view), lambda each: each["state"] == "crashed")
    _looked_again(view)
    assert _instance(view)["cause"] is None


def test_stopped_by_vservx_has_no_cause(watching: None, api: TestClient, w: str, sshd: Sshd,
                                        fake_vllm: FakeVLLM) -> None:
    host, path, view = ready_instance(api, w, sshd, fake_vllm)
    host.logs = _printed(START, CORE + MEMORY, *END)
    # vLLM doesn't end in time: the exit code is 137.
    assert api.post(f"{path}/stop", json={"container_id": CONTAINER_ID}).status_code == 202
    wait_for(lambda: _instance(view), lambda each: each["state"] == "stopped")
    _looked_again(view)
    assert _instance(view)["cause"] is None and host.log_reads == 0


def test_journal_is_read_up_to_the_last_start() -> None:
    # Its time holds whole seconds, and the run before may have ended within that second.
    until = datetime(2026, 10, 29, 8, 2, tzinfo=UTC)
    assert journal_command("vllm.service", False, None, None, 500, until).endswith(
        f" --until @{int(until.timestamp()) + 1} -n 500")
