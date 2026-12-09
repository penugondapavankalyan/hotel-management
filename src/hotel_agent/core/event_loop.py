"""The event loop: poll /events, dispatch, persist the cursor, run housekeeping, reconcile.

One ``EventLoop`` instance runs as a single background asyncio task (started and cancelled
by the FastAPI lifespan). It never busy-loops: every iteration sleeps whatever remains of
``settings.poll_interval_seconds``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, time as dt_time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError, HotelDayOverError, NoHotelDayError
from hotel_agent.api.schemas import StatusResponse
from hotel_agent.config import Settings
from hotel_agent.core.dispatcher import EventDispatcher
from hotel_agent.db import repositories
from hotel_agent.services import (
    CleaningService,
    MessagingService,
    NoticeService,
    RepairService,
    RoomAllocator,
)

logger = logging.getLogger("hotel_agent.core.event_loop")

# The brief: GET /events returns at most 50 events per call; a full page means "ask again".
EVENTS_PAGE_SIZE = 50
# Lower bound for the hourly reconciliation interval, whatever the hotel/real time ratio says.
MIN_RECONCILE_SECONDS = 30.0
# Cap for the extra wait after consecutive failed polls (the client already retries itself).
MAX_ERROR_BACKOFF_SECONDS = 30.0
# Poll interval while the API answers 409 "No hotel day is running" (fixed, no backoff growth).
NO_DAY_POLL_SECONDS = 3.0
# Local booking states that a (possibly stale) GET /bookings must never overwrite.
_TERMINAL_STATUSES = frozenset({"cancelled", "checked_out"})
_PROTECTED_STATUSES = _TERMINAL_STATUSES | {"arrived"}


def _status_says_finished(status: StatusResponse) -> bool:
    """Whether GET /status reports ``finished: true`` (observed payload)."""
    return status.finished


def _time_of_day(raw: Any) -> dt_time | None:
    """Time of day of a raw ``hotel_time`` (ISO-8601 datetime or ``HH:MM[:SS]``), else None.

    TODO(Open Item 3): hotel_time format is unconfirmed.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(value).time()
    except ValueError:
        pass
    try:
        return dt_time.fromisoformat(value).replace(tzinfo=None)
    except ValueError:
        return None


def _str_or_none(value: Any) -> str | None:
    return str(value) if value is not None else None


