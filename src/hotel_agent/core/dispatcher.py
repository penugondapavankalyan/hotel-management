"""Event dispatcher: routes one hotel event to the service that owns it.

Handler failures never propagate (except cancellation): they are logged and the caller
moves on to the next event. Handlers in the services are idempotent, so a replayed event
(after a crash before the cursor was persisted) is harmless.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError
from hotel_agent.api import schemas as api_schemas
from hotel_agent.api.schemas import Event, EventType
from hotel_agent.db import repositories
from hotel_agent.services import (
    CleaningService,
    MessagingService,
    NoticeService,
    RepairService,
    RoomAllocator,
)

logger = logging.getLogger("hotel_agent.core.dispatcher")

_PAYLOAD_LOGGED_TYPES = (EventType.BOOKING_CREATED, EventType.BOOKING_CHANGED, EventType.NOTICE)
# Booking fields we try to read from an event (names come from api.schemas.Booking).
_BOOKING_FIELDS = tuple(api_schemas.Booking.model_fields)
# Without these the allocator cannot place a guest; if neither the event nor the DB has
# them we consult GET /bookings.
_ESSENTIAL_BOOKING_FIELDS = ("room_type", "arrival_time")
# api.schemas.Booking field name -> db Booking attribute name, where they differ.
_DB_ATTR = {"room": "assigned_room"}

Handler = Callable[[Event], Awaitable[None]]


def event_field(event: Event, key: str) -> Any:
    """Read ``key`` from the event's ``data``, falling back to top-level extras (or None)."""
    value = (event.data or {}).get(key)
    if value is None:
        value = (event.model_extra or {}).get(key)
    return value


