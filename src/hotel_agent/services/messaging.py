"""Messaging service: one reply per guest message, deadline-ordered retry, repair trigger.

Reply ordering (at-most-once, chosen to avoid a double send):
    1. Record the message (idempotent) and commit.
    2. Analyse it once (one LLM call, cached) and persist reply text, topics, escalate and
       deadline on the message row. A retry reuses the stored analysis; no second LLM call.
    3. Under a lock, claim the reply with ``mark_message_replied`` and commit. If the guard
       returns False (already replied/claimed), nothing is sent.
    4. ``POST /reply``. If it fails with a ``HotelApiError`` the claim is released
       (``release_message_reply``) so the message is pending again for ``retry_pending()``.

Claiming before sending means a crash between 3 and 4 loses that one reply rather than
sending it twice (the brief allows one reply per message). A send that raised
``HotelApiResponseError`` (server answered 2xx with an unusable body) keeps its claim because
the reply was almost certainly accepted. A 4xx answer other than 408/429 is permanent, so the
claim is kept and the failure is logged instead of retrying forever.

Deadlines: ``received_at + sla.message_reply_minutes``, or ``sla.safety_reply_minutes`` when
the topics include ``safety`` or ``escalate`` is true. They are stored for audit and to order
the retry queue. The time arithmetic is isolated in ``compute_deadline`` (Open Item 3).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hotel_agent.api import HotelApiClient, HotelApiError, HotelApiResponseError
from hotel_agent.config import Settings
from hotel_agent.db import repositories
from hotel_agent.llm import LLMService, MessageAnalysis
from hotel_agent.services.repair import RepairService, compute_deadline

logger = logging.getLogger("hotel_agent.services.messaging")

# After a failed POST /reply, retry_pending() waits at least this long before trying again.
RETRY_MIN_INTERVAL_SECONDS = 5.0

_URGENT_TOPIC = "safety"
_REPAIR_TOPICS = ("room_problem", "safety")  # a broken item reported under either topic


def _is_permanent_client_error(exc: HotelApiError) -> bool:
    """4xx other than 408 (timeout) and 429 (rate limit): retrying cannot help."""
    status = exc.status
    return status is not None and 400 <= status < 500 and status not in (408, 429)


class MessagingService:
    """Answers each guest message exactly once and queues repairs for broken items."""

    def __init__(
        self,
        hotel_client: HotelApiClient,
        session_factory: async_sessionmaker[AsyncSession],
        llm_service: LLMService,
        settings: Settings,
        repair_service: RepairService | None = None,
    ) -> None:
        self._hotel_client = hotel_client
        self._session_factory = session_factory
        self._llm = llm_service
        self._settings = settings
        self._repair = repair_service
        self._send_lock = asyncio.Lock()
        self._retry_not_before = 0.0

    # --- public API ------------------------------------------------------------

    async def on_message_received(
        self,
        message_id: str | int,
        booking_id: str | int | None,
        text: str,
        received_at: Any = None,
    ) -> bool:
        """Handle ``message.received``. Returns True if a reply was sent by this call.

        Safe to call repeatedly for the same ``message_id``: only one reply is ever sent.
        ``received_at`` defaults to the client's latest raw ``hotel_time``.
        """
        if received_at is None:
            received_at = self._hotel_client.last_hotel_time
        async with self._session_factory() as session:
            message = await repositories.record_message(
                session,
                message_id,
                text,
                booking_id=booking_id,
                received_at=str(received_at) if received_at is not None else None,
            )
            await session.commit()
            if message.replied:
                logger.debug("Message %s already replied; ignoring duplicate event", message_id)
                return False
        return await self._process(str(message_id))

    async def retry_pending(self) -> int:
        """Retry unreplied messages, safety/escalated first, then earliest deadline.

        Call periodically from the event loop. Makes no call when nothing is pending, and
        stops at the first API failure and backs off for ``RETRY_MIN_INTERVAL_SECONDS``.
        Returns the number of replies sent.
        """
        if time.monotonic() < self._retry_not_before:
            return 0
        async with self._session_factory() as session:
            pending = await repositories.list_pending_messages(session)
        pending.sort(key=lambda m: (0 if self._is_urgent(m.topics, m.escalate) else 1, m.deadline or "", m.message_id))
        sent = 0
        for message in pending:
            if await self._process(message.message_id):
                sent += 1
            elif time.monotonic() < self._retry_not_before:
                break  # API trouble: do not hammer it with the rest
        return sent

    # --- internals -------------------------------------------------------------

    @staticmethod
    def _is_urgent(topics: list[str] | None, escalate: bool | None) -> bool:
        return bool(escalate) or _URGENT_TOPIC in (topics or [])

    def _reply_deadline(self, received_at: str | None, topics: list[str], escalate: bool) -> str:
        sla = self._settings.sla
        minutes = sla.safety_reply_minutes if self._is_urgent(topics, escalate) else sla.message_reply_minutes
        return compute_deadline(received_at, minutes)

    async def _process(self, message_id: str) -> bool:
        """Analyse (once), then claim and send the reply. Returns True if sent."""
        async with self._session_factory() as session:
            message = await repositories.get_message(session, message_id)
            if message is None or message.replied:
                return False
            booking_id, text, received_at = message.booking_id, message.text, message.received_at
            analysed = message.reply_text is not None and message.topics is not None
            reply_text, topics, escalate = message.reply_text, list(message.topics or []), bool(message.escalate)

        if not analysed:
            analysis = await self._llm.analyse_message(text)
            reply_text, topics, escalate = analysis.reply, list(analysis.topics), analysis.escalate
            # Repair first: the room-level dedupe makes a repeat after a crash harmless.
            await self._maybe_enqueue_repair(message_id, booking_id, analysis)
            deadline = self._reply_deadline(received_at, topics, escalate)
            async with self._session_factory() as session:
                await repositories.set_message_analysis(
                    session,
                    message_id,
                    reply_text=reply_text,
                    topics=topics,
                    escalate=escalate,
                    deadline=deadline,
                )
                await session.commit()
            logger.info(
                "Message %s analysed (source=%s, topics=%s, escalate=%s, deadline=%s)",
                message_id,
                analysis.source,
                topics,
                escalate,
                deadline or "urgent (fallback)",
            )
        return await self._claim_and_send(message_id, reply_text or "", topics, escalate)

    async def _claim_and_send(self, message_id: str, reply_text: str, topics: list[str], escalate: bool) -> bool:
        async with self._send_lock:
            async with self._session_factory() as session:
                claimed = await repositories.mark_message_replied(
                    session, message_id, reply_text=reply_text, topics=topics, escalate=escalate
                )
                if not claimed:
                    logger.debug("Message %s already replied; not sending again", message_id)
                    return False
                await session.commit()

            try:
                await self._hotel_client.reply(message_id, reply_text, topics, escalate)
            except HotelApiResponseError as exc:
                # The server answered 2xx: treat the reply as accepted, keep the claim.
                logger.warning("Reply for message %s got an unreadable answer (%s); not retrying", message_id, exc)
            except HotelApiError as exc:
                if exc.status == 409 and "already" in str(exc.body).lower():
                    # An earlier attempt (e.g. one that timed out with a 504) did go through.
                    logger.info("Reply for message %s was already accepted by the hotel; done", message_id)
                else:
                    permanent = _is_permanent_client_error(exc)
                    await self._log_failure(message_id, exc, release=not permanent)
                    if permanent:
                        logger.error("POST /reply rejected for message %s (%s); giving up", message_id, exc)
                    else:
                        self._retry_not_before = time.monotonic() + RETRY_MIN_INTERVAL_SECONDS
                        logger.error(
                            "POST /reply failed for message %s (%s); kept pending for retry", message_id, exc
                        )
                    return False

        async with self._session_factory() as session:
            await repositories.append_action_log(
                session,
                "reply",
                payload={"message_id": message_id, "topics": topics, "escalate": escalate},
                result={"status": "sent"},
            )
            await session.commit()
        return True

    async def _log_failure(self, message_id: str, exc: HotelApiError, *, release: bool) -> None:
        async with self._session_factory() as session:
            if release:
                await repositories.release_message_reply(session, message_id)
            await repositories.append_action_log(
                session,
                "reply_api_failed",
                payload={"message_id": message_id, "retry": release},
                error_code="API_ERROR",
                result={"error": str(exc)},
            )
            await session.commit()

    async def _maybe_enqueue_repair(self, message_id: str, booking_id: str | None, analysis: MessageAnalysis) -> None:
        """Queue a repair only for a broken item reported as a room problem."""
        if not (analysis.broken_item and any(t in analysis.topics for t in _REPAIR_TOPICS)):
            return
        if self._repair is None:
            logger.warning("Message %s reports a broken item but no repair service is wired", message_id)
            return
        room = await self._guest_room(booking_id)
        if room is None:
            logger.info("Message %s reports a broken item but the guest has no room; repair skipped", message_id)
            return
        await self._repair.enqueue_repair(room, source_message_id=message_id)

    async def _guest_room(self, booking_id: str | None) -> str | None:
        """The guest's current room: the booking's assigned room, else the room they occupy."""
        if booking_id is None:
            return None
        async with self._session_factory() as session:
            booking = await repositories.get_booking(session, booking_id)
            if booking is None:
                return None
            if booking.assigned_room:
                return booking.assigned_room
            keys = {str(booking.booking_id), booking.guest} - {None}
            for room in await repositories.list_rooms(session):
                if room.occupied_by in keys:
                    return room.room
        return None

