"""vLLM: how its containers look, where it listens, and what its endpoints say."""

import json
import math
import re
import shlex
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.enums import InstanceTestKind
from api.watch.frameworks import (
    Answer,
    Cause,
    Container,
    Get,
    InstanceInfo,
    InstanceSpec,
    MetricSample,
    Planned,
    Question,
    StartNeeds,
)
from api.watch.vllm_causes import find_cause

DEFAULT_PORT = 8000
# A test's prompts. They name vservx, so whoever reads vLLM's logs or traces knows where the request came from.
TEST_MESSAGE = "vservx test: reply with the word OK."
TEST_COMPLETION = "vservx test: the capital of France is"
# How vLLM says a model doesn't take a kind of request. It differs between versions, and so does what's missing:
# a chat template, the kind of request, or the path.
_REFUSED = frozenset({400, 404, 405, 422, 501})
_REFUSAL = "does not support"
# A missing or wrong API key.
_NO_ACCESS = frozenset({401, 403})
UNNAMED_ERROR = "vLLM did not give a reason."

# Short options the checks before a start read.
_LONG_NAMES = {"-tp": "--tensor-parallel-size", "-pp": "--pipeline-parallel-size", "-dp": "--data-parallel-size",
               "-dpn": "--data-parallel-rank", "-dpr": "--data-parallel-start-rank", "-dpa": "--data-parallel-address"}
_GPU_COUNTS = ("--tensor-parallel-size", "--pipeline-parallel-size", "--data-parallel-size")
_MEMORY_SHARE = "--gpu-memory-utilization"
# With one of these, vLLM runs on GPUs of other servers too.
_ACROSS_SERVERS = ("--data-parallel-address", "--data-parallel-start-rank", "--data-parallel-rank")
# From this version, vLLM takes the memory that is free, unless one of these options is given.
_TAKES_FREE_MEMORY = (0, 34)
_TAKES_ITS_SHARE = ("--kv-cache-memory-bytes", "--num-gpu-blocks-override", "--no-enable-extensible-kv-cache")
# The share of a GPU's memory that vLLM takes when it isn't told: from this version, and before it.
_SHARE_CHANGED, _SHARE, _OLD_SHARE = (0, 20), 0.92, 0.9
# A released version. One built without vLLM's tags calls itself 0.1.dev…, which says nothing.
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.\d")
# vLLM's own image, and its tag.
_IMAGE = re.compile(r"(?:.*/)?vllm/vllm-openai(?::([^@]+))?(?:@.*)?")
# What Hugging Face takes as a model's name.
_HUB_NAME = re.compile(r"\w[\w.-]*(?:/\w[\w.-]*)?")

NO_OPTIONS = "The options of vLLM are not on the command line."
OPTIONS_IN_FILE = "Some options of vLLM are in a file (--config)."
SEVERAL_SERVERS = "The instance runs across several servers."
ON_RAY = "The instance runs on Ray, which can use GPUs of other servers."
NO_MODEL = "The model is not on the command line."
OTHER_MODELS = "vservx checks models from Hugging Face and local folders only."


def _words(command: list[str]) -> list[str]:
    """The command as separate words, also when a shell runs it as one string (sh -c "vllm serve ...")."""
    words: list[str] = []
    for part in command:
        if " " not in part or "vllm" not in part:
            words.append(part)
            continue
        try:
            words += shlex.split(part)
        except ValueError:  # a quote that never closes
            words += part.split()
    return words


def _flags(words: list[str]) -> dict[str, str]:
    """`--name value` and `--name=value` flags. The last one wins, as with argparse. Names are as vLLM writes them:
    it reads --max_model_len as --max-model-len, and some have a short form."""
    flags: dict[str, str] = {}
    for i, word in enumerate(words):
        name, sep, value = word.partition("=")
        name = _LONG_NAMES.get(name, name)
        if not name.startswith("--"):
            continue
        name = name.replace("_", "-")
        if not sep:
            following = words[i + 1] if i + 1 < len(words) else ""
            value = "" if following.startswith("-") else following
        flags[name] = value
    return flags


def _served_model(words: list[str]) -> str | None:
    """The model given as `vllm serve <model>`."""
    for i in range(1, len(words) - 1):
        if words[i] == "serve" and words[i - 1].rsplit("/", 1)[-1] == "vllm" and not words[i + 1].startswith("-"):
            return words[i + 1]
    return None


def _int(text: object) -> int | None:
    try:
        return int(text)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


def _starts_vllm(words: list[str]) -> bool:
    """Whether vLLM itself is on the command line, and not only a script that starts it."""
    names = [word.rsplit("/", 1)[-1] for word in words]
    return ("vllm" in names and "serve" in names[names.index("vllm"):]
            or any(word.startswith("vllm.entrypoints") for word in words))


def _version(version: str | None, image: str) -> tuple[int, int] | None:
    """The version given, or else the tag of vLLM's own image."""
    own = _IMAGE.fullmatch(image)
    found = _VERSION.match(version or (own and own[1]) or "")
    return (int(found[1]), int(found[2])) if found else None


