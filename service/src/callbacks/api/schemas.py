"""Request and response bodies."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from callbacks.core.config import get_settings

_settings = get_settings()


class Mode(StrEnum):
    SYNC = "sync"
    ASYNC = "async"


class Status(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    RETRY_SCHEDULED = "retry_scheduled"
    DELIVERED = "delivered"
    DEAD = "dead"


def _reject_nul(value: str) -> str:
    """Rejects the one character that Postgres can't store in a text column."""
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


_Stored = AfterValidator(_reject_nul)


class SyncRequest(BaseModel):
    """The input of the work."""

    model_config = ConfigDict(extra="forbid", strict=True)

    text: Annotated[
        str,
        Field(
            min_length=1,
            max_length=_settings.max_text_chars,
            description="The text to derive a key from. The service doesn't keep it "
            "after the work finishes.",
            examples=["hello world"],
        ),
        _Stored,
    ]
    salt: Annotated[
        str,
        Field(min_length=1, max_length=256, description="The salt.", examples=["demo-salt"]),
        _Stored,
    ]
    iterations: Annotated[
        int,
        Field(
            ge=1,
            le=_settings.max_iterations,
            description="The number of PBKDF2 iterations. More iterations take longer.",
            examples=[100000],
        ),
    ]


class AsyncRequest(SyncRequest):
    """The input of the work, and where to send the result."""

    callback_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=_settings.max_url_chars,
            description="The HTTPS URL that receives the signed result as a `POST` request.",
            examples=["https://example.com/hooks/callbacks"],
        ),
        _Stored,
    ]


class SyncResult(BaseModel):
    id: UUID
    mode: Mode
    status: Status
    digest_hex: str = Field(description="The derived key, as 64 hexadecimal characters.")
    iterations: int
    created_at: datetime
    finished_at: datetime


class Accepted(BaseModel):
    id: UUID = Field(description="The ID to use with `GET /requests/{id}`.")
    mode: Mode
    status: Status
    created_at: datetime


class RequestSummary(BaseModel):
    id: UUID
    mode: Mode
    status: Status
    salt: str
    iterations: int
    callback_url: str | None = None
    idempotency_key: str | None = None
    digest_hex: str | None = Field(default=None, description="Set when the work succeeds.")
    error: dict[str, Any] | None = Field(
        default=None, description="A problem object. Set when the work fails."
    )
    attempts: int = Field(description="How many times a worker started the work.")
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class RequestList(BaseModel):
    items: list[RequestSummary] = Field(description="The requests, newest first.")


class Attempt(BaseModel):
    attempt_no: int
    started_at: datetime
    duration_ms: int
    http_status: int | None = Field(
        default=None, description="The status your endpoint returned, if it answered."
    )
    outcome: str = Field(description="`delivered`, `retry`, or `dead`.")
    error_kind: str | None = Field(
        default=None, description="A coarse reason for a failure, such as `timeout`."
    )


class Delivery(BaseModel):
    status: DeliveryStatus
    attempt_count: int
    next_attempt_at: datetime | None = Field(
        default=None, description="When the next attempt is due. Set while a retry is scheduled."
    )
    delivered_at: datetime | None = None
    last_error: str | None = None
    attempts: list[Attempt] = Field(description="Every callback attempt, oldest first.")


class RequestDetail(RequestSummary):
    delivery: Delivery | None = Field(
        default=None,
        description="The state of the callback. Set for an async request after its work finishes.",
    )


class Redelivery(BaseModel):
    id: UUID
    delivery_status: DeliveryStatus


class Health(BaseModel):
    status: str


class SignupRequest(BaseModel):
    """What a new caller can choose. Every field is optional."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=40,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
            description="A label for the caller. The service adds a random suffix to it, "
            "so two callers can ask for the same name. Left out, the service picks one.",
            examples=["billing-service"],
        ),
    ] = None


class CallerRecord(BaseModel):
    id: UUID
    name: str = Field(examples=["billing-service-1a2b3c4d"])
    rate_per_sec: int = Field(description="Rate-limit tokens added per second.")
    burst: int = Field(description="The most rate-limit tokens the caller can save up.")
    max_outstanding: int = Field(
        description="The most async requests that can be unfinished or undelivered at once."
    )
    created_at: datetime


class NewCaller(CallerRecord):
    api_key: str = Field(
        description="The bearer token for every other endpoint. This response is the only "
        "place it appears: the service stores a hash of it.",
        examples=["cb_EXAMPLE-not-a-real-key"],
    )
    webhook_secret: str = Field(
        description="The secret that signs this caller's callbacks. Shown only here.",
        examples=["whsec_ZXhhbXBsZS1zZWNyZXQ="],
    )


class CallerInfo(CallerRecord):
    """A caller's own record. It never holds a key or a secret."""

    key_rotated_at: datetime | None = Field(
        default=None, description="When the API key was last rotated. Null if never."
    )
    webhook_secret_rotated_at: datetime | None = Field(
        default=None, description="When the webhook secret was last rotated. Null if never."
    )
    previous_api_key_valid_until: datetime | None = Field(
        default=None,
        description="Set while the API key from before the last rotation still "
        "authenticates. Null when no previous key is valid.",
    )
    previous_webhook_secret_valid_until: datetime | None = Field(
        default=None,
        description="Set while callbacks are also signed with the webhook secret from "
        "before the last rotation. Null when only the current secret signs.",
    )


class RotateRequest(BaseModel):
    """How long the credential that's replaced stays valid."""

    model_config = ConfigDict(extra="forbid", strict=True)

    expire_previous_in_s: Annotated[
        int,
        Field(
            ge=0,
            le=_settings.max_rotation_overlap_s,
            description="The number of seconds the replaced credential stays valid. "
            "`0` ends it at once.",
            examples=[3600],
        ),
    ] = 86_400


class RotatedApiKey(BaseModel):
    api_key: str = Field(
        description="The new API key. This response is the only place it appears.",
        examples=["cb_EXAMPLE-not-a-real-key"],
    )
    key_rotated_at: datetime
    previous_api_key_valid_until: datetime | None = Field(
        default=None, description="Until when the replaced key authenticates. Null if it ended."
    )


class RotatedWebhookSecret(BaseModel):
    webhook_secret: str = Field(
        description="The new webhook secret. This response is the only place it appears.",
        examples=["whsec_ZXhhbXBsZS1zZWNyZXQ="],
    )
    webhook_secret_rotated_at: datetime
    previous_webhook_secret_valid_until: datetime | None = Field(
        default=None,
        description="Until when callbacks also carry a signature made with the replaced "
        "secret. Null if it ended.",
    )
