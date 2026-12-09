"""Pure domain validation and candidate ranking for room assignments.

This module enforces all hotel assignment rules without any external I/O or database access:
1. Room exists in the hotel (floors 1-4, suffixes 1-5).
2. Room is free (not occupied by another guest; occupied by same guest/booking is allowed).
3. Room is clean (clean is True).
4. No cleaner is currently inside the room (cleaner_inside is False).
5. Room size is suitable: room type rank >= needed room type rank.
   (If children > 0, needed type is automatically raised to FAMILY).
6. Step-free guests must be on Floor 1.
7. Room is not reserved for another overlapping booking (caller passes reserved flag).
8. Optional preferences (avoid_rooms, floors_avoided, floors_allowed, min/max floor).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hotel_agent.domain.errors import AssignmentError
from hotel_agent.domain.rooms import (
    RoomType,
    floor_of,
    is_valid_room,
    needed_room_type,
    type_of,
)


@dataclass(frozen=True)
class RoomPreferences:
    """Structured guest room preferences interpreted from comments or requests.

    To be populated by the LLM / comment-interpreter layer in later sub-tasks.
    """

    floors_allowed: list[int] | set[int] | None = None
    floors_avoided: list[int] | set[int] | None = None
    min_floor: int | None = None
    max_floor: int | None = None
    preferred_rooms: list[str] | set[str] | None = None
    avoid_rooms: list[str] | set[str] | None = None
    quiet: bool | None = None
    min_room_type: str | None = None  # comment asks for a bigger room (e.g. "bigger bed")
    step_free: bool | None = None  # comment implies step-free access (e.g. wheelchair)


@dataclass(frozen=True)
class BookingNeeds:
    """Minimal booking requirements needed for room validation and ranking."""

    room_type: str | RoomType
    children: int = 0
    step_free: bool = False
    guest: str | None = None
    booking_id: str | None = None


@dataclass(frozen=True)
class RoomState:
    """Working snapshot of a room's physical and operational state."""

    room: str
    clean: bool | None = True
    cleaner_inside: bool | None = False
    occupied_by: str | None = None
    floor: int | None = None
    type: str | RoomType | None = None


