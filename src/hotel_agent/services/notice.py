"""Notice service: keep rooms empty and clean for a time window (e.g. a safety inspection).

Flow for a notice such as "Rooms 301 and 404 must be empty and clean at 17:18 and stay that
way for one hour. Guests in those rooms need to be moved.":

1. ``LLMService.parse_notice`` extracts rooms, start time and duration (validated in code).
   If that fails the notice is logged loudly and NOTHING is done.
2. Each room is recorded as a hold. From that moment the allocator never assigns a held room.
3. Every guest in (or booked into) a held room is moved to the best valid room, right away,
   so the 30-minute clean has the most time.
4. Held rooms that are dirty and empty get a top-priority cleaning task.
5. ``tick()`` (called from housekeeping) retries what is still open and ends each hold once
   hotel time passes its end.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError
from hotel_agent.db import repositories
from hotel_agent.db.models import Booking, HeldRoom
from hotel_agent.domain.clock import parse_clock
from hotel_agent.llm import LLMService
from hotel_agent.services.allocator import RoomAllocator
from hotel_agent.services.cleaning import CleaningService

logger = logging.getLogger("hotel_agent.services.notice")

HOLD_CLEAN_PRIORITY = 100  # above ordinary cleaning (0); same level as arrival-critical cleaning
_INACTIVE_BOOKING_STATUSES = ("cancelled", "checked_out")


class NoticeService:
    """Applies a room-hold notice and keeps it satisfied until its window ends."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        llm_service: LLMService,
        allocator: RoomAllocator,
        cleaning: CleaningService,
    ) -> None:
        self._client = hotel_client
        self._session_factory = session_factory
        self._llm = llm_service
        self._allocator = allocator
        self._cleaning = cleaning
        self._lock = asyncio.Lock()  # tick() and on_notice() must not interleave
        self._no_room_logged: set[str] = set()  # bookings already reported as "no room to move to"

    async def on_notice(self, event_id: str | int | None, text: str) -> None:
        """Handle a ``notice`` event: parse it, record the holds, start acting on them."""
        plan = await self._llm.parse_notice(text)
        if plan is None:
            logger.error(
                "NOTICE NOT UNDERSTOOD AS A ROOM HOLD - NO ACTION TAKEN. Handle it by hand: %s", text
            )
            async with self._session_factory() as session:
                await repositories.append_action_log(
                    session, "notice_ignored", payload={"event_id": event_id, "text": text},
                    result={"reason": "not parsed as a room hold"},
                )
                await session.commit()
            return

        async with self._session_factory() as session:
            created = 0
            for room in plan.rooms:
                _, was_new = await repositories.add_held_room(
                    session, room, plan.start, plan.end,
                    source_event_id=str(event_id) if event_id is not None else None, text=text,
                )
                created += was_new
            await repositories.append_action_log(
                session, "notice_hold",
                payload={"event_id": event_id, "rooms": list(plan.rooms), "start": plan.start,
                         "end": plan.end, "source": plan.source, "duration_known": plan.duration_known},
                result={"new_holds": created},
            )
            await session.commit()
        logger.warning(
            "NOTICE: holding rooms %s empty and clean from %s to %s%s (parsed by %s)",
            ", ".join(plan.rooms), plan.start, plan.end,
            "" if plan.duration_known else " (no duration stated: until end of day)", plan.source,
        )
        await self.tick()

    async def tick(self) -> None:
        """Move guests out, get held rooms clean, and end holds whose window is over."""
        async with self._lock:
            async with self._session_factory() as session:
                holds = await repositories.list_held_rooms(session)
            if not holds:
                return
            now = parse_clock(self._client.last_hotel_time)
            active: list[HeldRoom] = []
            for hold in holds:
                end = parse_clock(hold.end)
                if now is not None and end is not None and now >= end:
                    async with self._session_factory() as session:
                        await repositories.finish_held_room(session, hold.id)
                        await repositories.append_action_log(
                            session, "notice_hold_ended", payload={"room": hold.room, "end": hold.end},
                            result={"status": "released"},
                        )
                        await session.commit()
                    logger.info("Hold on room %s ended at %s; room can be assigned again", hold.room, hold.end)
                else:
                    active.append(hold)
            if not active:
                return
            held_rooms = {h.room for h in active}
            await self._move_guests_out(held_rooms)
            await self._ensure_clean(active)

    async def _move_guests_out(self, held_rooms: set[str]) -> None:
        """Relocate every live booking whose room is held (in the room now, or booked into it)."""
        async with self._session_factory() as session:
            bookings = await repositories.list_bookings(session)
            rooms = {r.room: r for r in await repositories.list_rooms(session)}
        to_move: list[Booking] = []
        for b in bookings:
            if b.status in _INACTIVE_BOOKING_STATUSES:
                continue
            in_room = b.assigned_room if b.assigned_room in held_rooms else None
            occupant_room = next(
                (r.room for r in rooms.values()
                 if r.room in held_rooms and r.occupied_by and str(r.occupied_by) in (str(b.booking_id), str(b.guest))),
                None,
            )
            if in_room or occupant_room:
                to_move.append(b)
        for booking in to_move:
            try:
                new_room = await self._allocator.relocate_booking(booking.booking_id)
                if new_room is None:
                    # Last resort: take a room reserved only for a guest who has not arrived yet
                    # (that booking is re-allocated); an inspection deadline outranks a reservation.
                    new_room = await self._allocator.relocate_booking(
                        booking.booking_id, displace_unarrived=True
                    )
            except HotelApiError as exc:
                logger.warning("Could not relocate booking %s: %s", booking.booking_id, exc)
                continue
            if new_room is None:
                # Loud the first time, quiet while the retries continue (a room is usually freeing up).
                level = logging.ERROR if booking.booking_id not in self._no_room_logged else logging.DEBUG
                self._no_room_logged.add(booking.booking_id)
                logger.log(
                    level,
                    "NOTICE: no valid room found to move booking %s (%s) out of a held room; will retry",
                    booking.booking_id, booking.guest,
                )
            else:
                logger.warning("NOTICE: moved booking %s (%s) to room %s", booking.booking_id, booking.guest, new_room)

    async def _ensure_clean(self, active: list[HeldRoom]) -> None:
        """Queue top-priority cleaning for held rooms that are empty but dirty."""
        try:
            rooms_resp = await self._client.get_rooms()
        except HotelApiError as exc:
            logger.warning("Could not refresh /rooms for held rooms: %s", exc)
            return
        queued = False
        async with self._session_factory() as session:
            if rooms_resp.rooms:
                await repositories.upsert_rooms(session, rooms_resp.rooms, rooms_resp.hotel_time)
            room_map = {r.room: r for r in await repositories.list_rooms(session)}
            open_rooms = {
                t.room
                for status in ("queued", "in_progress")
                for t in await repositories.list_cleaning_tasks(session, status=status)
            }
            for hold in active:
                room = room_map.get(hold.room)
                if room is None or room.occupied_by or room.cleaner_inside:
                    continue  # still occupied (move pending) or being cleaned
                if room.clean is False and hold.room not in open_rooms:
                    await repositories.enqueue_cleaning_task(
                        session, hold.room, priority=HOLD_CLEAN_PRIORITY, deadline=hold.start,
                    )
                    open_rooms.add(hold.room)
                    queued = True
                    await repositories.append_action_log(
                        session, "notice_clean_enqueued", payload={"room": hold.room, "ready_by": hold.start},
                        result={"status": "enqueued"},
                    )
            await session.commit()
        if queued:
            await self._cleaning.dispatch()
