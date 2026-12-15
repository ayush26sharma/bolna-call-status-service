"""Request and response models."""

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, JsonValue

Status = Literal["initiated", "ringing", "in-progress", "completed", "failed"]


class WebhookEvent(BaseModel):
    """One call-status webhook, as the provider sends it."""

    event_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    status: Status
    timestamp: AwareDatetime  # without a timezone, two timestamps can't be compared safely
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class Outcome(StrEnum):
    RECORDED = "recorded"  # a new event, now stored
    DUPLICATE = "duplicate"  # this event_id was already stored with the same payload
    CONFLICT = "conflict"  # this event_id was already stored with a different payload


class WebhookAck(BaseModel):
    event_id: str
    call_id: str
    result: Outcome
