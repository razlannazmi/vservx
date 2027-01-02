"""Why a run of vLLM failed: the cause, found in the last lines of its output.

The texts looked for are vLLM's, PyTorch's, transformers' and huggingface_hub's own.
"""

import re
from collections.abc import Sequence

from api.watch.frameworks import Cause

# The longest line, or option, shown.
LINE_LENGTH = 300

# What vLLM puts before a line: "(EngineCore_DP0 pid=271) ", then "ERROR 01-02 10:00:00 [core.py:708] ".
_PROCESS = re.compile(r"^\([^()]* pid=\d+\)\s*")
_LOGGED = re.compile(r"^(?:\S+ )?(DEBUG|INFO|WARNING|ERROR|CRITICAL) \d\d-\d\d \d\d:\d\d:\d\d \[?[^\s\]]+\]\s*")
_NOT_ERRORS = frozenset({"DEBUG", "INFO", "WARNING"})
# Logged once at the start of each run, in every version.
_RUN_STARTS = "non-default args: "
# They point to an error that stands above them.
_POINTERS = re.compile(r"root cause|WorkerProc initialization failed", re.IGNORECASE)

_FREE_MEMORY = re.compile(r"Free memory on device", re.IGNORECASE)
_FREE = re.compile(r"\(([\d.]+)/[\d.]+ GiB\)")
_NEEDED = re.compile(r"([\d.]+) GiB\)")
_UNKNOWN_OPTION = re.compile(r"unrecognized arguments:?\s*(.*)", re.IGNORECASE)
_NO_GPU = "vLLM found no GPU."
_NOT_FOUND = "The model was not found. Check its name, or the token when it is private."
_NOT_DOWNLOADED = "The model is not in the cache, and the server was unable to download it."
_KNOWN = tuple((re.compile(pattern, re.IGNORECASE), text) for pattern, text in (
    (r"CUDA out of memory", "The GPU ran out of memory."),
    (r"No available memory for the cache blocks",
     "No GPU memory is left for the KV cache. Raise --gpu-memory-utilization, or use a smaller model."),
    (r"To serve at least one request",
     "The KV cache is too small for the model's maximum length. Lower --max-model-len, or raise "
     "--gpu-memory-utilization."),
    (r"No CUDA GPUs are available", _NO_GPU),
    (r"Failed to infer device type", _NO_GPU),
    (r"address already in use", "The port is already in use."),
    (r"gated repo", "Hugging Face refused access to this gated model. Check the token and its access."),
    (r"is not a valid model identifier", _NOT_FOUND),
    (r"or a valid repository name", _NOT_FOUND),
    # A path that doesn't exist is taken for a model's name.
    (r"Repo id must be in the form [^:]*: '/",
     "The model's folder was not found. Check its path, and the mount when vLLM runs in a container."),
    (r"couldn't connect to", _NOT_DOWNLOADED),
    (r"outgoing traffic has been disabled", _NOT_DOWNLOADED),
    (r"are not supported for now", "This vLLM version does not support the model."),
    # PyTorch says the same of shared memory, which isn't the disk.
    (r"^(?!.*(?:/torch_|/dev/shm|shared memory)).*No space left on device", "The server's disk is full."),
))
# An error of no known cause: a Python exception with its message, pydantic's reason for refusing a setting, or the
# option parser's.
_ERROR = re.compile(r"(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception): \S|(?:Value error|Assertion failed), \S"
                    r"|[\w./ -]+: error: \S")


def find_cause(lines: Sequence[str]) -> Cause | None:
    """The cause of a run's failure, from its last lines, oldest first.

    - The last line of a known cause, even when other errors follow: they're mostly what came of it.
    - Otherwise the last error, without a sentence.
    - Lines vLLM logged below ERROR are never a cause, and neither are those of an earlier run.
    """
    known = other = None
    for raw in lines:
        if _RUN_STARTS in raw:
            known = other = None
            continue
        line = _PROCESS.sub("", raw.strip())
        logged = _LOGGED.match(line)
        if logged is not None:
            if logged[1] in _NOT_ERRORS:
                continue
            line = line[logged.end():]
        line = line.strip()
        if _POINTERS.search(line):
            continue
        if (text := _sentence(line)) is not None:
            known = Cause(text, line[:LINE_LENGTH])
        elif _ERROR.match(line):
            other = Cause(None, line[:LINE_LENGTH])
    return known or other


def _sentence(line: str) -> str | None:
    if _FREE_MEMORY.search(line):
        free = _FREE.search(line)
        needed = _NEEDED.findall(line, free.end()) if free else []
        if free is None or not needed:
            return "Not enough free GPU memory."
        return f"Not enough free GPU memory: {free[1]} GiB free, {needed[-1]} GiB needed."
    if (option := _UNKNOWN_OPTION.search(line)) is not None:
        return f"vLLM does not recognise an option: {option[1][:LINE_LENGTH]}"
    return next((text for pattern, text in _KNOWN if pattern.search(line)), None)
