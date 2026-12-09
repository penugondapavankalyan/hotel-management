"""Repository functions for interacting with the local SQLite working state."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hotel_agent.api import schemas as api_schemas
from hotel_agent.db.models import (
    ActionLog,
    Booking,
    CleaningTask,
    EventCursor,
    HeldRoom,
    Message,
    RepairTask,
    Room,
    RunState,
)

# --- Event Cursor ----------------------------------------------------------------


async def get_event_cursor(session: AsyncSession) -> str | None:
    """Retrieve the last recorded event cursor, or None if not set."""
    cursor_row = await session.get(EventCursor, 1)
    return cursor_row.cursor if cursor_row else None


async def set_event_cursor(session: AsyncSession, cursor: str | int | None) -> None:
    """Persist the latest event cursor (single-row table, id=1)."""
    val = str(cursor) if cursor is not None else None
    cursor_row = await session.get(EventCursor, 1)
    if cursor_row is None:
        cursor_row = EventCursor(id=1, cursor=val)
        session.add(cursor_row)
    else:
        cursor_row.cursor = val


# --- Run state / new-day reset ---------------------------------------------------


async def get_last_hotel_time(session: AsyncSession) -> str | None:
    """Last raw hotel_time persisted by the event loop, or None."""
    row = await session.get(RunState, 1)
    return row.last_hotel_time if row else None


async def set_last_hotel_time(session: AsyncSession, hotel_time: Any) -> None:
    """Persist the latest raw hotel_time (single-row table, id=1)."""
    val = str(hotel_time) if hotel_time is not None else None
    row = await session.get(RunState, 1)
    if row is None:
        session.add(RunState(id=1, last_hotel_time=val))
    else:
        row.last_hotel_time = val


async def reset_day_state(session: AsyncSession) -> None:
    """Clear all per-day working state for a new hotel day.

    Rooms, bookings, messages, tasks, the event cursor and the stored hotel_time are deleted.
    The action log is kept as an audit trail.
    """
    for model in (Room, Booking, Message, CleaningTask, RepairTask, HeldRoom, EventCursor, RunState):
        await session.execute(delete(model))


# --- Held rooms (notice) ---------------------------------------------------------


async def add_held_room(
    session: AsyncSession,
    room: str,
    start: str,
    end: str,
    *,
    source_event_id: str | None = None,
    text: str | None = None,
) -> tuple[HeldRoom, bool]:
    """Idempotently record a hold. Returns ``(row, created)``."""
    stmt = select(HeldRoom).where(
        HeldRoom.room == room,
        HeldRoom.start == start,
        HeldRoom.end == end,
        HeldRoom.source_event_id == source_event_id,
    )
    existing = (await session.scalars(stmt)).first()
    if existing is not None:
        return existing, False
    row = HeldRoom(
        room=room, start=start, end=end, status="active", source_event_id=source_event_id, text=text
    )
    session.add(row)
    return row, True


async def list_held_rooms(session: AsyncSession, *, active_only: bool = True) -> list[HeldRoom]:
    """Holds, by default only those whose window has not ended."""
    stmt = select(HeldRoom).order_by(HeldRoom.id)
    if active_only:
        stmt = stmt.where(HeldRoom.status == "active")
    return list((await session.scalars(stmt)).all())


async def active_held_room_ids(session: AsyncSession) -> set[str]:
    """Room numbers that new assignments must avoid right now."""
    return {h.room for h in await list_held_rooms(session)}


async def finish_held_room(session: AsyncSession, held_id: int) -> None:
    """Mark a hold as over so the room can be assigned again."""
    row = await session.get(HeldRoom, held_id)
    if row is not None:
        row.status = "done"


# --- Rooms -----------------------------------------------------------------------


async def get_room(session: AsyncSession, room_id: str | int) -> Room | None:
    """Get a room by room number."""
    return await session.get(Room, str(room_id))


async def list_rooms(session: AsyncSession) -> list[Room]:
    """List all rooms ordered by room number."""
    stmt = select(Room).order_by(Room.room)
    result = await session.scalars(stmt)
    return list(result.all())


async def upsert_rooms(
    session: AsyncSession,
    rooms: Sequence[api_schemas.Room],
    hotel_time: str | None = None,
) -> None:
    """Upsert rooms received from the hotel API."""
    for api_room in rooms:
        if api_room.room is None:
            continue
        room_id = str(api_room.room)
        db_room = await session.get(Room, room_id)
        if db_room is None:
            db_room = Room(room=room_id)
            session.add(db_room)

        if api_room.floor is not None:
            db_room.floor = api_room.floor
        if api_room.type is not None:
            db_room.type = api_room.type
        if api_room.occupied_by is not None:
            db_room.occupied_by = str(api_room.occupied_by) if api_room.occupied_by else None
        else:
            db_room.occupied_by = None
        if api_room.clean is not None:
            db_room.clean = api_room.clean
        if api_room.cleaner_inside is not None:
            db_room.cleaner_inside = api_room.cleaner_inside
        if hotel_time is not None:
            db_room.updated = hotel_time


async def update_room_status(
    session: AsyncSession,
    room_id: str | int,
    *,
    clean: bool | None = None,
    cleaner_inside: bool | None = None,
    occupied_by: str | None = None,
    updated: str | None = None,
) -> Room | None:
    """Update operational flags on a room."""
    db_room = await session.get(Room, str(room_id))
    if db_room is None:
        return None
    if clean is not None:
        db_room.clean = clean
    if cleaner_inside is not None:
        db_room.cleaner_inside = cleaner_inside
    if occupied_by is not None:
        db_room.occupied_by = occupied_by if occupied_by != "" else None
    if updated is not None:
        db_room.updated = updated
    return db_room


# --- Bookings --------------------------------------------------------------------


async def get_booking(session: AsyncSession, booking_id: str | int) -> Booking | None:
    """Get a booking by booking ID."""
    return await session.get(Booking, str(booking_id))


async def list_bookings(session: AsyncSession) -> list[Booking]:
    """List all bookings ordered by booking ID."""
    stmt = select(Booking).order_by(Booking.booking_id)
    result = await session.scalars(stmt)
    return list(result.all())


async def list_bookings_needing_room(session: AsyncSession) -> list[Booking]:
    """List active bookings that have no assigned room."""
    stmt = (
        select(Booking)
        .where(
            Booking.assigned_room.is_(None),
            (Booking.status != "cancelled") | Booking.status.is_(None),
        )
        .order_by(Booking.booking_id)
    )
    result = await session.scalars(stmt)
    return list(result.all())


async def upsert_bookings(
    session: AsyncSession,
    bookings: Sequence[api_schemas.Booking],
    hotel_time: str | None = None,
) -> None:
    """Upsert bookings received from the hotel API."""
    for api_booking in bookings:
        if api_booking.booking_id is None:
            continue
        b_id = str(api_booking.booking_id)
        db_booking = await session.get(Booking, b_id)
        if db_booking is None:
            db_booking = Booking(booking_id=b_id)
            session.add(db_booking)

        if api_booking.guest is not None:
            db_booking.guest = str(api_booking.guest)
        if api_booking.room_type is not None:
            db_booking.room_type = api_booking.room_type
        if api_booking.children is not None:
            db_booking.children = api_booking.children
        if api_booking.step_free is not None:
            db_booking.step_free = api_booking.step_free
        if api_booking.nights is not None:
            db_booking.nights = api_booking.nights
        if api_booking.status is not None:
            db_booking.status = api_booking.status
        if api_booking.comment is not None:
            if db_booking.comment != api_booking.comment:
                db_booking.preferences = None  # comment changed: re-interpret it
            db_booking.comment = api_booking.comment
        if api_booking.arrival_time is not None:
            db_booking.arrival_time = str(api_booking.arrival_time)
        if api_booking.checkout_due is not None:
            db_booking.checkout_due = str(api_booking.checkout_due)
        # The report's room is only trusted for guests already in the hotel (start-of-day state);
        # for expected bookings it can be stale or a hotel default, never a decision of ours.
        if (
            api_booking.room is not None
            and db_booking.assigned_room is None
            and (api_booking.status or db_booking.status) == "in_house"
        ):
            db_booking.assigned_room = str(api_booking.room)
        if hotel_time is not None:
            db_booking.hotel_time = hotel_time


async def set_assigned_room(
    session: AsyncSession,
    booking_id: str | int,
    room: str | int | None,
) -> Booking | None:
    """Set or clear the assigned room for a booking."""
    db_booking = await session.get(Booking, str(booking_id))
    if db_booking is None:
        return None
    db_booking.assigned_room = str(room) if room is not None else None
    return db_booking


async def set_booking_preferences(
    session: AsyncSession,
    booking_id: str | int,
    preferences: dict[str, Any],
) -> Booking | None:
    """Store LLM-parsed room preferences on a booking."""
    db_booking = await session.get(Booking, str(booking_id))
    if db_booking is None:
        return None
    db_booking.preferences = preferences
    return db_booking


async def mark_booking_arrived(session: AsyncSession, booking_id: str | int) -> Booking | None:
    """Mark a booking as arrived."""
    db_booking = await session.get(Booking, str(booking_id))
    if db_booking is None:
        return None
    db_booking.arrived = True
    db_booking.status = "arrived"
    return db_booking


async def mark_booking_checked_out(
    session: AsyncSession,
    booking_id: str | int,
) -> Booking | None:
    """Mark a booking as checked out. The assigned room is kept (history, room lookup)."""
    db_booking = await session.get(Booking, str(booking_id))
    if db_booking is None:
        return None
    db_booking.status = "checked_out"
    return db_booking


async def mark_booking_cancelled(
    session: AsyncSession,
    booking_id: str | int,
) -> Booking | None:
    """Mark a booking as cancelled and release assigned room."""
    db_booking = await session.get(Booking, str(booking_id))
    if db_booking is None:
        return None
    db_booking.status = "cancelled"
    db_booking.assigned_room = None
    return db_booking


# --- Messages --------------------------------------------------------------------


async def record_message(
    session: AsyncSession,
    message_id: str | int,
    text: str,
    *,
    booking_id: str | int | None = None,
    received_at: str | None = None,
    deadline: str | None = None,
    topics: list[str] | None = None,
    escalate: bool | None = None,
) -> Message:
    """Record an incoming message idempotently."""
    m_id = str(message_id)
    db_msg = await session.get(Message, m_id)
    if db_msg is not None:
        return db_msg

    db_msg = Message(
        message_id=m_id,
        booking_id=str(booking_id) if booking_id is not None else None,
        text=text,
        received_at=received_at,
        deadline=deadline,
        topics=topics,
        escalate=escalate,
        replied=False,
    )
    session.add(db_msg)
    return db_msg


async def get_message(session: AsyncSession, message_id: str | int) -> Message | None:
    """Get a message by message ID."""
    return await session.get(Message, str(message_id))


async def mark_message_replied(
    session: AsyncSession,
    message_id: str | int,
    *,
    reply_text: str | None = None,
    topics: list[str] | None = None,
    escalate: bool | None = None,
) -> bool:
    """Mark a message as replied.

    Returns True if successfully marked as replied.
    Returns False if the message was ALREADY replied to (preventing duplicate replies).
    """
    m_id = str(message_id)
    db_msg = await session.get(Message, m_id)
    if db_msg is not None:
        if db_msg.replied:
            return False
        db_msg.replied = True
        if reply_text is not None:
            db_msg.reply_text = reply_text
        if topics is not None:
            db_msg.topics = topics
        if escalate is not None:
            db_msg.escalate = escalate
        return True

    # If message was not recorded before, record it directly as replied
    db_msg = Message(
        message_id=m_id,
        text="",
        replied=True,
        reply_text=reply_text,
        topics=topics,
        escalate=escalate,
    )
    session.add(db_msg)
    return True


async def set_message_analysis(
    session: AsyncSession,
    message_id: str | int,
    *,
    reply_text: str,
    topics: list[str],
    escalate: bool,
    deadline: str | None = None,
) -> Message | None:
    """Persist the analysis (draft reply, topics, escalate, deadline) of an unreplied message."""
    db_msg = await session.get(Message, str(message_id))
    if db_msg is None:
        return None
    db_msg.reply_text = reply_text
    db_msg.topics = topics
    db_msg.escalate = escalate
    db_msg.deadline = deadline
    return db_msg


async def release_message_reply(session: AsyncSession, message_id: str | int) -> bool:
    """Undo `mark_message_replied` after a failed send so the message is pending again.

    Returns True if the message was replied and is now pending, False otherwise.
    """
    db_msg = await session.get(Message, str(message_id))
    if db_msg is None or not db_msg.replied:
        return False
    db_msg.replied = False
    return True


async def list_pending_messages(session: AsyncSession) -> list[Message]:
    """List messages that have not been replied to (order is not significant)."""
    stmt = select(Message).where(Message.replied.is_(False))
    result = await session.scalars(stmt)
    return list(result.all())


# --- Cleaning Tasks --------------------------------------------------------------


async def enqueue_cleaning_task(
    session: AsyncSession,
    room: str | int,
    *,
    queued_at: str | None = None,
    deadline: str | None = None,
    priority: int = 0,
) -> CleaningTask:
    """Enqueue a cleaning task for a room."""
    task = CleaningTask(
        room=str(room),
        status="queued",
        queued_at=queued_at,
        deadline=deadline,
        priority=priority,
    )
    session.add(task)
    return task


async def list_cleaning_tasks(
    session: AsyncSession,
    status: str | None = None,
) -> list[CleaningTask]:
    """List cleaning tasks, optionally filtered by status, ordered by priority and deadline."""
    stmt = select(CleaningTask)
    if status is not None:
        stmt = stmt.where(CleaningTask.status == status)
    stmt = stmt.order_by(CleaningTask.priority.desc(), CleaningTask.deadline.asc(), CleaningTask.id.asc())
    result = await session.scalars(stmt)
    return list(result.all())


async def update_cleaning_task_status(
    session: AsyncSession,
    task_id: int,
    status: str,
) -> CleaningTask | None:
    """Update status of a cleaning task (e.g. queued -> in_progress -> done)."""
    task = await session.get(CleaningTask, task_id)
    if task is None:
        return None
    task.status = status
    return task


async def complete_cleaning_tasks_for_room(
    session: AsyncSession,
    room: str | int,
) -> list[CleaningTask]:
    """Mark in_progress and queued cleaning tasks for a room as done."""
    stmt = (
        select(CleaningTask)
        .where(
            CleaningTask.room == str(room),
            CleaningTask.status.in_(["in_progress", "queued"]),
        )
        .order_by(CleaningTask.id.asc())
    )
    result = await session.scalars(stmt)
    tasks = list(result.all())
    for task in tasks:
        task.status = "done"
    return tasks


# --- Repair Tasks ----------------------------------------------------------------


async def enqueue_repair_task(
    session: AsyncSession,
    room: str | int,
    *,
    queued_at: str | None = None,
    deadline: str | None = None,
    source_message_id: str | int | None = None,
) -> RepairTask:
    """Enqueue a repair task for a room."""
    task = RepairTask(
        room=str(room),
        status="queued",
        queued_at=queued_at,
        deadline=deadline,
        source_message_id=str(source_message_id) if source_message_id is not None else None,
    )
    session.add(task)
    return task


async def list_repair_tasks(
    session: AsyncSession,
    status: str | None = None,
) -> list[RepairTask]:
    """List repair tasks, optionally filtered by status, ordered by deadline."""
    stmt = select(RepairTask)
    if status is not None:
        stmt = stmt.where(RepairTask.status == status)
    stmt = stmt.order_by(RepairTask.deadline.asc(), RepairTask.id.asc())
    result = await session.scalars(stmt)
    return list(result.all())


async def update_repair_task_status(
    session: AsyncSession,
    task_id: int,
    status: str,
) -> RepairTask | None:
    """Update status of a repair task (e.g. queued -> in_progress -> done)."""
    task = await session.get(RepairTask, task_id)
    if task is None:
        return None
    task.status = status
    return task


async def get_active_repair_task(session: AsyncSession, room: str | int) -> RepairTask | None:
    """Return a queued or in_progress repair task for the room, if any."""
    stmt = (
        select(RepairTask)
        .where(
            RepairTask.room == str(room),
            RepairTask.status.in_(["queued", "in_progress"]),
        )
        .order_by(RepairTask.id.asc())
        .limit(1)
    )
    return await session.scalar(stmt)


async def complete_repair_tasks_for_room(
    session: AsyncSession,
    room: str | int,
) -> list[RepairTask]:
    """Mark in_progress and queued repair tasks for a room as done."""
    stmt = (
        select(RepairTask)
        .where(
            RepairTask.room == str(room),
            RepairTask.status.in_(["in_progress", "queued"]),
        )
        .order_by(RepairTask.id.asc())
    )
    result = await session.scalars(stmt)
    tasks = list(result.all())
    for task in tasks:
        task.status = "done"
    return tasks


# --- Action Log ------------------------------------------------------------------


async def append_action_log(
    session: AsyncSession,
    action: str,
    *,
    payload: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    ts: str | None = None,
) -> ActionLog:
    """Append an entry to the action audit log."""
    log_entry = ActionLog(
        action=action,
        payload=payload,
        result=result,
        error_code=error_code,
        ts=ts,
    )
    session.add(log_entry)
    return log_entry


async def list_action_logs(
    session: AsyncSession,
    limit: int = 100,
) -> list[ActionLog]:
    """Retrieve recent action log entries."""
    stmt = select(ActionLog).order_by(ActionLog.id.desc()).limit(limit)
    res = await session.scalars(stmt)
    return list(res.all())
