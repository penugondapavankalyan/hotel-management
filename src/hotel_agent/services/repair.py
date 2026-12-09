"""Repair service: deduplicated repair queue, one repair person, earliest-deadline-first.

Flow: ``enqueue_repair`` queues a task (deadline = queue time + ``sla.repair_deadline_minutes``)
and tries to dispatch; ``dispatch`` sends ``POST /repair`` for the earliest-deadline queued
task whenever a repair person is free; ``on_repair_finished`` marks the room's task done and
dispatches the next one.

If ``POST /repair`` fails (``HotelApiError``) the task stays queued and no further attempt is
made for ``RETRY_MIN_INTERVAL_SECONDS``. The event loop (Sub-Task 9) should call ``dispatch()``
periodically; it makes no API call when nothing is queued or the repair person is busy.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError
from hotel_agent.config import Settings
from hotel_agent.db import repositories
from hotel_agent.db.models import RepairTask
from hotel_agent.services.cleaning import compute_cleaning_deadline

logger = logging.getLogger("hotel_agent.services.repair")

# The brief has exactly one repair person; there is no config field for it (and none is needed).
REPAIRER_COUNT = 1

# After a failed POST /repair, do not try again sooner than this (no tight retry loop).
RETRY_MIN_INTERVAL_SECONDS = 5.0


def compute_deadline(base_time: Any, minutes: int) -> str:
    """Return ``base_time + minutes`` using the shared hotel-time helper.

    TODO: Open Item 3 (hotel_time format unconfirmed). Delegates to the same isolated
    arithmetic as cleaning deadlines. Fails safe: unparseable or missing times give ``""``,
    which sorts first (most urgent) in the deadline-ordered queues.
    """
    return compute_cleaning_deadline(base_time, minutes)


class RepairService:
    """Repair queue and dispatch for the single repair person."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._hotel_client = hotel_client
        self._session_factory = session_factory
        self._settings = settings
        self._lock = asyncio.Lock()
        self._retry_not_before = 0.0

    async def enqueue_repair(
        self,
        room: str | int,
        source_message_id: str | int | None = None,
        queued_at: Any = None,
    ) -> RepairTask:
        """Queue a repair for ``room`` unless one is already queued or in progress.

        ``queued_at`` defaults to the client's latest raw ``hotel_time``. Returns the new or
        the already-active task, then triggers a dispatch pass.
        """
        room_id = str(room)
        if queued_at is None:
            queued_at = self._hotel_client.last_hotel_time
        deadline = compute_deadline(queued_at, self._settings.sla.repair_deadline_minutes)

        async with self._lock:
            async with self._session_factory() as session:
                existing = await repositories.get_active_repair_task(session, room_id)
                if existing is not None:
                    logger.info(
                        "Repair for room %s already %s (task %s); not queued again",
                        room_id,
                        existing.status,
                        existing.id,
                    )
                    return existing
                task = await repositories.enqueue_repair_task(
                    session,
                    room_id,
                    queued_at=str(queued_at) if queued_at is not None else None,
                    deadline=deadline,
                    source_message_id=source_message_id,
                )
                await repositories.append_action_log(
                    session,
                    "repair_enqueued",
                    payload={
                        "room": room_id,
                        "source_message_id": str(source_message_id) if source_message_id is not None else None,
                        "deadline": deadline,
                    },
                    result={"status": "queued"},
                )
                await session.commit()
        logger.info("Repair queued for room %s (deadline: %s)", room_id, deadline or "urgent (fallback)")
        await self.dispatch()
        return task

    async def dispatch(self) -> list[RepairTask]:
        """Send queued repairs, earliest deadline first, within ``REPAIRER_COUNT`` capacity."""
        async with self._lock:
            async with self._session_factory() as session:
                in_progress = await repositories.list_repair_tasks(session, status="in_progress")
                slots = REPAIRER_COUNT - len(in_progress)
                if slots <= 0:
                    return []
                queued = await repositories.list_repair_tasks(session, status="queued")
                if not queued:
                    return []
                if time.monotonic() < self._retry_not_before:
                    logger.debug("Repair dispatch skipped: backing off after an API error")
                    return []

                dispatched: list[RepairTask] = []
                for task in queued:
                    if slots <= 0:
                        break
                    try:
                        await self._hotel_client.repair(task.room)
                    except HotelApiError as exc:
                        logger.error(
                            "POST /repair failed for room %s (task %s): %s; leaving task queued",
                            task.room,
                            task.id,
                            exc,
                        )
                        await repositories.append_action_log(
                            session,
                            "repair_api_failed",
                            payload={"room": task.room, "task_id": task.id},
                            error_code="API_ERROR",
                            result={"error": str(exc)},
                        )
                        self._retry_not_before = time.monotonic() + RETRY_MIN_INTERVAL_SECONDS
                        break  # API trouble: do not hammer it with the remaining tasks
                    await repositories.update_repair_task_status(session, task.id, "in_progress")
                    await repositories.append_action_log(
                        session,
                        "repair",
                        payload={
                            "room": task.room,
                            "task_id": task.id,
                            "deadline": task.deadline,
                            "source_message_id": task.source_message_id,
                        },
                        result={"status": "dispatched"},
                    )
                    slots -= 1
                    dispatched.append(task)
                await session.commit()
                return dispatched

    async def on_repair_finished(self, room: str | int) -> None:
        """Handle ``repair.finished``: mark the room's repair done and dispatch the next one."""
        room_id = str(room)
        async with self._lock:
            async with self._session_factory() as session:
                await repositories.complete_repair_tasks_for_room(session, room_id)
                await repositories.append_action_log(
                    session,
                    "repair_finished",
                    payload={"room": room_id},
                    result={"status": "done"},
                )
                await session.commit()
        logger.info("Repair finished for room %s; repair person free, dispatching next", room_id)
        await self.dispatch()
