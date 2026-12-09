"""Tolerant pydantic schemas for the hotel API.

Exact field formats are not confirmed yet (plan Open Items 3 and 4), so every model
accepts unknown fields (`extra="allow"`) and almost every field is optional. Field
names below come only from the hotel brief. Raw values are kept as received.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# A room number or an id may arrive as int or str; the format is not confirmed.
Identifier = int | str


class EventType(StrEnum):
    """Event types listed in the hotel brief."""

    BOOKING_CREATED = "booking.created"
    BOOKING_CHANGED = "booking.changed"
    BOOKING_CANCELLED = "booking.cancelled"
    GUEST_ARRIVED = "guest.arrived"
    GUEST_CHECKED_OUT = "guest.checked_out"
    MESSAGE_RECEIVED = "message.received"
    CLEANING_FINISHED = "cleaning.finished"
    REPAIR_FINISHED = "repair.finished"
    NOTICE = "notice"


class ReplyTopic(StrEnum):
    """Topics allowed in `POST /reply`."""

    ROOM_PROBLEM = "room_problem"
    NOISE = "noise"
    LATE_ARRIVAL = "late_arrival"
    EARLY_CHECKIN = "early_checkin"
    REFUND = "refund"
    LOST_PROPERTY = "lost_property"
    SAFETY = "safety"
    QUESTION = "question"


ALLOWED_REPLY_TOPICS: frozenset[str] = frozenset(topic.value for topic in ReplyTopic)


class ApiModel(BaseModel):
    """Base for all API models: unknown fields are kept, not rejected."""

    model_config = ConfigDict(extra="allow")


class HotelResponse(ApiModel):
    """Base of every response: the brief says each answer carries `hotel_time`."""

    hotel_time: Any = None  # raw value; format unconfirmed (Open Item 3)


# --- GET responses ---------------------------------------------------------------


class StatusResponse(HotelResponse):
    """`GET /status`: observed ``{finished, ends_at, hotel_time}``."""

    finished: bool = False
    ends_at: str | None = None


class Room(ApiModel):
    """One entry of `GET /rooms`."""

    room: Identifier | None = None
    floor: int | None = None
    type: str | None = None
    occupied_by: Any = None
    clean: bool | None = None
    cleaner_inside: bool | None = None


class RoomsResponse(HotelResponse):
    """`GET /rooms`. The list key name is assumed to be `rooms` (unconfirmed)."""

    rooms: list[Room] = Field(default_factory=list)


class Booking(ApiModel):
    """One entry of `GET /bookings` (refreshed hourly, may be stale)."""

    booking_id: Identifier | None = None
    guest: Any = None
    room_type: str | None = None
    children: int | None = None
    step_free: bool | None = None
    nights: int | None = None
    status: str | None = None
    room: Identifier | None = None
    comment: str | None = None
    arrival_time: Any = None  # format unconfirmed (Open Item 3)
    checkout_due: Any = None  # format unconfirmed (Open Item 3)


class BookingsResponse(HotelResponse):
    """`GET /bookings`: one page of bookings (8 per page); `pages` is the total page count."""

    bookings: list[Booking] = Field(default_factory=list)
    page: int | None = None
    pages: int | None = None


class Event(ApiModel):
    """One entry of `GET /events`."""

    event_id: Identifier | None = None
    type: str | None = None
    occurred_at: Any = None
    data: dict[str, Any] | None = None


# TODO(Open Item 4): the brief says "use the `next` value from the last answer" but the
# exact field name is unconfirmed. This is the ONLY place that knows the cursor name;
# change it here after the first practice run.
EVENTS_CURSOR_FIELD = "next"


class EventsResponse(HotelResponse):
    """`GET /events?after=N` (max 50 events per call). List key assumed `events`."""

    events: list[Event] = Field(default_factory=list)

    @property
    def next_cursor(self) -> Identifier | None:
        """Cursor to pass as `after` on the next call, or None if absent."""
        extra = self.model_extra or {}
        value = extra.get(EVENTS_CURSOR_FIELD)
        return value if isinstance(value, (int, str)) else None


# --- POST bodies and responses ---------------------------------------------------


class AssignRequest(ApiModel):
    """Body of `POST /assign`."""

    booking_id: Identifier
    room: Identifier


class CleanRequest(ApiModel):
    """Body of `POST /clean`."""

    room: Identifier


class RepairRequest(ApiModel):
    """Body of `POST /repair`."""

    room: Identifier


class ReplyRequest(ApiModel):
    """Body of `POST /reply`; `topics` must come from the allowed list."""

    message_id: Identifier
    text: str
    topics: list[str]
    escalate: bool

    @field_validator("topics")
    @classmethod
    def _check_topics(cls, topics: list[str]) -> list[str]:
        invalid = sorted(set(topics) - ALLOWED_REPLY_TOPICS)
        if invalid:
            raise ValueError(f"invalid reply topics: {invalid}")
        return topics


class ActionResponse(HotelResponse):
    """Response of any POST. Contents beyond `hotel_time` are unconfirmed."""
