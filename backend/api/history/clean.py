"""Making vLLM's output safe to keep and show: secrets masked, request lines marked, long lines cut,
levels found, and each read capped.

- Runs on every line before it's stored or shown, the live tail included.
- Masking is best-effort: a secret in a shape not listed here gets through. That's why request lines
  are dropped by default and logs are shown only to the server's workspace.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from api.history.types import LOG_LEVELS, LogLimits, LogLine
from api.snapshots.secrets import SECRET_FLAGS, is_secret_env, placeholder

# Python names vLLM prints its secret arguments under (Namespace(...), "non-default args").
_SECRET_ARGS = {"api_key": "VLLM_API_KEY", "hf_token": "HF_TOKEN"}
_QUOTED = r"""('[^']*'|"[^"]*")"""
# --api-key xyz, --api-key=xyz, and in an argv list: '--api-key', 'xyz'.
_FLAG = re.compile(r"(--api-key|--hf-token)(=|\s+)" + r"""('[^']*'|"[^"]*"|[^\s'",\])]+)""")
_FLAG_IN_LIST = re.compile(r"""(['"])(--api-key|--hf-token)\1(,\s*)""" + _QUOTED)
# api_key='xyz' (Namespace), and 'api_key': 'xyz' or 'api_key': ['xyz'] (a dict).
_ARG_REPR = re.compile(r"\b(api_key|hf_token)=" + _QUOTED)
_ARG_IN_DICT = re.compile(r"""(['"])(api_key|hf_token)\1(:\s*)(\[[^\]]*\]|""" + _QUOTED[1:-1] + ")")
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+")
_HF_TOKEN = re.compile(r"\bhf_[A-Za-z0-9]{30,}")
# Env-style names only: is_secret_env would also catch Python names such as tokenizer and max_tokens.
_ENV = re.compile(r"""\b([A-Z][A-Z0-9_]*)=('[^']*'|"[^"]*"|[^\s'",;)\]}]+)""")
_ENV_IN_DICT = re.compile(r"""(['"])([A-Z][A-Z0-9_]*)\1(:\s*)""" + _QUOTED)
_PLACEHOLDER = re.compile(r"""['"]?<[A-Za-z0-9_]+>['"]?""")
# Colour codes, when vLLM writes to a terminal.
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# vLLM's request logger, and access-log lines: they can hold prompts and who asked.
_REQUEST = re.compile(
    r"Received request|Added request|Finished request|Generated response|prompt:|prompt_token_ids"
    r'|"(GET|POST|PUT|PATCH|DELETE) /\S* HTTP/[\d.]+" \d{3}'
)
_LEVEL = re.compile(rf"\b({'|'.join(LOG_LEVELS)})\b")
# How many characters from the start a level word may be: vLLM's sometimes follows "(APIServer pid=1) ".
LEVEL_WITHIN = 40


@dataclass(frozen=True)
class RawLine:
    at: datetime
    # stdout or stderr
    stream: str
    text: str
    # journald's PRIORITY, 0 (emergency) to 7 (debug); None for Docker.
    priority: int | None = None


@dataclass(frozen=True)
class CleanPolicy:
    # The server's "Keep request lines" switch.
    keep_requests: bool
    # Known secret values, such as the instance's API key: masked wherever they appear.
    secrets: tuple[str, ...]
    limits: LogLimits


@dataclass(frozen=True)
class Cleaned:
    lines: tuple[LogLine, ...]
    dropped_requests: int
    # Lines left out by the cap, oldest first.
    skipped: int


def strip_ansi(text: str) -> str:
    """The text without terminal colour codes."""
    return _ANSI.sub("", text)


def mask(text: str, secrets: Sequence[str] = ()) -> str:
    """The text with every secret shape listed above replaced by its placeholder."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, placeholder("VLLM_API_KEY"))
    text = _FLAG_IN_LIST.sub(lambda m: f"{m[1]}{m[2]}{m[1]}{m[3]}'{placeholder(SECRET_FLAGS[m[2]])}'", text)
    text = _FLAG.sub(lambda m: m[1] + m[2] + placeholder(SECRET_FLAGS[m[1]]), text)
    text = _ARG_REPR.sub(lambda m: f"{m[1]}='{placeholder(_SECRET_ARGS[m[1]])}'", text)
    text = _ARG_IN_DICT.sub(lambda m: f"{m[1]}{m[2]}{m[1]}{m[3]}'{placeholder(_SECRET_ARGS[m[2]])}'", text)
    text = _BEARER.sub("Bearer " + placeholder("TOKEN"), text)
    text = _HF_TOKEN.sub(placeholder("HF_TOKEN"), text)
    text = _ENV.sub(lambda m: _env(m[0], m[1], m[2], f"{m[1]}={placeholder(m[1])}"), text)
    return _ENV_IN_DICT.sub(lambda m: _env(m[0], m[2], m[4], f"{m[1]}{m[2]}{m[1]}{m[3]}'{placeholder(m[2])}'"), text)


def _env(found: str, name: str, value: str, masked: str) -> str:
    # A value that's already a placeholder, or None, has nothing to hide.
    if not is_secret_env(name) or _PLACEHOLDER.fullmatch(value) or value == "None":
        return found
    return masked


def _truncate(text: str, line_bytes: int) -> str:
    encoded = text.encode()
    if len(encoded) <= line_bytes:
        return text
    kept = encoded[:line_bytes].decode(errors="ignore")
    return f"{kept} … [truncated {len(encoded) - len(kept.encode())} bytes]"


def _level(line: RawLine, text: str, previous: str | None) -> str | None:
    """journald's priority; otherwise a level word near the start; otherwise the line before's."""
    if line.priority is not None:
        return "ERROR" if line.priority <= 3 else "WARNING" if line.priority == 4 else "INFO" if line.priority <= 6 else "DEBUG"
    found = _LEVEL.search(text[:LEVEL_WITHIN])
    return found[1] if found else previous


def clean(lines: Sequence[RawLine], policy: CleanPolicy, previous_level: str | None = None) -> Cleaned:
    """The lines to keep, in order: masked, request lines dropped unless kept, cut to size, levelled.

    - `previous_level` is the level of the line before these, so a traceback continuing it keeps its level.
    - Beyond lines_per_read, the newest are kept behind one "<N> lines skipped" line.
    """
    kept: list[LogLine] = []
    dropped = 0
    level = previous_level
    for line in lines:
        text = mask(strip_ansi(line.text), policy.secrets)
        request = _REQUEST.search(text) is not None
        level = _level(line, text, level)
        if request and not policy.keep_requests:
            dropped += 1
            continue
        kept.append(LogLine(at=line.at, stream=line.stream, level=level, request=request,
                            text=_truncate(text, policy.limits.line_bytes)))
    skipped = max(0, len(kept) - policy.limits.lines_per_read)
    if skipped:
        kept = kept[skipped:]
        marker = LogLine(at=kept[0].at, stream="stdout", level="INFO", request=False, text=f"{skipped} lines skipped")
        kept.insert(0, marker)
    return Cleaned(lines=tuple(kept), dropped_requests=dropped, skipped=skipped)
