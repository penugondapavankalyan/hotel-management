"""Domain sub-package: rooms, error codes, validator, and ranking helpers."""

from hotel_agent.domain.clock import format_clock, parse_clock
from hotel_agent.domain.errors import AssignmentError
from hotel_agent.domain.rooms import (
    ALL_ROOMS,
    RoomType,
    floor_of,
    is_valid_room,
    list_all_rooms,
    needed_room_type,
    normalise_room_type,
    type_of,
)
from hotel_agent.domain.validator import (
    BookingNeeds,
    RoomPreferences,
    RoomState,
    ValidationResult,
    calculate_preference_score,
    is_better_room,
    rank_candidates,
    room_ranking_key,
    validate_assignment,
)

__all__ = [
    "ALL_ROOMS",
    "AssignmentError",
    "BookingNeeds",
    "RoomPreferences",
    "RoomState",
    "RoomType",
    "ValidationResult",
    "calculate_preference_score",
    "floor_of",
    "format_clock",
    "parse_clock",
    "is_better_room",
    "is_valid_room",
    "list_all_rooms",
    "needed_room_type",
    "normalise_room_type",
    "rank_candidates",
    "room_ranking_key",
    "type_of",
    "validate_assignment",
]