class EventLoop:
    """Polls the hotel API and drives all services. See module docstring."""

    def __init__(
        self,
        settings: Settings,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        dispatcher: EventDispatcher,
        allocator: RoomAllocator,
        cleaning: CleaningService,
        repair: RepairService,
        messaging: MessagingService,
        notice: NoticeService,
    ) -> None:
        self._settings = settings
        self._notice = notice
        self._client = hotel_client
        self._session_factory = session_factory
        self._dispatcher = dispatcher
        self._allocator = allocator
        self._cleaning = cleaning
        self._repair = repair
        self._messaging = messaging
        self._cursor: str | None = None
        self._seen_hotel_time: str | None = None  # last hotel_time persisted to run_state
        self._waiting_for_day = False
        self._running = False
        self._stop_reason: str | None = None
        self._polls = 0
        self._next_reconcile = 0.0
        self._next_housekeeping = 0.0

    # --- observable state ------------------------------------------------------

    @property
    def cursor(self) -> str | None:
        return self._cursor

    @property
    def running(self) -> bool:
        return self._running

    @property
    def stop_reason(self) -> str | None:
        return self._stop_reason

    @property
    def last_hotel_time(self) -> Any:
        return self._client.last_hotel_time

    # --- startup ---------------------------------------------------------------

    async def start(self) -> None:
        """Reconcile once from the API, then load the persisted event cursor."""
        try:
            await self.reconcile()
        except NoHotelDayError:
            logger.info("No hotel day is running yet; the loop will wait for one to start")
        except HotelApiError as exc:
            # Not fatal: events and the next scheduled reconcile fill the gap.
            logger.warning("Startup reconciliation failed (%s); will retry on schedule", exc)
        async with self._session_factory() as session:
            self._cursor = await repositories.get_event_cursor(session)
        logger.info("Event loop ready (cursor=%s)", self._cursor)

    async def reconcile(self) -> None:
        """Re-fetch GET /rooms and GET /bookings, upsert them, then place waiting bookings.

        GET /bookings is stale by up to an hour, so it never overwrites what events told us:
        cancelled/checked-out bookings are skipped and ``arrived`` keeps its status.
        """
        rooms = await self._client.get_rooms()
        bookings = await self._client.get_bookings()
        await self._note_hotel_time(rooms.hotel_time)  # wipes stale state if a new day began
        async with self._session_factory() as session:
            await repositories.upsert_rooms(session, rooms.rooms, _str_or_none(rooms.hotel_time))
            local = {b.booking_id: b.status for b in await repositories.list_bookings(session)}
            fresh = []
            for booking in bookings.bookings:
                status = local.get(str(booking.booking_id))
                if status in _TERMINAL_STATUSES:
                    continue
                if status in _PROTECTED_STATUSES:
                    booking = booking.model_copy(update={"status": None})
                fresh.append(booking)
            await repositories.upsert_bookings(session, fresh, _str_or_none(bookings.hotel_time))
            await session.commit()
        logger.info("Reconciled %d rooms and %d bookings", len(rooms.rooms), len(bookings.bookings))
        self._next_reconcile = time.monotonic() + self._reconcile_interval()
        try:
            await self._cleaning.sync_dirty_rooms()
        except HotelApiError as exc:
            logger.warning("Dirty-room cleaning sync: hotel API error: %s", exc)
        await self._allocator.reconcile_unassigned()

    def _reconcile_interval(self) -> float:
        """Real seconds between reconciliations: one hotel hour, or the configured fallback."""
        cfg = self._settings.event_loop
        ratio = self._client.hotel_time_ratio
        if ratio is not None and ratio > 0:
            return max(cfg.reconcile_hotel_minutes * 60 / ratio, MIN_RECONCILE_SECONDS)
        return cfg.reconcile_fallback_seconds

    # --- main loop -------------------------------------------------------------

    async def run(self) -> None:
        """Run until the hotel day is over or the task is cancelled."""
        interval = self._settings.poll_interval_seconds
        failures = 0
        self._running = True
        self._stop_reason = None
        logger.info("Event loop started (poll every %ss)", interval)
        try:
            while True:
                started = time.monotonic()
                extra_wait = 0.0
                try:
                    if await self._iteration():
                        self._stop_reason = "hotel day finished"
                        break
                    failures = 0
                except asyncio.CancelledError:
                    raise
                except HotelDayOverError:
                    # HTTP 410: the API serves nothing after the day ends.
                    self._stop_reason = "hotel day finished (HTTP 410)"
                    break
                except NoHotelDayError:
                    # HTTP 409: nothing to do until a day is started on the interview page.
                    failures = 0
                    extra_wait = NO_DAY_POLL_SECONDS
                    if not self._waiting_for_day:
                        self._waiting_for_day = True
                        logger.info(
                            "No hotel day is running; waiting for one to start (checking every %.0fs)",
                            NO_DAY_POLL_SECONDS,
                        )
                except Exception as exc:
                    failures += 1
                    extra_wait = min(2.0**failures, MAX_ERROR_BACKOFF_SECONDS)
                    if isinstance(exc, HotelApiError):
                        logger.warning("Loop iteration failed (%s); backing off %.0fs", exc, extra_wait)
                    else:
                        logger.exception("Loop iteration failed; backing off %.0fs", extra_wait)
                remaining = interval - (time.monotonic() - started)
                await asyncio.sleep(max(remaining, extra_wait, 0.0))
        except asyncio.CancelledError:
            self._stop_reason = "cancelled"
            raise
        finally:
            self._running = False
            logger.info("Event loop stopped (%s, cursor=%s)", self._stop_reason or "error", self._cursor)

    async def _iteration(self) -> bool:
        """One poll + housekeeping + periodic checks. Returns True when the day is over."""
        changed = await self._poll_events()
        now = time.monotonic()
        if changed or now >= self._next_housekeeping:
            await self._housekeeping()
            self._next_housekeeping = time.monotonic() + self._settings.event_loop.housekeeping_interval_seconds
        if now >= self._next_reconcile:
            try:
                await self.reconcile()
            except HotelApiError as exc:
                logger.warning("Reconciliation failed (%s); retrying in %.0fs", exc, MIN_RECONCILE_SECONDS)
                self._next_reconcile = time.monotonic() + MIN_RECONCILE_SECONDS

        self._polls += 1
        if self._polls % self._settings.event_loop.status_check_every_polls == 0:
            if await self._check_status():
                return True
        return self._hotel_day_over()

    async def _poll_events(self) -> bool:
        """Fetch and handle all pending events. Returns True if any event was seen.

        The cursor is persisted after each fully handled batch, so a crash replays the batch
        (handlers are idempotent) instead of dropping events.
        """
        seen = False
        while True:
            response = await self._client.get_events(after=self._cursor)
            woke = self._waiting_for_day
            if woke:
                self._waiting_for_day = False
                logger.info("Hotel day detected; synchronising")
            new_day = await self._note_hotel_time(response.hotel_time)
            if new_day or woke:
                self._next_reconcile = 0.0  # a failed reconcile below is retried next iteration
                await self.reconcile()
            if new_day:
                response = await self._client.get_events(after=None)
            events = response.events
            for event in events:
                await self._dispatcher.dispatch(event)
            seen = seen or bool(events)

            new_cursor = _str_or_none(response.next_cursor)
            if new_cursor is not None and new_cursor != self._cursor:
                await self._persist_cursor(new_cursor)
            elif events:
                logger.warning("Got %d events but no new cursor; stopping this poll", len(events))
                break
            if len(events) < EVENTS_PAGE_SIZE:
                break
        return seen

    async def _note_hotel_time(self, raw: Any) -> bool:
        """Persist the latest hotel_time; wipe stale per-day state if it went backwards.

        Hotel time only moves forward within a day, so a smaller value than the last one
        stored means a new day began (a new practice run). Everything from the old day (event
        cursor, replied-message guard, rooms, bookings, tasks) is then deleted. Returns True
        if the state was reset. Limitation: a new day is only noticed once its hotel time is
        earlier than the last one seen; delete the SQLite file if in doubt.
        """
        current = _str_or_none(raw)
        if current is None or current == self._seen_hotel_time:
            return False
        if self._seen_hotel_time is None:  # first reading in this process: compare with disk
            async with self._session_factory() as session:
                self._seen_hotel_time = await repositories.get_last_hotel_time(session)
            if current == self._seen_hotel_time:
                return False
        before, now = _time_of_day(self._seen_hotel_time), _time_of_day(current)
        new_day = before is not None and now is not None and now < before
        async with self._session_factory() as session:
            if new_day:
                await repositories.reset_day_state(session)
            await repositories.set_last_hotel_time(session, current)
            await session.commit()
        if new_day:
            self._cursor = None
            self._dispatcher.reset()
            logger.warning(
                "New hotel day detected (hotel_time %s after %s); local state reset",
                current,
                self._seen_hotel_time,
            )
        self._seen_hotel_time = current
        return new_day

    async def _persist_cursor(self, cursor: str) -> None:
        async with self._session_factory() as session:
            await repositories.set_event_cursor(session, cursor)
            await session.commit()
        self._cursor = cursor

    async def _housekeeping(self) -> None:
        """Run the schedulers and retries; one failing step never blocks the others."""
        steps = (
            ("notice.tick", self._notice.tick),
            ("cleaning.dispatch", self._cleaning.dispatch),
            ("repair.dispatch", self._repair.dispatch),
            ("messaging.retry_pending", self._messaging.retry_pending),
            ("allocator.reconcile_unassigned", self._allocator.reconcile_unassigned),
        )
        for name, step in steps:
            try:
                await step()
            except HotelApiError as exc:
                logger.warning("Housekeeping %s: hotel API error: %s", name, exc)
            except Exception:
                logger.exception("Housekeeping %s failed", name)

    async def _check_status(self) -> bool:
        """GET /status; True if it says the day is finished. Errors are tolerated."""
        try:
            status = await self._client.get_status()
        except HotelDayOverError:
            return True
        except HotelApiError as exc:
            logger.warning("GET /status failed: %s", exc)
            return False
        logger.debug("Status: %s", status.model_dump())
        return _status_says_finished(status)

    def _hotel_day_over(self) -> bool:
        """True once the latest hotel_time reaches ``hotel_day.end`` (if it can be parsed)."""
        current = _time_of_day(self._client.last_hotel_time)
        return current is not None and current >= self._settings.hotel_day.end
