"""Request and response models."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, JsonValue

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


class WebhookEvent(BaseModel):
    """One call-status webhook, as the provider sends it."""

    event_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    status: Status
    timestamp: AwareDatetime  # without a timezone, two timestamps can't be compared safely
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class Outcome(StrEnum):
    APPLIED = "applied"  # stored, and now the call's current state
    STALE = "stale"  # stored, but the call was already further along; the state is unchanged
    DUPLICATE = "duplicate"  # this event_id was already stored with the same payload
    CONFLICT = "conflict"  # this event_id was already stored with a different payload


class WebhookAck(BaseModel):
    event_id: str
    call_id: str
    result: Outcome


class CallState(BaseModel):
    call_id: str
    status: Status
    status_at: datetime  # the provider's timestamp of the event that set the status
    status_event_id: str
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
