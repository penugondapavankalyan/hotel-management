"""Exceptions raised by the hotel API client."""

from __future__ import annotations

from typing import Any


class HotelApiError(Exception):
    """Base error. `status` and `body` are set when the server answered."""

    def __init__(self, message: str, *, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class NoHotelDayError(HotelApiError):
    """HTTP 409: the server says no hotel day is running (not started yet, or already over)."""


class HotelDayOverError(HotelApiError):
    """HTTP 410: the hotel day has finished; no further data will be served."""


class HotelApiTransportError(HotelApiError):
    """No usable HTTP response (connect error, timeout, network failure)."""


class HotelApiResponseError(HotelApiError):
    """The server answered, but the body was not valid JSON for the expected schema."""
