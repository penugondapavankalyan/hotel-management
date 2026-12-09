"""Room allocation service.

Handles booking creation, modification, arrival, and cancellation events.
Enforces domain rules via validate_assignment before calling POST /assign.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
import logging
import time
from typing import Any, Callable, Coroutine

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError
from hotel_agent.api.schemas import BookingsResponse
from hotel_agent.config import Settings
from hotel_agent.db import repositories
from hotel_agent.db.models import Booking, Room
from hotel_agent.domain.clock import parse_clock
from hotel_agent.domain.rooms import (
    ALL_ROOMS,
    floor_of,
    needed_room_type,
    type_of,
)
from hotel_agent.domain.validator import (
    BookingNeeds,
    RoomPreferences,
    RoomState,
    rank_candidates,
    validate_assignment,
)
from hotel_agent.llm.guardrails import preferences_from_dict
from hotel_agent.llm import LLMService

logger = logging.getLogger("hotel_agent.services.allocator")

# GET /bookings is an hourly report spread over several pages; reuse one fetch for this long.
_REPORT_CACHE_SECONDS = 30.0
# Rooms change under our feet (hotel is the source of truth); reuse one fetch for a few seconds.
_ROOMS_CACHE_SECONDS = 3.0
# Statuses of guests who are physically in the hotel; everyone else only holds a reservation.
_PRESENT_STATUSES = ("arrived", "in_house")
_FINISHED_STATUSES = ("cancelled", "checked_out")

CleaningHook = Callable[[str, str | None], Coroutine[Any, Any, None]]


def _parse_time(val: Any) -> float | None:
    """Seconds since midnight for ``HH:MM[:SS]``, ``2:35pm`` or ISO-8601; None otherwise.

    The hotel day never crosses midnight, so time of day is all the allocator needs.
    """
    return parse_clock(val)


def is_checkout_before_arrival(checkout_due: Any, arrival_time: Any) -> bool:
    """Check if a room's occupying guest checks out before an incoming booking arrives.

    Fails safe: returns False if either time is missing or unparseable.
    """
    t_out = _parse_time(checkout_due)
    t_in = _parse_time(arrival_time)
    if t_out is None or t_in is None:
        return False
    return t_out < t_in


def _stay_interval(arrival: Any, checkout: Any) -> tuple[float, float] | None:
    """``(start, end)`` of a stay in seconds. A missing bound is open-ended.

    An in-house guest has only ``checkout_due`` (already here), an expected guest only
    ``arrival_time`` (departure unknown). Returns None if a bound is present but unparseable.
    """
    start, end = float("-inf"), float("inf")
    if arrival not in (None, ""):
        parsed = _parse_time(arrival)
        if parsed is None:
            return None
        start = parsed
    if checkout not in (None, ""):
        parsed = _parse_time(checkout)
        if parsed is None:
            return None
        end = parsed
    return start, end


def bookings_time_overlap(
    arrival_a: Any,
    checkout_a: Any,
    arrival_b: Any,
    checkout_b: Any,
) -> bool:
    """Whether two stays can overlap, using whichever bounds are known.

    A guest who is in the hotel (only ``checkout_due``) overlaps a later arrival only if
    they leave after that arrival. Two arrivals with unknown departures always overlap.
    Fails safe: an unparseable time counts as overlapping.
    """
    a = _stay_interval(arrival_a, checkout_a)
    b = _stay_interval(arrival_b, checkout_b)
    if a is None or b is None:
        return True
    return a[0] < b[1] and b[0] < a[1]


class RoomAllocator:
    """Service responsible for room allocation and assignment decisions."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        llm_service: LLMService,
        settings: Settings,
        *,
        cleaning_hook: CleaningHook | None = None,
    ) -> None:
        self._hotel_client = hotel_client
        self._session_factory = session_factory
        self._llm_service = llm_service
        self._settings = settings
        self._cleaning_hook = cleaning_hook
        self._deferred_logged: set[str] = set()  # bookings already reported as "room_type unknown"
        self._report: BookingsResponse | None = None  # short-lived GET /bookings cache
        self._report_at = 0.0
        self._rooms_at = 0.0

    async def on_booking_created_or_changed(self, booking_id: str | int) -> None:
        """Handle booking.created and booking.changed events."""
        async with self._session_factory() as session:
            booking = await repositories.get_booking(session, booking_id)
            if booking is None or booking.status == "cancelled":
                logger.debug("Booking %s not found or cancelled; skipping allocation", booking_id)
                return

            preferences = await self._ensure_preferences(session, booking)
            await self._refresh_rooms(session)

            # A changed booking keeps its room unless it breaks a hard rule (size, step-free,
            # comment). Dirty/cleaning/occupancy is transient and never a reason to move a guest.
            if booking.assigned_room:
                room = await session.get(Room, str(booking.assigned_room))
                if room is not None:
                    state = self._build_room_state(room)
                    current = validate_assignment(
                        self._build_booking_needs(booking),
                        RoomState(
                            room=state.room,
                            clean=True,
                            cleaner_inside=False,
                            occupied_by=state.occupied_by if booking.status in _PRESENT_STATUSES else None,
                            floor=state.floor,
                            type=state.type,
                        ),
                        preferences=preferences,
                    )
                    if current.ok:
                        logger.debug(
                            "Booking %s keeps valid room %s", booking.booking_id, booking.assigned_room
                        )
                        await session.commit()
                        return

            await self._allocate_for_booking(session, booking, preferences)
            await session.commit()

    async def on_guest_arrived(self, booking_id: str | int) -> None:
        """Handle guest.arrived event. Re-check room suitability and re-assign if invalid."""
        async with self._session_factory() as session:
            booking = await repositories.get_booking(session, booking_id)
            if booking is None or booking.status == "cancelled":
                logger.debug("Arrival for missing or cancelled booking %s", booking_id)
                return

            if not self._has_needs(booking):
                await self._fill_missing_needs(session, booking)
                if not self._has_needs(booking):
                    logger.error(
                        "Guest arrived for booking %s but its room_type is unknown; no room assigned",
                        booking.booking_id,
                    )
                    await repositories.mark_booking_arrived(session, booking.booking_id)
                    await session.commit()
                    return
            preferences = await self._ensure_preferences(session, booking)
            booking_needs = self._build_booking_needs(booking)

            # Refresh room state from the API before final arrival check to avoid stale DB state
            await self._refresh_rooms(session, force=True)

            all_rooms = await repositories.list_rooms(session)
            room_map = {r.room: r for r in all_rooms}

            current_room_id = booking.assigned_room
            current_room_valid = False

            if current_room_id and current_room_id in room_map:
                cur_state = self._build_room_state(room_map[current_room_id])
                val_res = validate_assignment(
                    booking_needs,
                    cur_state,
                    reserved_for_others=False,
                    preferences=preferences,
                )
                current_room_valid = val_res.ok
                if not current_room_valid:
                    logger.info(
                        "Arrival re-check: current room %s for booking %s is invalid (%s)",
                        current_room_id,
                        booking.booking_id,
                        val_res.reason,
                    )
                    await repositories.append_action_log(
                        session,
                        "arrival_room_invalid",
                        payload={"booking_id": booking.booking_id, "room": current_room_id},
                        error_code=val_res.error.value if val_res.error else None,
                        result={"reason": val_res.reason},
                    )

            # A valid room is kept: moving a guest who already has a suitable room is penalised.
            if not current_room_valid:
                assigned_room = await self._find_and_assign_immediate_room(
                    session, booking, booking_needs, preferences, all_rooms
                )
                if not assigned_room:
                    # The guest is waiting and will leave: relax soft preferences (never size/step-free).
                    assigned_room = await self._find_and_assign_immediate_room(
                        session, booking, booking_needs, preferences, all_rooms, strict_preferences=False
                    )
                if not assigned_room:
                    logger.error(
                        "Guest arrived for booking %s but no valid room could be assigned immediately",
                        booking.booking_id,
                    )

            await repositories.mark_booking_arrived(session, booking.booking_id)
            await session.commit()

    async def on_booking_cancelled(self, booking_id: str | int) -> None:
        """Handle booking.cancelled event: release assigned room and re-evaluate waiting bookings."""
        async with self._session_factory() as session:
            booking = await repositories.mark_booking_cancelled(session, booking_id)
            if booking is not None:
                await repositories.append_action_log(
                    session,
                    "booking_cancelled",
                    payload={"booking_id": str(booking_id)},
                    result={"status": "cancelled", "released_room": booking.assigned_room},
                )
            await session.commit()

        await self.reconcile_unassigned()

    async def reconcile_unassigned(self) -> None:
        """Re-evaluate active bookings that currently have no assigned room."""
        async with self._session_factory() as session:
            unassigned_bookings = await repositories.list_bookings_needing_room(session)
            if not unassigned_bookings:
                return

            for booking in unassigned_bookings:
                preferences = await self._ensure_preferences(session, booking)
                await self._allocate_for_booking(session, booking, preferences)

            await session.commit()

    # --- Internal Helpers --------------------------------------------------------

    async def _ensure_preferences(self, session: AsyncSession, booking: Booking) -> RoomPreferences:
        """Retrieve cached preferences or interpret comment via LLMService and cache."""
        if booking.preferences is not None:
            return preferences_from_dict(booking.preferences)

        if not booking.comment or not booking.comment.strip():
            empty_prefs = RoomPreferences()
            return empty_prefs

        prefs = await self._llm_service.interpret_comment(booking.comment)
        prefs_dict = asdict(prefs)
        logger.info(
            "Comment of booking %s interpreted: %r -> %s", booking.booking_id, booking.comment, prefs_dict
        )
        await repositories.set_booking_preferences(session, booking.booking_id, prefs_dict)
        booking.preferences = prefs_dict
        return prefs

    @staticmethod
    def _has_needs(booking: Booking) -> bool:
        """True once the booking's room_type is known. Without it we must not guess a room."""
        return bool(booking.room_type)

    def _build_booking_needs(self, booking: Booking) -> BookingNeeds:
        return BookingNeeds(
            room_type=booking.room_type or "single",
            children=booking.children or 0,
            step_free=bool(booking.step_free),
            guest=booking.guest,
            booking_id=booking.booking_id,
        )

    def _build_room_state(self, room: Room) -> RoomState:
        return RoomState(
            room=room.room,
            clean=room.clean if room.clean is not None else True,
            cleaner_inside=room.cleaner_inside if room.cleaner_inside is not None else False,
            occupied_by=room.occupied_by,
            floor=room.floor or floor_of(room.room),
            type=room.type or type_of(room.room),
        )

    async def _allocate_for_booking(
        self,
        session: AsyncSession,
        booking: Booking,
        preferences: RoomPreferences,
    ) -> str | None:
        """Find and assign a room for the booking (immediate clean room or checkout fallback)."""
        if not self._has_needs(booking):
            await self._fill_missing_needs(session, booking)
            if not self._has_needs(booking):
                if booking.booking_id not in self._deferred_logged:
                    self._deferred_logged.add(booking.booking_id)
                    logger.warning(
                        "Booking %s has no room_type yet; not assigning a room (will retry quietly)",
                        booking.booking_id,
                    )
                    await repositories.append_action_log(
                        session,
                        "assign_deferred",
                        payload={"booking_id": booking.booking_id},
                        result={"reason": "room_type unknown"},
                    )
                return None
        booking_needs = self._build_booking_needs(booking)
        await self._refresh_rooms(session)
        all_rooms = await repositories.list_rooms(session)
        if not all_rooms:
            # Seed default room list if DB rooms table is empty
            all_rooms = [
                Room(
                    room=r,
                    floor=floor_of(r),
                    type=type_of(r).value,
                    clean=True,
                    cleaner_inside=False,
                )
                for r in ALL_ROOMS
            ]

        # 1. Try immediate assignment (free and clean now)
        assigned = await self._find_and_assign_immediate_room(
            session, booking, booking_needs, preferences, all_rooms
        )
        if assigned:
            return assigned

        # 2. Fallback: choose room whose occupying guest checks out before this booking's arrival
        assigned = await self._find_and_assign_checkout_fallback(
            session, booking, booking_needs, preferences, all_rooms
        )
        if assigned or booking.status != "arrived":
            return assigned

        # 3. The guest is already here and waiting (leaves after 30 minutes): relax soft preferences.
        return await self._find_and_assign_immediate_room(
            session, booking, booking_needs, preferences, all_rooms, strict_preferences=False
        )

    async def _refresh_rooms(self, session: AsyncSession, *, force: bool = False) -> None:
        """Pull GET /rooms into the DB (the hotel is the source of truth for room state)."""
        now = time.monotonic()
        if not force and now - self._rooms_at < _ROOMS_CACHE_SECONDS:
            return
        try:
            rooms_resp = await self._hotel_client.get_rooms()
        except HotelApiError as exc:
            logger.warning("Failed to refresh /rooms (%s); using DB state", exc)
            return
        if rooms_resp.rooms:
            await repositories.upsert_rooms(session, rooms_resp.rooms, rooms_resp.hotel_time)
            self._rooms_at = now

    async def _fill_missing_needs(self, session: AsyncSession, booking: Booking) -> None:
        """Fill a booking's missing fields from GET /bookings (hourly report, may be stale)."""
        now = time.monotonic()
        if self._report is None or now - self._report_at > _REPORT_CACHE_SECONDS:
            try:
                self._report = await self._hotel_client.get_bookings()
            except HotelApiError as exc:
                logger.warning(
                    "GET /bookings failed while looking up booking %s: %s", booking.booking_id, exc
                )
                return
            self._report_at = now
        match = next(
            (b for b in self._report.bookings if str(b.booking_id) == str(booking.booking_id)), None
        )
        if match is not None:
            await repositories.upsert_bookings(session, [match])
            await session.refresh(booking)

    async def relocate_booking(
        self, booking_id: str | int, *, displace_unarrived: bool = False
    ) -> str | None:
        """Move a booking to the best valid room, never one currently held by a notice.

        Used by the notice service. With ``displace_unarrived`` a room reserved only for a guest
        who has not arrived yet may be used; that booking is then re-allocated elsewhere.
        Returns the new room, or None if none was found.
        """
        async with self._session_factory() as session:
            booking = await repositories.get_booking(session, booking_id)
            if booking is None or booking.status == "cancelled" or not self._has_needs(booking):
                return None
            await self._refresh_rooms(session, force=True)
            preferences = await self._ensure_preferences(session, booking)
            all_rooms = await repositories.list_rooms(session)
            room = await self._find_and_assign_immediate_room(
                session,
                booking,
                self._build_booking_needs(booking),
                preferences,
                all_rooms,
                displace_unarrived=displace_unarrived,
            )
            await session.commit()
            return room

    async def _find_and_assign_immediate_room(
        self,
        session: AsyncSession,
        booking: Booking,
        booking_needs: BookingNeeds,
        preferences: RoomPreferences,
        all_rooms: list[Room],
        *,
        strict_preferences: bool = True,
        displace_unarrived: bool = False,
    ) -> str | None:
        """Assign the best valid room that is free and clean right now."""
        all_bookings = await repositories.list_bookings(session)
        considered = (
            [b for b in all_bookings if b.status in _PRESENT_STATUSES]
            if displace_unarrived
            else all_bookings
        )
        reserved_rooms = self._calculate_reserved_rooms(booking, considered)
        # Rooms a notice wants empty and clean must not receive anyone.
        reserved_rooms |= await repositories.active_held_room_ids(session)

        ranked = rank_candidates([r.room for r in all_rooms], booking_needs, preferences)
        room_map = {r.room: r for r in all_rooms}

        for candidate_id in ranked:
            db_room = room_map.get(candidate_id)
            if db_room is None:
                continue

            room_state = self._build_room_state(db_room)
            is_reserved = candidate_id in reserved_rooms

            val_res = validate_assignment(
                booking_needs,
                room_state,
                reserved_for_others=is_reserved,
                preferences=preferences,
                strict_preferences=strict_preferences,
            )

            if not val_res.ok:
                logger.debug("Booking %s: room %s skipped: %s", booking.booking_id, candidate_id, val_res.reason)
                continue

            # Candidate is valid! Assign via API and record in DB
            try:
                await self._hotel_client.assign(booking.booking_id, candidate_id)
            except HotelApiError as exc:
                logger.error(
                    "POST /assign failed for booking %s to room %s: %s",
                    booking.booking_id,
                    candidate_id,
                    exc,
                )
                await repositories.append_action_log(
                    session,
                    "assign_api_failed",
                    payload={"booking_id": booking.booking_id, "room": candidate_id},
                    result={"error": str(exc)},
                )
                return None

            await repositories.set_assigned_room(session, booking.booking_id, candidate_id)
            if displace_unarrived:
                for other in all_bookings:
                    if (
                        other.booking_id != booking.booking_id
                        and other.assigned_room == candidate_id
                        and other.status not in _PRESENT_STATUSES + _FINISHED_STATUSES
                    ):
                        await repositories.set_assigned_room(session, other.booking_id, None)
                        logger.warning(
                            "NOTICE: booking %s loses reserved room %s; it will be re-allocated",
                            other.booking_id,
                            candidate_id,
                        )
            await repositories.append_action_log(
                session,
                "assign",
                payload={"booking_id": booking.booking_id, "room": candidate_id},
                result={"status": "assigned", "strict_preferences": strict_preferences},
            )
            logger.info("Assigned booking %s (%s) to room %s", booking.booking_id, booking.guest, candidate_id)
            return candidate_id

        return None

    async def _find_and_assign_checkout_fallback(
        self,
        session: AsyncSession,
        booking: Booking,
        booking_needs: BookingNeeds,
        preferences: RoomPreferences,
        all_rooms: list[Room],
    ) -> str | None:
        """Find a room occupied by a guest who checks out before this booking's arrival."""
        all_bookings = await repositories.list_bookings(session)
        booking_by_id = {b.booking_id: b for b in all_bookings}
        booking_by_guest = {b.guest: b for b in all_bookings if b.guest}
        booking_by_room = {b.assigned_room: b for b in all_bookings if b.assigned_room}

        ranked = rank_candidates([r.room for r in all_rooms], booking_needs, preferences)
        room_map = {r.room: r for r in all_rooms}
        held = await repositories.active_held_room_ids(session)

        for candidate_id in ranked:
            db_room = room_map.get(candidate_id)
            if db_room is None or candidate_id in held:
                continue

            # Identify the occupying booking
            occupier_id = db_room.occupied_by
            occupying_booking: Booking | None = None
            if occupier_id:
                occupying_booking = (
                    booking_by_id.get(occupier_id)
                    or booking_by_guest.get(occupier_id)
                    or booking_by_room.get(candidate_id)
                )
            else:
                occupying_booking = booking_by_room.get(candidate_id)

            if occupying_booking is None or not occupying_booking.checkout_due:
                continue

            # Ensure the current guest checks out before this booking arrives
            if not is_checkout_before_arrival(occupying_booking.checkout_due, booking.arrival_time):
                continue

            # The room will be free and clean by then: validate size, step-free, comment
            # preferences and reservations by other bookings (the leaving guest excluded).
            others = [b for b in all_bookings if b.booking_id != occupying_booking.booking_id]
            future_state = RoomState(
                room=candidate_id,
                clean=True,
                cleaner_inside=False,
                occupied_by=None,
                floor=db_room.floor or floor_of(candidate_id),
                type=db_room.type or type_of(candidate_id),
            )
            val_res = validate_assignment(
                booking_needs,
                future_state,
                reserved_for_others=candidate_id in self._calculate_reserved_rooms(booking, others),
                preferences=preferences,
            )
            if not val_res.ok:
                logger.debug(
                    "Booking %s: checkout-fallback room %s skipped: %s",
                    booking.booking_id, candidate_id, val_res.reason,
                )
                continue

            # Assign and queue high-priority cleaning
            try:
                await self._hotel_client.assign(booking.booking_id, candidate_id)
            except HotelApiError as exc:
                logger.error(
                    "POST /assign (fallback) failed for booking %s to room %s: %s",
                    booking.booking_id,
                    candidate_id,
                    exc,
                )
                return None

            await repositories.set_assigned_room(session, booking.booking_id, candidate_id)
            await repositories.enqueue_cleaning_task(
                session,
                candidate_id,
                priority=100,
                deadline=booking.arrival_time,
            )
            await repositories.append_action_log(
                session,
                "assign_fallback_clean_enqueued",
                payload={
                    "booking_id": booking.booking_id,
                    "room": candidate_id,
                    "checkout_due": occupying_booking.checkout_due,
                    "arrival_time": booking.arrival_time,
                },
                result={"status": "assigned_pending_cleaning"},
            )
            logger.info(
                "Assigned booking %s (%s) to room %s (current guest checks out first)",
                booking.booking_id, booking.guest, candidate_id,
            )
            # Release our write lock before the hook: it writes through another DB session.
            await session.commit()
            if self._cleaning_hook is not None:
                await self._cleaning_hook(candidate_id, booking.arrival_time)
            return candidate_id

        return None

    def _calculate_reserved_rooms(
        self,
        current_booking: Booking,
        all_bookings: list[Booking],
    ) -> set[str]:
        """Collect room IDs assigned to other active bookings with overlapping time."""
        reserved = set()
        for b in all_bookings:
            if b.booking_id == current_booking.booking_id:
                continue
            if b.status in ("cancelled", "checked_out"):
                continue
            if not b.assigned_room:
                continue
            if bookings_time_overlap(
                current_booking.arrival_time,
                current_booking.checkout_due,
                b.arrival_time,
                b.checkout_due,
            ):
                reserved.add(str(b.assigned_room))
        return reserved
