"""Whether a model answers: ask it one tiny question, and decide what its answer says."""

import json
import secrets
import time
from collections.abc import Callable
from http import HTTPStatus

import asyncssh

from api.db.base import utcnow
from api.enums import InstanceTestKind
from api.enums import InstanceTestResult as R
from api.history.clean import mask, strip_ansi
from api.schemas.instance_test import InstanceTestRead
from api.watch.frameworks import Answer, Framework, Question
from api.watch.shell import CantReachPort, PortClosed, PostAnswer, ServerShell
from api.watch.usage import UsagePoint

# The most characters shown of what the model or vLLM wrote.
SHOWN_LENGTH = 200
# The least time a question gets, in seconds. curl takes 0 for no limit at all.
LEAST_TIME = 0.1
NEEDS_KEY = "vLLM requires an API key that is not known to vservx."
# What went wrong, in a few words.
DROPPED = "connection dropped"
PORT_CLOSED = "port closed"
NOT_SENT = "request not sent"
# How far the request got.
CONNECTION_LOST = "vservx lost its connection to the server. It is not known whether the model received the test."
NO_REPLY = "vLLM closed the connection without answering. The model may not have received the test."
BROKE_OFF = "vLLM accepted the test, then closed the connection before the answer was complete."
ACCEPTED = "vLLM accepted the test, but the model did not answer."
UNCONFIRMED = "vLLM did not confirm receipt of the test. The model may not have received it."


def why_no_answer(points: list[UsagePoint]) -> R:
    """Busy, stuck or unknown, from the usage readings taken while nothing came, oldest first.

    - The first reading also covers time before the test, so it's left out.
    - Busy: the instance took in or produced tokens for others meanwhile.
    - Stuck: it did neither.
    """
    rates = [rate for point in points[1:] for rate in (point.tokens_in_per_s, point.tokens_out_per_s)
             if rate is not None]
    if not rates:
        return R.NO_ANSWER
    return R.BUSY if max(rates) > 0 else R.STUCK


def _named(status: int) -> str:
    """A status code with its name: "503 Service Unavailable"."""
    try:
        return f"{status} {HTTPStatus(status).phrase}"
    except ValueError:
        return str(status)


async def ask(shell: ServerShell, host: str, port: int, framework: Framework, model: str | None, api_key: str | None,
              usage: Callable[[], list[UsagePoint]], timeout: float, max_tokens: int) -> InstanceTestRead:
    """Ask the framework's questions until the model takes one, and say what came of it.

    - `timeout` covers all the questions together.
    - `usage` returns the readings taken since the test began, oldest first.
    """

    def shown(text: str) -> str:
        # Masked before it's cut: half a secret isn't recognised any more.
        return mask(strip_ansi(text), (api_key,) if api_key else ())[:SHOWN_LENGTH]

    def not_tested(problem: str, message: str) -> InstanceTestRead:
        return InstanceTestRead(result=R.NOT_TESTED, at=utcnow(), problem=problem, message=message)

    headers = {"Content-Type": "application/json", "X-Request-Id": f"vservx-test-{secrets.token_hex(4)}"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    began = time.monotonic()
    # The first refusal: its status, and vLLM's reason.
    refused_with, refusal = "", None
    for question in framework.questions(model, max_tokens):
        left = max(began + timeout - time.monotonic(), LEAST_TIME)
        try:
            reply = await shell.http_post(host, port, question.path, headers, json.dumps(question.body), left)
        except PortClosed:
            return InstanceTestRead(
                result=R.NOT_WORKING, at=utcnow(), problem=PORT_CLOSED,
                message=f"Port {port} does not accept connections. The model did not receive the test.")
        except CantReachPort as exc:
            return not_tested(NOT_SENT, shown(f"{exc}."))
        except (asyncssh.Error, OSError):
            return not_tested(DROPPED, CONNECTION_LOST)
        waited = time.monotonic() - began
        if reply.timed_out and not await shell.alive():
            return not_tested(DROPPED, CONNECTION_LOST)
        if reply.status in (401, 403):
            return not_tested(f"HTTP {_named(reply.status)}", NEEDS_KEY)
        answer = framework.read_answer(question.kind, reply.status, reply.body) if reply.status else Answer()
        if not answer.refused:
            read = _read(framework, question, reply, answer, usage, refusal, shown)
            if read.result in (R.BUSY, R.STUCK, R.NO_ANSWER):
                # Nothing came since the test began, not only since its last question.
                read.seconds = waited
            return read
        if refusal is None:
            refused_with, refusal = f"HTTP {_named(reply.status)}", shown(answer.error or "")
    return not_tested(refused_with, f"vLLM refused every type of test request. Its reply to the chat message: {refusal}")


def _read(framework: Framework, question: Question, reply: PostAnswer, answer: Answer,
          usage: Callable[[], list[UsagePoint]], refusal: str | None, shown: Callable[[str], str]) -> InstanceTestRead:
    """What the answer to a question the model took says. `refusal`: why it didn't take the one before."""
    read = InstanceTestRead(
        result=R.NOT_WORKING, at=utcnow(), kind=question.kind if reply.status == 200 else None,
        first_token_seconds=reply.seconds_until(
            lambda body: bool(framework.read_answer(question.kind, reply.status, body).text)),
        seconds=reply.seconds, text=shown(answer.text), thinking=answer.thinking,
    )
    if answer.error is not None:
        read.message = shown(answer.error)
        if reply.status != 200:
            read.problem = f"HTTP {_named(reply.status)}"
        else:
            read.problem = f"error {_named(answer.code)} during the answer" if answer.code else "error during the answer"
    elif answer.finished:
        read.result = R.WORKING
        read.message = refusal if question.kind is InstanceTestKind.COMPLETION else None
    elif not reply.timed_out:
        read.problem = DROPPED
        read.message = BROKE_OFF if reply.status else NO_REPLY
    elif answer.text:
        read.result = R.SLOW
    else:
        points = usage()
        read.result = why_no_answer(points)
        if question.kind is not InstanceTestKind.EMBEDDING:
            # The others are streamed: vLLM sends its status when it accepts one, before the first token.
            read.message = ACCEPTED if reply.status else UNCONFIRMED
        if points:
            read.running, read.waiting = points[-1].running, points[-1].waiting
    return read