def image_entrypoint(image: str) -> tuple[str, ...]:
    """What vLLM's own image runs; nothing for any other image."""
    return ("vllm", "serve") if _IMAGE.fullmatch(image) else ()


def _memory_share(flags: Mapping[str, str], version: tuple[int, int] | None) -> float | None:
    """The share of a GPU's memory that has to be free; None when vLLM takes what is. A ValueError when the option
    can't be read."""
    if version is None or (version >= _TAKES_FREE_MEMORY and not any(name in flags for name in _TAKES_ITS_SHARE)):
        return None
    if _MEMORY_SHARE in flags:
        return float(flags[_MEMORY_SHARE])
    return _SHARE if version >= _SHARE_CHANGED else _OLD_SHARE


def _true(value: str | None) -> bool:
    return (value or "").lower() in ("1", "true")


def _from_json(body: str, pick: Callable[[Any], Any]) -> Any:
    try:
        return pick(json.loads(body))
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def _dict(found: object) -> dict[str, Any]:
    return found if isinstance(found, dict) else {}


def _text(found: object) -> str:
    return found if isinstance(found, str) else ""


def _error_message(body: dict[str, Any]) -> str | None:
    """An error's message, in vLLM's shapes ({"message": …}, {"error": {"message": …}}, {"error": …}) or FastAPI's
    ({"detail": …}). None for anything else."""
    error = body.get("error")
    messages = (_dict(error).get("message"), error, body.get("message"), body.get("detail"))
    return next((message.strip() for message in messages if isinstance(message, str) and message.strip()), None)


def _error_code(body: dict[str, Any]) -> int | None:
    """An error's status code, next to its message in any of vLLM's shapes."""
    codes = (_dict(body.get("error")).get("code"), body.get("code"))
    return next((code for code in codes if isinstance(code, int)), None)


def _read_stream(kind: InstanceTestKind, body: str) -> Answer:
    """A chat or completion answer, sent as `data:` lines that hold a piece of it each."""
    text, thinking, finished, error, code = "", "", False, None, None
    # Not splitlines(): it also splits at characters that JSON may hold as they are.
    for line in body.split("\n"):
        if not line.startswith("data:"):
            continue
        data = line.removeprefix("data:").strip()
        if data == "[DONE]":
            finished = True
            continue
        # A line that was cut isn't whole JSON, and says nothing.
        piece = _dict(_from_json(data, lambda found: found))
        if piece.get("error") and error is None:
            error, code = _error_message(piece) or UNNAMED_ERROR, _error_code(piece)
        choice = _dict(_from_json(data, lambda found: found["choices"][0]))
        if kind is InstanceTestKind.CHAT:
            delta = _dict(choice.get("delta"))
            text += _text(delta.get("content"))
            # Newer versions call it reasoning, older ones reasoning_content.
            thinking += _text(delta.get("reasoning")) or _text(delta.get("reasoning_content"))
        else:
            text += _text(choice.get("text"))
        finished = finished or choice.get("finish_reason") is not None
    return Answer(text or thinking, thinking=bool(thinking and not text), finished=finished, error=error, code=code)


def _metric_values(text: str) -> dict[str, list[float]]:
    """Every value of every metric in Prometheus text format, one per label set."""
    values: dict[str, list[float]] = defaultdict(list)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        brace, space = line.find("{"), line.find(" ")
        if brace != -1 and (space == -1 or brace < space):
            name, rest = line[:brace], line[line.rindex("}") + 1:].split()
        else:
            name, *rest = line.split()
        if rest:
            try:
                values[name].append(float(rest[0]))
            except ValueError:
                pass
    return values