@dataclass(frozen=True)
class ValidationResult:
    """Result of an assignment validation check."""

    ok: bool
    error: AssignmentError | None = None
    reason: str | None = None

    @classmethod
    def success(cls) -> ValidationResult:
        """Create a successful validation result."""
        return cls(ok=True, error=None, reason=None)

    @classmethod
    def failure(cls, error: AssignmentError, reason: str | None = None) -> ValidationResult:
        """Create a failed validation result with an error code and explanation."""
        return cls(ok=False, error=error, reason=reason or error.message)


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    """Helper to extract an attribute from an object, dataclass, or dict."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def validate_assignment(
    booking_needs: BookingNeeds | Any,
    room_state: RoomState | Any,
    reserved_for_others: bool = False,
    preferences: RoomPreferences | None = None,
    *,
    strict_preferences: bool = True,
) -> ValidationResult:
    """Validate whether a room can be assigned to a booking under hotel domain rules.

    Args:
        booking_needs: Booking needs object or dict with room_type, children, step_free, guest/booking_id.
        room_state: Room state object, dict, or room number string.
        reserved_for_others: True if room is reserved for an overlapping booking.
        preferences: Optional structured room preferences.
        strict_preferences: If True, hard preference violations (avoided floors/rooms) return PREFERENCE_VIOLATION.

    Returns:
        ValidationResult indicating ok=True or ok=False with AssignmentError and reason.
    """
    # 1. Extract and validate room identifier
    raw_room = _get_attr(room_state, "room", room_state if isinstance(room_state, (int, str)) else None)
    if raw_room is None or not is_valid_room(raw_room):
        return ValidationResult.failure(
            AssignmentError.ROOM_UNKNOWN,
            f"Room {raw_room!r} does not exist in the hotel.",
        )
    room_str = str(raw_room).strip()
    room_floor = floor_of(room_str)
    room_type = type_of(room_str)

    # 2. Check room occupancy
    occupied_by = _get_attr(room_state, "occupied_by")
    guest_id = _get_attr(booking_needs, "guest")
    booking_id = _get_attr(booking_needs, "booking_id")

    if occupied_by is not None and str(occupied_by).strip():
        # Occupied by same guest or booking is permitted
        same_guest = guest_id is not None and str(occupied_by).strip() == str(guest_id).strip()
        same_booking = booking_id is not None and str(occupied_by).strip() == str(booking_id).strip()
        if not (same_guest or same_booking):
            return ValidationResult.failure(
                AssignmentError.ROOM_OCCUPIED,
                f"Room {room_str} is occupied by {occupied_by}.",
            )

    # 3. Check cleanliness
    clean = _get_attr(room_state, "clean")
    if clean is not True:
        return ValidationResult.failure(
            AssignmentError.ROOM_DIRTY,
            f"Room {room_str} is dirty.",
        )

    # 4. Check cleaner inside
    cleaner_inside = _get_attr(room_state, "cleaner_inside")
    if cleaner_inside is True:
        return ValidationResult.failure(
            AssignmentError.CLEANER_INSIDE,
            f"Cleaner is currently inside room {room_str}.",
        )

    # 5. Check room suitability (size / rank). Hard minimum = booked type, raised only by an
    #    explicit comment request. Children are a soft preference handled in ranking.
    booked_room_type = _get_attr(booking_needs, "room_type")
    try:
        required_type = needed_room_type(booked_room_type, children=0)
    except ValueError as e:
        return ValidationResult.failure(AssignmentError.ROOM_TOO_SMALL, str(e))
    if preferences is not None and preferences.min_room_type:
        required_type = max(required_type, RoomType(preferences.min_room_type), key=lambda t: t.rank)

    if room_type.rank < required_type.rank:
        return ValidationResult.failure(
            AssignmentError.ROOM_TOO_SMALL,
            f"Room {room_str} ({room_type.value}) is smaller than required type {required_type.value}.",
        )

    # 6. Check step-free accessibility rule (must be floor 1)
    step_free = bool(_get_attr(booking_needs, "step_free", False)) or bool(
        preferences is not None and preferences.step_free
    )
    if step_free and room_floor != 1:
        return ValidationResult.failure(
            AssignmentError.STEP_FREE_VIOLATION,
            f"Step-free guest cannot be placed on floor {room_floor} (floor 1 required).",
        )

    # 7. Check reservation overlap
    if reserved_for_others:
        return ValidationResult.failure(
            AssignmentError.ROOM_RESERVED,
            f"Room {room_str} is reserved for another overlapping booking.",
        )

    # 8. Check structured preferences if present and strict
    if preferences is not None and strict_preferences:
        pref_violation = _check_preference_violation(room_str, room_floor, preferences)
        if pref_violation is not None:
            return ValidationResult.failure(
                AssignmentError.PREFERENCE_VIOLATION,
                pref_violation,
            )

    return ValidationResult.success()


def _check_preference_violation(
    room_str: str,
    floor: int,
    preferences: RoomPreferences,
) -> str | None:
    """Return an explanation if a room violates hard constraints in preferences, else None."""
    if preferences.avoid_rooms:
        avoid_set = {str(r).strip() for r in preferences.avoid_rooms}
        if room_str in avoid_set:
            return f"Room {room_str} is in guest avoid_rooms preference."

    if preferences.floors_avoided:
        if floor in preferences.floors_avoided:
            return f"Floor {floor} is in guest floors_avoided preference."

    if preferences.floors_allowed is not None:
        if floor not in preferences.floors_allowed:
            return f"Floor {floor} is not in guest floors_allowed preference."

    if preferences.min_floor is not None and floor < preferences.min_floor:
        return f"Floor {floor} is below preferred minimum floor {preferences.min_floor}."

    if preferences.max_floor is not None and floor > preferences.max_floor:
        return f"Floor {floor} is above preferred maximum floor {preferences.max_floor}."

    return None


def calculate_preference_score(
    room: int | str,
    preferences: RoomPreferences | None,
) -> int:
    """Calculate a preference match score (higher is better).

    Scores preference alignments:
    +10 for exact preferred room match
    -10 for room in avoid list
    +3 for quiet preference matching top floor (floor 4), +1 for floor 3
    +2 for allowed floor match
    -5 for avoided floor
    +1 for staying within min/max floor boundaries
    """
    if preferences is None:
        return 0

    room_str = str(room).strip()
    floor = floor_of(room_str)
    score = 0

    if preferences.preferred_rooms:
        pref_set = {str(r).strip() for r in preferences.preferred_rooms}
        if room_str in pref_set:
            score += 10

    if preferences.avoid_rooms:
        avoid_set = {str(r).strip() for r in preferences.avoid_rooms}
        if room_str in avoid_set:
            score -= 10

    if preferences.floors_allowed is not None:
        if floor in preferences.floors_allowed:
            score += 2
        else:
            score -= 2

    if preferences.floors_avoided:
        if floor in preferences.floors_avoided:
            score -= 5

    if preferences.min_floor is not None:
        score += 1 if floor >= preferences.min_floor else -3

    if preferences.max_floor is not None:
        score += 1 if floor <= preferences.max_floor else -3

    if preferences.quiet is True:
        # Higher floors are quieter; floor 4 is top floor
        if floor == 4:
            score += 3
        elif floor == 3:
            score += 1
        elif floor == 1:
            score -= 2

    return score


def room_ranking_key(
    room: int | str,
    booking_needs: BookingNeeds | Any,
    preferences: RoomPreferences | None = None,
) -> tuple[int, int, int, int]:
    """Compute a sort key for candidate rooms (smaller tuple is better).

    Order of priority:
    1. Smallest suitable room type (waste = room_rank - needed_rank >= 0).
       Prevents wasting larger rooms on smaller bookings.
    2. Preference score (negated so higher score sorts first).
    3. Keep floor 1 free for step-free guests (they can only use floor 1).
    4. Room number as integer for deterministic tie-breaking.
    """
    room_str = str(room).strip()
    room_type = type_of(room_str)

    booked_room_type = _get_attr(booking_needs, "room_type")
    children_count = _get_attr(booking_needs, "children", 0) or 0
    # Soft target: a family room when there are children, else the booked type.
    needed_type = needed_room_type(booked_room_type, children=int(children_count))
    if preferences is not None and preferences.min_room_type:
        needed_type = max(needed_type, RoomType(preferences.min_room_type), key=lambda t: t.rank)

    # Waste: how much bigger this room is than needed.
    # If room is smaller than needed, penalize heavily (e.g. 99)
    waste = room_type.rank - needed_type.rank
    waste_rank = waste if waste >= 0 else 10 - waste  # below the soft target: closest first

    pref_score = calculate_preference_score(room_str, preferences)
    room_num = int(room_str)
    needs_step_free = bool(_get_attr(booking_needs, "step_free", False)) or bool(
        preferences is not None and preferences.step_free
    )
    wastes_step_free_room = int(not needs_step_free and floor_of(room_str) == 1)

    return (waste_rank, -pref_score, wastes_step_free_room, room_num)


def rank_candidates(
    candidate_rooms: list[str | int | RoomState | Any],
    booking_needs: BookingNeeds | Any,
    preferences: RoomPreferences | None = None,
) -> list[str]:
    """Sort candidate rooms best-first based on room size fit, preferences, and room number.

    Returns:
        List of room identifier strings sorted best-first.
    """
    room_ids: list[str] = []
    for item in candidate_rooms:
        r = _get_attr(item, "room", item if isinstance(item, (int, str)) else None)
        if r is not None and is_valid_room(r):
            room_ids.append(str(r).strip())

    return sorted(
        room_ids,
        key=lambda r: room_ranking_key(r, booking_needs, preferences),
    )


def is_better_room(
    current_room: str | int | None,
    candidate_room: str | int,
    booking_needs: BookingNeeds | Any,
    candidate_state: RoomState | Any,
    reserved_for_others: bool = False,
    preferences: RoomPreferences | None = None,
) -> bool:
    """Check if candidate_room is strictly better than current_room for arrival re-check.

    Requirements:
    1. Candidate room must pass validation (clean, free, correct size, floor 1 if step_free, etc.).
    2. If current room is invalid / None, any valid candidate is better.
    3. If current room is valid, candidate must rank strictly better (lower ranking key).

    Note:
        Per the confirmed room assignment design (hotel-agent-plan.md, Point 3),
        the allocator decides whether to re-assign (e.g. at arrival or when current room is invalid).
        This function remains pure and deterministic.
    """
    candidate_val = validate_assignment(
        booking_needs=booking_needs,
        room_state=candidate_state,
        reserved_for_others=reserved_for_others,
        preferences=preferences,
    )
    if not candidate_val.ok:
        return False

    if current_room is None or not is_valid_room(current_room):
        return True

    current_key = room_ranking_key(current_room, booking_needs, preferences)
    candidate_key = room_ranking_key(candidate_room, booking_needs, preferences)

    return candidate_key < current_key
