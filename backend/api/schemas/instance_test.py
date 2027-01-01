"""Testing an instance with one tiny request."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from api.enums import InstanceTestKind, InstanceTestResult


class InstanceTestRead(BaseModel):
    # Defaults would otherwise mark fields optional in the OpenAPI response schema.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    result: InstanceTestResult
    # When it ended.
    at: datetime
    # The kind of request the model took. Null when it took none.
    kind: InstanceTestKind | None = None
    # Null for an embedding, and when the server is reached with curl.
    first_token_seconds: float | None = None
    # Until the answer finished or was given up on.
    seconds: float | None = None
    # The start of what the model wrote, or of its thinking when that's all there is.
    text: str = ""
    thinking: bool = False
    # What went wrong, in a few words, such as "HTTP 503 Service Unavailable". Null when nothing did, or nothing came.
    problem: str | None = None
    # vLLM's reason, or how far the request got.
    message: str | None = None
    # Requests in the latest reading, when nothing came. This test's own may be one of them.
    running: float | None = None
    waiting: float | None = None