class VLLM:
    name = "vllm"
    health_path = "/health"
    metrics_path = "/metrics"

    def recognises(self, image: str, command: str) -> bool:
        return "vllm" in image.lower() or "vllm serve" in command or "vllm.entrypoints" in command

    def describe(self, container: Container) -> InstanceSpec:
        words = _words(container.command)
        flags = _flags(words)
        return InstanceSpec(
            port=_int(flags.get("--port")) or DEFAULT_PORT,
            model=flags.get("--served-model-name") or flags.get("--model") or _served_model(words),
            max_model_len=_int(flags.get("--max-model-len")),
            api_key=flags.get("--api-key") or container.env.get("VLLM_API_KEY"),
            host=flags.get("--host") or None,
        )

    def needs(self, planned: Planned, version: str | None) -> StartNeeds:
        words = _words(list(planned.command))
        flags = _flags(words)
        readable, in_file = _starts_vllm(words), "--config" in flags
        port = _int(flags["--port"]) if "--port" in flags else None if in_file else DEFAULT_PORT
        counts = [_int(flags.get(name, 1)) for name in _GPU_COUNTS]
        try:
            share, share_unknown = _memory_share(flags, _version(version, planned.image)), False
        except ValueError:
            share, share_unknown = None, True
        model = flags.get("--model") or _served_model(words)

        gpu_unknown = None
        if not readable or None in counts or share_unknown:
            gpu_unknown = NO_OPTIONS
        elif in_file and not all(name in flags for name in (*_GPU_COUNTS, _MEMORY_SHARE)):
            gpu_unknown = OPTIONS_IN_FILE
        elif (_int(flags.get("--nnodes")) or 1) > 1 or any(name in flags for name in _ACROSS_SERVERS):
            gpu_unknown = SEVERAL_SERVERS
        elif flags.get("--distributed-executor-backend") == "ray":
            gpu_unknown = ON_RAY

        model_unknown = None
        if not readable:
            model_unknown = NO_OPTIONS
        elif model is None:
            model_unknown = OPTIONS_IN_FILE if in_file else NO_MODEL
        elif not model.startswith("/"):
            # A folder says it all. A name is looked up with options that the file may hold.
            if in_file:
                model_unknown = OPTIONS_IN_FILE
            elif _true(planned.env.get("VLLM_USE_MODELSCOPE")) or not _HUB_NAME.fullmatch(model):
                model_unknown = OTHER_MODELS

        return StartNeeds(
            port=port if readable else None,
            port_unknown=OPTIONS_IN_FILE if readable and in_file and "--port" not in flags else NO_OPTIONS,
            host=flags.get("--host") or None,
            gpu_count=math.prod(count or 1 for count in counts),
            memory_share=share,
            gpu_unknown=gpu_unknown,
            model=model,
            revision=flags.get("--revision") or "main",
            cache_dir=flags.get("--download-dir") or None,
            model_unknown=model_unknown,
        )

    def cause(self, lines: Sequence[str]) -> Cause | None:
        return find_cause(lines)

    async def read_info(self, get: Get, spec: InstanceSpec) -> InstanceInfo:
        """The version and the served model. --api-key locks /v1/... but not /version."""
        version = model = max_model_len = None
        response = await get("/version", {})
        if response.status == 200:
            version = _from_json(response.body, lambda body: str(body["version"]))
        headers = {"Authorization": f"Bearer {spec.api_key}"} if spec.api_key else {}
        response = await get("/v1/models", headers)
        if response.status == 200:
            model = _from_json(response.body, lambda body: str(body["data"][0]["id"]))
            max_model_len = _from_json(response.body, lambda body: _int(body["data"][0]["max_model_len"]))
        return InstanceInfo(version=version, model=model, max_model_len=max_model_len)

    def read_metrics(self, text: str) -> MetricSample:
        """Several engines (data parallel) export one series each: they're added up, except KV
        cache, which is their average. Names differ between versions, hence the fallbacks."""
        values = _metric_values(text)

        def total(*names: str) -> float | None:
            return next((sum(values[name]) for name in names if name in values), None)

        def mean(*names: str) -> float | None:
            return next((sum(values[name]) / len(values[name]) for name in names if name in values), None)

        return MetricSample(
            running=total("vllm:num_requests_running"),
            waiting=total("vllm:num_requests_waiting"),
            # vLLM from about v0.10 reports kv_cache_usage_perc, earlier versions gpu_cache_usage_perc.
            kv_cache=mean("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"),
            prompt_tokens=total("vllm:prompt_tokens_total", "vllm:prompt_tokens"),
            generation_tokens=total("vllm:generation_tokens_total", "vllm:generation_tokens"),
            ttft_sum=total("vllm:time_to_first_token_seconds_sum"),
            ttft_count=total("vllm:time_to_first_token_seconds_count"),
        )

    def questions(self, model: str | None, max_tokens: int) -> tuple[Question, ...]:
        named = {"model": model} if model else {}
        # Streamed, so the first token can be timed.
        written = {**named, "max_tokens": max_tokens, "temperature": 0, "stream": True}
        return (
            Question(InstanceTestKind.CHAT, "/v1/chat/completions",
                     {**written, "messages": [{"role": "user", "content": TEST_MESSAGE}]}),
            Question(InstanceTestKind.COMPLETION, "/v1/completions", {**written, "prompt": TEST_COMPLETION}),
            Question(InstanceTestKind.EMBEDDING, "/v1/embeddings", {**named, "input": TEST_MESSAGE}),
        )

    def read_answer(self, kind: InstanceTestKind, status: int, body: str) -> Answer:
        whole = _dict(_from_json(body, lambda found: found))
        if status != 200:
            message = _error_message(whole) or UNNAMED_ERROR
            refused = status in _REFUSED or (_REFUSAL in message and status not in _NO_ACCESS)
            return Answer(refused=refused, error=message)
        if kind is not InstanceTestKind.EMBEDDING:
            return _read_stream(kind, body)
        vector = _from_json(body, lambda found: found["data"][0]["embedding"])
        return Answer(finished=isinstance(vector, list), error=_error_message(whole), code=_error_code(whole))
