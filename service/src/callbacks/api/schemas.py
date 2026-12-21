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
