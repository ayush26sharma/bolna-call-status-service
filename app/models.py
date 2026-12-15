"""Request and response models."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)

Status = Literal["initiated", "ringing", "in-progress", "completed", "failed"]

# Position in the call lifecycle. A call only moves forward; completed and failed are both final,
# so they share the top rank.
STATUS_RANK: dict[str, int] = {
    "initiated": 1,
    "ringing": 2,
    "in-progress": 3,
    "completed": 4,
    "failed": 4,
}
FINAL_RANK = 4

# 1-255 characters (the same limit as the table's CHECK) and no NUL, which Postgres text can't
# hold. No character-set rule: provider IDs can contain characters such as + / = @.
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[^\x00]+$")]


class WebhookEvent(BaseModel):
    """One call-status webhook, as the provider sends it."""

    # Unknown top-level fields are ignored (pydantic's default), so a provider adding a field
    # doesn't break ingestion. NaN and Infinity are rejected anywhere in the payload: they are
    # not valid JSON and Postgres can't store them.
    model_config = ConfigDict(allow_inf_nan=False)

    event_id: Identifier
    call_id: Identifier
    status: Status
    timestamp: AwareDatetime  # without a timezone, two timestamps can't be compared safely
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def readable_in_utc(cls, value: datetime) -> datetime:
        # Postgres would store it, but Python can't read back a UTC time outside years 1-9999.
        try:
            value.astimezone(UTC)
        except OverflowError:
            raise ValueError("timestamp is out of range") from None
        return value

    @field_validator("metadata", mode="before")
    @classmethod
    def null_metadata_is_empty(cls, value: object) -> object:
        return {} if value is None else value


class Outcome(StrEnum):
    APPLIED = "applied"  # stored, and now the call's current state
    STALE = "stale"  # stored, but the call was already further along; the state is unchanged
    DUPLICATE = "duplicate"  # this event_id was already stored: same call, status and time
    CONFLICT = "conflict"  # this event_id was already stored for a different call, status or time


class WebhookAck(BaseModel):
    event_id: str
    call_id: str
    result: Outcome


class CallState(BaseModel):
    call_id: str
    status: Status
    status_at: datetime  # the provider's timestamp of the event that set the status
    status_event_id: str
    metadata: dict[str, JsonValue]  # the metadata of that same event
    is_terminal: bool
    # True when the call has both a completed and a failed event. The state still follows the
    # ordering rule, but contradictory final events point at a provider problem worth a look.
    terminal_conflict: bool
    updated_at: datetime


class CallEvent(BaseModel):
    event_id: str
    status: Status
    timestamp: datetime  # the provider's clock
    received_at: datetime  # our clock
    metadata: dict[str, JsonValue]
