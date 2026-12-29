from datetime import UTC, datetime, timedelta

from api.config import Settings
from api.history.clean import CleanPolicy, RawLine, clean
from api.history.types import LogLimits

T0 = datetime(2026, 11, 21, 10, tzinfo=UTC)
LIMITS = LogLimits.from_settings(Settings(_env_file=None))
POLICY = CleanPolicy(keep_requests=False, secrets=(), limits=LIMITS)

NAMESPACE = ("INFO 11-21 10:00:00 [api_server.py:1043] args: Namespace(host=None, port=8000, "
             "api_key='sk-test-123', model='Qwen/Qwen3-8B')")
NON_DEFAULT = ("(APIServer pid=1) INFO 11-21 10:00:00 [utils.py:326] non-default args: "
               "{'model': 'Qwen/Qwen3-8B', 'api_key': ['sk-test-123']}")
HF_ENV = "HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz0123456789"
BEARER = "Authorization: Bearer abc.def.ghi"


def _raw(*texts: str, priority: int | None = None) -> list[RawLine]:
    return [RawLine(T0 + timedelta(seconds=i), "stdout", text, priority) for i, text in enumerate(texts)]


def _texts(policy: CleanPolicy, *texts: str) -> list[str]:
    return [line.text for line in clean(_raw(*texts), policy).lines]


def test_masks_known_shapes() -> None:
    out = "\n".join(_texts(POLICY, NAMESPACE, NON_DEFAULT, HF_ENV, BEARER))
    for secret in ("sk-test-123", "hf_abcdefghijklmnopqrstuvwxyz0123456789", "abc.def.ghi"):
        assert secret not in out
    assert "<VLLM_API_KEY>" in out and "<HF_TOKEN>" in out
    # Ordinary settings stay readable.
    assert "model='Qwen/Qwen3-8B'" in out


def test_masks_known_value_anywhere() -> None:
    policy = CleanPolicy(keep_requests=False, secrets=("s3cr3t",), limits=LIMITS)
    assert _texts(policy, "x s3cr3t y") == ["x <VLLM_API_KEY> y"]


def test_request_lines_dropped_unless_kept() -> None:
    lines = ("INFO 11-21 10:00:01 [logger.py:43] Received request chatcmpl-1: prompt: 'hi'",
             'INFO:     10.0.0.1:5 - "POST /v1/chat/completions HTTP/1.1" 200 OK')
    dropped = clean(_raw(*lines), POLICY)
    assert (dropped.lines, dropped.dropped_requests) == ((), 2)
    kept = clean(_raw(*lines), CleanPolicy(keep_requests=True, secrets=(), limits=LIMITS))
    assert [line.request for line in kept.lines] == [True, True]


def test_truncates_long_lines() -> None:
    [line] = clean(_raw("x" * 10_000), POLICY).lines
    assert line.text.endswith("… [truncated 1808 bytes]")


def test_levels_parse_and_inherit() -> None:
    lines = clean(_raw("ERROR 11-21 10:00:00 [engine.py:1] boom", '  File "x.py", line 1'), POLICY).lines
    assert [line.level for line in lines] == ["ERROR", "ERROR"]
    assert clean(_raw("started", priority=4), POLICY).lines[0].level == "WARNING"


def test_caps_keeping_newest() -> None:
    raw = _raw(*(f"INFO line {i}" for i in range(LIMITS.lines_per_read + 3)))
    cleaned = clean(raw, POLICY)
    assert len(cleaned.lines) == LIMITS.lines_per_read + 1
    assert cleaned.lines[0].text == "3 lines skipped" and cleaned.skipped == 3
    assert cleaned.lines[-1].text == raw[-1].text
