"""Parsing of a hotel ``notice`` into a room-hold plan.

A hold notice (observed in a practice run) reads like: "A safety inspector is coming. Rooms 301
and 404 must be empty and clean at 17:18 and stay that way for one hour. Guests in those rooms
need to be moved." The final run will have a different problem, so the parser is generic: it
extracts *which rooms*, *from when* and *for how long*. Anything else (no rooms, no start time)
yields ``None`` and the caller logs it loudly and takes no action.

The LLM does the extraction; this module validates every field in code so a bad answer can
never hold the wrong rooms. A strict regex parser is the fallback.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from hotel_agent.domain.clock import format_clock, parse_clock
from hotel_agent.domain.rooms import ALL_ROOMS

MAX_HOLD_MINUTES = 16 * 60  # a hotel day is 16 hours long

_ROOM_RE = re.compile(r"\b([1-4]0[1-5])\b")
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap]m)?\b|\b(\d{1,2})\s*([ap]m)\b", re.IGNORECASE)
_HOLD_WORDS_RE = re.compile(
    r"\b(empty|vacant|vacate|unoccupied|no guests?|free of guests?|cleared?|moved?)\b", re.IGNORECASE
)
_WORD_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_DURATION_RE = re.compile(
    r"\b(\d+|an?|one|two|three|four|five|six)\s*(hours?|hrs?|minutes?|mins?)\b", re.IGNORECASE
)
_HALF_HOUR_RE = re.compile(r"\bhalf an hour\b|\bhalf-hour\b|\b30[- ]minutes?\b", re.IGNORECASE)


@dataclass(frozen=True)
class NoticePlan:
    """Rooms to keep empty and clean from ``start`` to ``end`` (``HH:MM`` hotel clock)."""

    rooms: tuple[str, ...]
    start: str
    end: str
    duration_known: bool
    source: Literal["llm", "fallback"]


def _build_plan(
    rooms: Any,
    start: Any,
    duration_minutes: Any,
    source: Literal["llm", "fallback"],
    day_end: str,
) -> NoticePlan | None:
    """Validate raw fields; None if rooms or the start time are missing or invalid."""
    if not isinstance(rooms, (list, tuple)):
        return None
    valid_rooms = tuple(dict.fromkeys(str(r).strip() for r in rooms if str(r).strip() in ALL_ROOMS))
    start_secs = parse_clock(start) if isinstance(start, str) else None
    if not valid_rooms or start_secs is None:
        return None
    day_end_secs = parse_clock(day_end) or 22 * 3600.0
    try:
        minutes = int(duration_minutes) if duration_minutes is not None else None
    except (TypeError, ValueError):
        minutes = None
    if minutes is not None and not 1 <= minutes <= MAX_HOLD_MINUTES:
        minutes = None
    end_secs = start_secs + minutes * 60 if minutes is not None else day_end_secs
    return NoticePlan(
        rooms=valid_rooms,
        start=format_clock(start_secs),
        end=format_clock(min(end_secs, 86399.0)),
        duration_known=minutes is not None,
        source=source,
    )


def plan_from_llm(raw: dict[str, Any], day_end: str) -> NoticePlan | None:
    """Plan from the LLM's JSON, or None if it says this is not a room hold or is invalid."""
    if raw.get("hold") is not True:
        return None
    return _build_plan(raw.get("rooms"), raw.get("start"), raw.get("duration_minutes"), "llm", day_end)


def _first_clock(text: str) -> str | None:
    match = _TIME_RE.search(text)
    if not match:
        return None
    if match.group(1) is not None:
        hour, minute, meridiem = int(match.group(1)), match.group(2), match.group(3)
    else:
        hour, minute, meridiem = int(match.group(4)), "00", match.group(5)
    candidate = f"{hour}:{minute}{meridiem or ''}"
    return format_clock(secs) if (secs := parse_clock(candidate)) is not None else None


def _duration_minutes(text: str) -> int | None:
    if _HALF_HOUR_RE.search(text):
        return 30
    match = _DURATION_RE.search(text)
    if not match:
        return None
    raw = match.group(1).lower()
    amount = int(raw) if raw.isdigit() else _WORD_NUMBERS[raw]
    return amount * 60 if match.group(2).lower().startswith("h") else amount


def parse_notice_fallback(text: str, day_end: str) -> NoticePlan | None:
    """Strict regex parser: needs room numbers, a start time and 'empty/vacate/move' wording."""
    if not text or not _HOLD_WORDS_RE.search(text):
        return None
    rooms = list(dict.fromkeys(_ROOM_RE.findall(text)))
    return _build_plan(rooms, _first_clock(text), _duration_minutes(text), "fallback", day_end)