class EventDispatcher:
    """Maps ``Event.type`` to handlers and invokes them safely."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        allocator: RoomAllocator,
        cleaning: CleaningService,
        repair: RepairService,
        messaging: MessagingService,
        notice: NoticeService,
    ) -> None:
        self._client = hotel_client
        self._notice = notice
        self._session_factory = session_factory
        self._allocator = allocator
        self._cleaning = cleaning
        self._repair = repair
        self._messaging = messaging
        # Identical events re-delivered by the API (the old system repeats ids out of order).
        self._seen_events: set[tuple[str, str, str]] = set()
        self._handlers: dict[str, Handler] = {
            EventType.BOOKING_CREATED: self._on_booking_created_or_changed,
            EventType.BOOKING_CHANGED: self._on_booking_created_or_changed,
            EventType.BOOKING_CANCELLED: self._on_booking_cancelled,
            EventType.GUEST_ARRIVED: self._on_guest_arrived,
            EventType.GUEST_CHECKED_OUT: self._on_guest_checked_out,
            EventType.MESSAGE_RECEIVED: self._on_message_received,
            EventType.CLEANING_FINISHED: self._on_cleaning_finished,
            EventType.REPAIR_FINISHED: self._on_repair_finished,
            EventType.NOTICE: self._on_notice,
        }

    def reset(self) -> None:
        """Forget processed events (a new hotel day started)."""
        self._seen_events.clear()

    async def dispatch(self, event: Event) -> bool:
        """Handle one event. Returns True if a handler ran without error.

        Never raises (cancellation excepted). Unknown types are skipped; a failing handler is
        logged with its traceback so the loop can continue with the next event.
        """
        key = (str(event.event_id), str(event.type), repr(sorted((event.data or {}).items(), key=str)))
        if key in self._seen_events:
            logger.debug("Skipping duplicate event %s (%s)", event.event_id, event.type)
            return False
        self._seen_events.add(key)
        if event.type in _PAYLOAD_LOGGED_TYPES:
            # Payload shapes were never confirmed; keep the raw data in the log for review.
            logger.info("Event %s %s payload: %s", event.event_id, event.type, event.data)
        handler = self._handlers.get(event.type) if event.type else None
        if handler is None:
            logger.debug("Skipping event %s of unknown type %r", event.event_id, event.type)
            return False
        try:
            await handler(event)
        except HotelApiError as exc:
            # Handlers persist their pending state; housekeeping retries it later.
            self._seen_events.discard(key)
            logger.warning("Event %s (%s): hotel API error: %s", event.event_id, event.type, exc)
            return False
        except Exception:
            self._seen_events.discard(key)
            logger.exception("Event %s (%s): handler failed", event.event_id, event.type)
            return False
        return True

    # --- handlers --------------------------------------------------------------

    async def _on_booking_created_or_changed(self, event: Event) -> None:
        booking_id = await self._sync_booking_from_event(event)
        if booking_id is None:
            logger.warning("Event %s (%s) carries no booking_id; skipped", event.event_id, event.type)
            return
        await self._allocator.on_booking_created_or_changed(booking_id)

    async def _on_booking_cancelled(self, event: Event) -> None:
        booking_id = self._require(event, "booking_id")
        if booking_id is not None:
            await self._allocator.on_booking_cancelled(booking_id)

    async def _on_guest_arrived(self, event: Event) -> None:
        booking_id = self._require(event, "booking_id")
        if booking_id is None:
            return
        async with self._session_factory() as session:
            known = await repositories.get_booking(session, booking_id) is not None
        if not known:
            # Arrival for a booking we never saw: pull what the API has.
            await self._sync_booking(str(booking_id), {})
        await self._allocator.on_guest_arrived(booking_id)

    async def _on_guest_checked_out(self, event: Event) -> None:
        booking_id = event_field(event, "booking_id")
        room = event_field(event, "room")
        if booking_id is not None:
            async with self._session_factory() as session:
                booking = await repositories.mark_booking_checked_out(session, booking_id)
                if room is None and booking is not None:
                    room = booking.assigned_room
                await session.commit()
        if room is None:
            logger.warning("Event %s (guest.checked_out) has no room; skipped", event.event_id)
            return
        checkout_time = event.occurred_at if event.occurred_at is not None else self._client.last_hotel_time
        await self._cleaning.on_guest_checked_out(room, checkout_time, booking_id)

    async def _on_message_received(self, event: Event) -> None:
        message_id = self._require(event, "message_id")
        if message_id is None:
            return
        await self._messaging.on_message_received(
            message_id,
            event_field(event, "booking_id"),
            str(event_field(event, "text") or ""),
            event.occurred_at,
        )

    async def _on_cleaning_finished(self, event: Event) -> None:
        room = self._require(event, "room")
        if room is not None:
            await self._cleaning.on_cleaning_finished(room)

    async def _on_repair_finished(self, event: Event) -> None:
        room = self._require(event, "room")
        if room is not None:
            await self._repair.on_repair_finished(room)

    async def _on_notice(self, event: Event) -> None:
        """Hand the notice text to the notice service (hold rooms, move guests, clean)."""
        text = event_field(event, "text")
        if not isinstance(text, str) or not text.strip():
            logger.error("NOTICE has no text; NO ACTION TAKEN: %s", event.data)
            return
        logger.warning("NOTICE received: %s", text)
        await self._notice.on_notice(event.event_id, text)

    # --- helpers ---------------------------------------------------------------

    @staticmethod
    def _require(event: Event, key: str) -> Any:
        value = event_field(event, key)
        if value is None:
            logger.warning("Event %s (%s) is missing %r; skipped", event.event_id, event.type, key)
        return value

    async def _sync_booking_from_event(self, event: Event) -> str | None:
        """Upsert the booking carried by a booking.created / booking.changed event.

        TODO(Open Items 3/4): the shape of ``data`` for these events is unconfirmed (the brief
        only says booking.changed has booking_id and what changed). We take every field of
        api.schemas.Booking found in ``data`` (or top-level extras) and, only if essential
        fields are still missing, supplement from GET /bookings. This is the single place to
        adapt once the real payload is known.
        """
        booking_id = event_field(event, "booking_id")
        if booking_id is None:
            return None
        carried = {k: v for k in _BOOKING_FIELDS if (v := event_field(event, k)) is not None}
        await self._sync_booking(str(booking_id), carried)
        return str(booking_id)

    async def _sync_booking(self, booking_id: str, carried: dict[str, Any]) -> None:
        """Upsert ``carried`` event fields; fill gaps (only) from GET /bookings when needed."""
        carried = {**carried, "booking_id": booking_id}
        async with self._session_factory() as session:
            existing = await repositories.get_booking(session, booking_id)
            missing = [
                f
                for f in _ESSENTIAL_BOOKING_FIELDS
                if f not in carried and (existing is None or getattr(existing, f) is None)
            ]
            supplement: dict[str, Any] = {}
            if missing:
                supplement = await self._fetch_supplement(booking_id, carried, existing)
            hotel_time = self._client.last_hotel_time
            await repositories.upsert_bookings(
                session,
                [api_schemas.Booking(**{**supplement, **carried})],
                str(hotel_time) if hotel_time is not None else None,
            )
            await session.commit()

    async def _fetch_supplement(
        self, booking_id: str, carried: dict[str, Any], existing: Any
    ) -> dict[str, Any]:
        """Fields from GET /bookings (stale up to an hour) that neither the event nor the DB has."""
        try:
            response = await self._client.get_bookings()
        except HotelApiError as exc:
            logger.warning("GET /bookings failed while syncing booking %s: %s", booking_id, exc)
            return {}
        match = next((b for b in response.bookings if str(b.booking_id) == booking_id), None)
        if match is None:
            return {}
        supplement: dict[str, Any] = {}
        for name in _BOOKING_FIELDS:
            value = getattr(match, name, None)
            if value is None or name in carried:
                continue
            if existing is not None and getattr(existing, _DB_ATTR.get(name, name), None) is not None:
                continue
            supplement[name] = value
        return supplement
