"""Cleaning service and scheduler.

Manages cleaning task queues, priority ordering (arrival-critical first, then
earliest deadline), capacity limits (settings.sla.cleaner_count), and occupancy
guards (never send a cleaner into an occupied room).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError
from hotel_agent.config import Settings
from hotel_agent.db import repositories
from hotel_agent.db.models import CleaningTask

_CLEAN_RETRY_SECONDS = 4.0

logger = logging.getLogger("hotel_agent.services.cleaning")


def compute_cleaning_deadline(checkout_time: Any, clean_deadline_minutes: int) -> str:
    """Compute cleaning deadline from checkout time and SLA minutes.

    TODO: Open Item 3 (hotel_time / checkout time format unconfirmed).
    Supports ISO-8601 strings and HH:MM[:SS] clock strings.
    Fails safe: unparseable or missing times return an empty string "" which
    sorts earliest among priority=0 tasks in SQLite (treating it as most urgent).
    """
    if checkout_time is None or not isinstance(checkout_time, str):
        return ""
    val = checkout_time.strip()
    if not val:
        return ""

    # 1. Try ISO-8601 format
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        deadline_dt = dt + timedelta(minutes=clean_deadline_minutes)
        return deadline_dt.isoformat()
    except ValueError:
        pass

    # 2. Try HH:MM or HH:MM:SS format
    parts = val.split(":")
    if len(parts) in (2, 3):
        try:
            h = int(parts[0])
            m = int(parts[1])
            s = int(parts[2]) if len(parts) == 3 else 0
            total_sec = h * 3600 + m * 60 + s + clean_deadline_minutes * 60
            tot_day_sec = int(total_sec) % 86400
            dh = tot_day_sec // 3600
            dm = (tot_day_sec % 3600) // 60
            ds = tot_day_sec % 60
            if len(parts) == 3:
                return f"{dh:02d}:{dm:02d}:{ds:02d}"
            return f"{dh:02d}:{dm:02d}"
        except ValueError:
            pass

    logger.debug("Unparseable checkout time %r; using fail-safe earliest deadline", checkout_time)
    return ""


class CleaningService:
    """Service responsible for room cleaning scheduling, dispatch, and completion."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._hotel_client = hotel_client
        self._session_factory = session_factory
        self._settings = settings
        self._retry_not_before = 0.0  # monotonic time before which no POST /clean is attempted

    async def on_guest_checked_out(
        self, room: str | int, checkout_time: Any = None, booking_id: str | int | None = None
    ) -> None:
        """Handle guest.checked_out event: mark room dirty, enqueue cleaning task, and dispatch."""
        room_id = str(room)
        deadline = compute_cleaning_deadline(checkout_time, self._settings.sla.clean_deadline_minutes)

        async with self._session_factory() as session:
            db_room = await repositories.get_room(session, room_id)
            if (
                db_room is not None
                and db_room.occupied_by
                and booking_id is not None
                and str(db_room.occupied_by) != str(booking_id)
            ):
                logger.info(
                    "Stale check-out of %s from room %s ignored: room now holds %s",
                    booking_id,
                    room_id,
                    db_room.occupied_by,
                )
                return
            # occupied_by="" clears the occupant (None means "leave unchanged").
            await repositories.update_room_status(session, room_id, clean=False, occupied_by="")
            await repositories.enqueue_cleaning_task(
                session,
                room_id,
                queued_at=str(checkout_time) if checkout_time is not None else None,
                deadline=deadline,
                priority=0,
            )
            await repositories.append_action_log(
                session,
                "guest_checked_out",
                payload={
                    "room": room_id,
                    "checkout_time": str(checkout_time) if checkout_time is not None else None,
                    "deadline": deadline,
                },
                result={"status": "dirty_enqueued"},
            )
            await session.commit()

        logger.info(
            "Guest checked out of room %s; cleaning task queued (deadline: %s)",
            room_id,
            deadline or "urgent (fallback)",
        )
        await self.dispatch()

    async def sync_dirty_rooms(self) -> int:
        """Queue cleaning for every dirty, unoccupied room that has no open cleaning task.

        Covers rooms that are already dirty when the program starts (no ``guest.checked_out``
        event is ever sent for them) and any check-out event that was missed. Uses the room
        state already stored in the DB, so it makes no API call itself. The "dirty since"
        time is unknown, so the deadline counts from the latest hotel_time (conservative).
        Returns the number of tasks queued; a dispatch pass runs if any were.
        """
        now = self._hotel_client.last_hotel_time
        deadline = compute_cleaning_deadline(now, self._settings.sla.clean_deadline_minutes)
        queued: list[str] = []
        async with self._session_factory() as session:
            open_rooms = {
                t.room
                for status in ("queued", "in_progress")
                for t in await repositories.list_cleaning_tasks(session, status=status)
            }
            for room in await repositories.list_rooms(session):
                if room.clean is not False or room.occupied_by or room.cleaner_inside:
                    continue
                if room.room in open_rooms:
                    continue
                await repositories.enqueue_cleaning_task(
                    session,
                    room.room,
                    queued_at=str(now) if now is not None else None,
                    deadline=deadline,
                    priority=0,
                )
                await repositories.append_action_log(
                    session,
                    "dirty_room_enqueued",
                    payload={"room": room.room, "deadline": deadline},
                    result={"status": "enqueued"},
                )
                queued.append(room.room)
            await session.commit()

        if queued:
            logger.info("Queued cleaning for already-dirty rooms: %s", ", ".join(queued))
            await self.dispatch()
        return len(queued)

    async def enqueue_arrival_cleaning(self, room: str | int, arrival_time: Any = None) -> None:
        """Enqueue an arrival-critical high-priority cleaning task and trigger dispatch."""
        room_id = str(room)
        deadline_str = str(arrival_time) if arrival_time is not None else ""

        async with self._session_factory() as session:
            await repositories.enqueue_cleaning_task(
                session,
                room_id,
                deadline=deadline_str,
                priority=100,
            )
            await repositories.append_action_log(
                session,
                "arrival_clean_enqueued",
                payload={"room": room_id, "arrival_time": deadline_str},
                result={"status": "enqueued", "priority": 100},
            )
            await session.commit()

        logger.info("Enqueued high-priority arrival cleaning for room %s (arrival: %s)", room_id, deadline_str)
        await self.dispatch()

    async def on_arrival_cleaning_hook(self, room: str | int, arrival_time: str | None = None) -> None:
        """Hook matching RoomAllocator.CleaningHook to trigger dispatch on arrival priority reservation."""
        await self.dispatch()

    async def on_cleaning_finished(self, room: str | int) -> None:
        """Handle cleaning.finished event: mark task done, mark room clean, free capacity, and dispatch next."""
        room_id = str(room)
        async with self._session_factory() as session:
            await repositories.complete_cleaning_tasks_for_room(session, room_id)
            await repositories.update_room_status(session, room_id, clean=True, cleaner_inside=False)
            await repositories.append_action_log(
                session,
                "cleaning_finished",
                payload={"room": room_id},
                result={"status": "clean", "cleaner_inside": False},
            )
            await session.commit()

        logger.info("Cleaning finished for room %s; capacity freed, triggering dispatch pass", room_id)
        await self.dispatch()

    async def dispatch(self) -> list[CleaningTask]:
        """Dispatch cleaning tasks subject to cleaner capacity and room occupancy guards."""
        async with self._session_factory() as session:
            # 1. Check current capacity
            in_progress_tasks = await repositories.list_cleaning_tasks(session, status="in_progress")
            active_cleaners = len(in_progress_tasks)
            max_cleaners = self._settings.sla.cleaner_count
            available_slots = max_cleaners - active_cleaners

            if time.monotonic() < self._retry_not_before:
                return []  # the hotel just refused a clean request; do not hammer it
            if available_slots <= 0:
                logger.debug(
                    "Cleaning capacity full (%d/%d cleaners busy); dispatch skipped",
                    active_cleaners,
                    max_cleaners,
                )
                return []

            # 2. Check candidate queued tasks (ordered by priority desc, deadline asc, id asc)
            queued_tasks = await repositories.list_cleaning_tasks(session, status="queued")
            if not queued_tasks:
                return []

            # 3. Refresh room state from API at most once per dispatch pass when >= 1 candidate task exists
            try:
                rooms_resp = await self._hotel_client.get_rooms()
                if rooms_resp.rooms:
                    await repositories.upsert_rooms(session, rooms_resp.rooms, rooms_resp.hotel_time)
            except HotelApiError as exc:
                # Stale local state could miss a guest who just moved in, and a cleaner must
                # never enter an occupied room. Skip this pass; housekeeping retries soon.
                logger.warning(
                    "Failed to refresh /rooms before cleaning dispatch (%s); skipping this pass", exc
                )
                return []

            all_rooms = await repositories.list_rooms(session)
            room_map = {r.room: r for r in all_rooms}

            dispatched: list[CleaningTask] = []
            dispatched_rooms: set[str] = set()

            for task in queued_tasks:
                if available_slots <= 0:
                    break

                room_id = task.room
                if room_id in dispatched_rooms:
                    continue

                db_room = room_map.get(room_id)
                if db_room is None:
                    logger.warning("Room %s not found in DB for cleaning task %s; skipping", room_id, task.id)
                    continue

                # Guard 1: Never send a cleaner into an occupied room (guest staying)
                if db_room.occupied_by:
                    logger.debug(
                        "Skipping cleaning task %s for room %s: room is currently occupied by %s",
                        task.id,
                        room_id,
                        db_room.occupied_by,
                    )
                    continue

                # Guard 2: Cleaner inside check
                if db_room.cleaner_inside:
                    logger.debug(
                        "Skipping cleaning task %s for room %s: cleaner is already inside",
                        task.id,
                        room_id,
                    )
                    continue

                # Attempt dispatch via POST /clean
                try:
                    await self._hotel_client.clean(room_id)
                except HotelApiError as exc:
                    logger.error(
                        "POST /clean failed for room %s (task %s): %s; leaving task queued",
                        room_id,
                        task.id,
                        exc,
                    )
                    await repositories.append_action_log(
                        session,
                        "clean_api_failed",
                        payload={"room": room_id, "task_id": task.id},
                        error_code="API_ERROR",
                        result={"error": str(exc)},
                    )
                    # 409 "no cleaner is free until HH:MM" / 5xx: stop this pass and wait a bit.
                    self._retry_not_before = time.monotonic() + _CLEAN_RETRY_SECONDS
                    break

                # Success: update task status, update room status, log action
                await repositories.update_cleaning_task_status(session, task.id, "in_progress")
                await repositories.update_room_status(session, room_id, cleaner_inside=True)
                await repositories.append_action_log(
                    session,
                    "clean",
                    payload={
                        "room": room_id,
                        "task_id": task.id,
                        "priority": task.priority,
                        "deadline": task.deadline,
                    },
                    result={"status": "dispatched"},
                )

                dispatched_rooms.add(room_id)
                available_slots -= 1
                dispatched.append(task)

            await session.commit()
            return dispatched
