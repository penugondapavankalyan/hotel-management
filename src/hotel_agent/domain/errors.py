"""Domain error codes and human-readable explanations for room assignment validation."""

from __future__ import annotations

from enum import StrEnum


class AssignmentError(StrEnum):
    """Error codes returned when a room assignment violates hotel domain rules."""

    ROOM_UNKNOWN = "ROOM_UNKNOWN"
    ROOM_OCCUPIED = "ROOM_OCCUPIED"
    ROOM_DIRTY = "ROOM_DIRTY"
    ROOM_TOO_SMALL = "ROOM_TOO_SMALL"
    STEP_FREE_VIOLATION = "STEP_FREE_VIOLATION"
    ROOM_RESERVED = "ROOM_RESERVED"
    CLEANER_INSIDE = "CLEANER_INSIDE"
    PREFERENCE_VIOLATION = "PREFERENCE_VIOLATION"

    @property
    def message(self) -> str:
        """Human-readable explanation of why this assignment is invalid."""
        match self:
            case AssignmentError.ROOM_UNKNOWN:
                return "The specified room does not exist in the hotel."
            case AssignmentError.ROOM_OCCUPIED:
                return "The room is currently occupied by another guest."
            case AssignmentError.ROOM_DIRTY:
                return "The room is dirty and has not been cleaned yet."
            case AssignmentError.ROOM_TOO_SMALL:
                return "The room size is smaller than the required room type."
            case AssignmentError.STEP_FREE_VIOLATION:
                return "Guests requiring step-free access must be assigned to floor 1."
            case AssignmentError.ROOM_RESERVED:
                return "The room is reserved for another overlapping booking."
            case AssignmentError.CLEANER_INSIDE:
                return "A cleaner is currently inside the room."
            case AssignmentError.PREFERENCE_VIOLATION:
                return "The room violates one or more guest preferences."
