"""Domain definitions and helpers for hotel rooms and room types.

The hotel has 20 rooms across 4 floors:
- Floor is the first digit (101-105 -> floor 1, 401-405 -> floor 4).
- Room type is determined by the last digit:
  - 1, 2: Single (rank 1)
  - 3, 4: Double (rank 2)
  - 5: Family (rank 3)
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class RoomType(StrEnum):
    """Room type enum with rank ordering: SINGLE < DOUBLE < FAMILY."""

    SINGLE = "single"
    DOUBLE = "double"
    FAMILY = "family"

    @property
    def rank(self) -> int:
        """Numeric rank for suitability comparison (single=1, double=2, family=3)."""
        match self:
            case RoomType.SINGLE:
                return 1
            case RoomType.DOUBLE:
                return 2
            case RoomType.FAMILY:
                return 3

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, RoomType):
            return self.rank < other.rank
        return NotImplemented

    def __le__(self, other: Any) -> bool:
        if isinstance(other, RoomType):
            return self.rank <= other.rank
        return NotImplemented

    def __gt__(self, other: Any) -> bool:
        if isinstance(other, RoomType):
            return self.rank > other.rank
        return NotImplemented

    def __ge__(self, other: Any) -> bool:
        if isinstance(other, RoomType):
            return self.rank >= other.rank
        return NotImplemented


# Canonical list of all 20 rooms in the hotel (floors 1-4, suffixes 1-5).
ALL_ROOMS: tuple[str, ...] = tuple(
    f"{floor}0{suffix}" for floor in range(1, 5) for suffix in range(1, 6)
)
ALL_ROOMS_SET: frozenset[str] = frozenset(ALL_ROOMS)


def list_all_rooms() -> list[str]:
    """Return all 20 room identifiers as strings (e.g. '101' through '405')."""
    return list(ALL_ROOMS)


def is_valid_room(room: int | str | None) -> bool:
    """Check if the given room number is one of the hotel's 20 rooms."""
    if room is None:
        return False
    return str(room).strip() in ALL_ROOMS_SET


def floor_of(room: int | str) -> int:
    """Extract the floor number from the first digit of the room identifier.

    Raises:
        ValueError: If the room identifier is empty or invalid.
    """
    cleaned = str(room).strip()
    if not cleaned:
        raise ValueError(f"Invalid empty room identifier: {room!r}")
    first_char = cleaned[0]
    if not first_char.isdigit():
        raise ValueError(f"Room identifier does not start with a digit: {room!r}")
    return int(first_char)


def type_of(room: int | str) -> RoomType:
    """Determine the RoomType from the last digit of the room number.

    - 1, 2 -> Single
    - 3, 4 -> Double
    - 5 -> Family

    Raises:
        ValueError: If the room identifier is invalid or does not match hotel rules.
    """
    cleaned = str(room).strip()
    if not cleaned:
        raise ValueError(f"Invalid empty room identifier: {room!r}")
    last_char = cleaned[-1]
    match last_char:
        case "1" | "2":
            return RoomType.SINGLE
        case "3" | "4":
            return RoomType.DOUBLE
        case "5":
            return RoomType.FAMILY
        case _:
            raise ValueError(
                f"Unknown room type for room {room!r} (last digit must be 1-5)"
            )


def normalise_room_type(value: str | RoomType | Any) -> RoomType:
    """Normalise a booking room_type string to a RoomType enum.

    Case-insensitive and whitespace-tolerant.
    Raises ValueError with a clear message for unknown values.
    """
    if isinstance(value, RoomType):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        match cleaned:
            case "single":
                return RoomType.SINGLE
            case "double":
                return RoomType.DOUBLE
            case "family":
                return RoomType.FAMILY
            case _:
                raise ValueError(
                    f"Unknown room type {value!r}; expected 'single', 'double', or 'family'"
                )
    raise ValueError(f"Room type must be a string or RoomType, got {type(value).__name__}")


def needed_room_type(booked_type: str | RoomType, children: int | None = 0) -> RoomType:
    """Calculate the minimum required room type for a booking.

    User-confirmed rule: if children > 0, the booking requires a FAMILY room,
    regardless of whether a smaller room was booked.
    """
    if children and children > 0:
        return RoomType.FAMILY
    return normalise_room_type(booked_type)
