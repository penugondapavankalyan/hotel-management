"""SQLAlchemy 2.0 ORM models for the hotel agent local working state."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Base for all database models."""


class EventCursor(Base):
    """Stores the latest event polling cursor for resumption across restarts."""

    __tablename__ = "event_cursors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    cursor: Mapped[str | None] = mapped_column(String, nullable=True)


class HeldRoom(Base):
    """A room the hotel must keep empty and clean for a time window (from a notice).

    ``start`` / ``end`` are ``HH:MM`` hotel clock strings. ``status`` is ``active`` until the
    window has ended, then ``done``.
    """

    __tablename__ = "held_rooms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String, index=True)
    start: Mapped[str] = mapped_column(String)
    end: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="active")
    source_event_id: Mapped[str | None] = mapped_column(String, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)


class RunState(Base):
    """Single-row bookkeeping about the run: the last hotel_time seen (raw string).

    Used to detect that a new hotel day started (hotel_time went backwards).
    """

    __tablename__ = "run_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    last_hotel_time: Mapped[str | None] = mapped_column(String, nullable=True)


class Room(Base):
    """Local working copy of hotel room state."""

    __tablename__ = "rooms"

    room: Mapped[str] = mapped_column(String, primary_key=True)
    floor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    type: Mapped[str | None] = mapped_column(String, nullable=True)
    occupied_by: Mapped[str | None] = mapped_column(String, nullable=True)
    clean: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    cleaner_inside: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    updated: Mapped[str | None] = mapped_column(String, nullable=True)


class Booking(Base):
    """Local working copy of booking state and room allocations."""

    __tablename__ = "bookings"

    booking_id: Mapped[str] = mapped_column(String, primary_key=True)
    guest: Mapped[str | None] = mapped_column(String, nullable=True)
    room_type: Mapped[str | None] = mapped_column(String, nullable=True)
    children: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    step_free: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    nights: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True)
    assigned_room: Mapped[str | None] = mapped_column(String, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    preferences: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    arrival_time: Mapped[str | None] = mapped_column(String, nullable=True)
    checkout_due: Mapped[str | None] = mapped_column(String, nullable=True)
    arrived: Mapped[bool] = mapped_column(Boolean, default=False)
    hotel_time: Mapped[str | None] = mapped_column(String, nullable=True)


class Message(Base):
    """Incoming guest messages and reply status to prevent duplicate replies."""

    __tablename__ = "messages"

    message_id: Mapped[str] = mapped_column(String, primary_key=True)
    booking_id: Mapped[str | None] = mapped_column(String, nullable=True)
    text: Mapped[str] = mapped_column(Text)
    received_at: Mapped[str | None] = mapped_column(String, nullable=True)
    deadline: Mapped[str | None] = mapped_column(String, nullable=True)
    topics: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    escalate: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    replied: Mapped[bool] = mapped_column(Boolean, default=False)
    reply_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class CleaningTask(Base):
    """Cleaning queue items and dispatch state."""

    __tablename__ = "cleaning_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="queued")  # queued, in_progress, done
    queued_at: Mapped[str | None] = mapped_column(String, nullable=True)
    deadline: Mapped[str | None] = mapped_column(String, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)


class RepairTask(Base):
    """Repair queue items and dispatch state."""

    __tablename__ = "repair_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="queued")  # queued, in_progress, done
    queued_at: Mapped[str | None] = mapped_column(String, nullable=True)
    deadline: Mapped[str | None] = mapped_column(String, nullable=True)
    source_message_id: Mapped[str | None] = mapped_column(String, nullable=True)


class ActionLog(Base):
    """Audit log of API actions, payloads, and results."""

    __tablename__ = "action_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[str | None] = mapped_column(String, nullable=True)
    action: Mapped[str] = mapped_column(String)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
