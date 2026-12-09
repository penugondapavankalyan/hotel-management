"""Async client for the hotel REST API."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import date, datetime, time as dt_time
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from hotel_agent.api.errors import (
    HotelApiError,
    HotelDayOverError,
    HotelApiResponseError,
    HotelApiTransportError,
    NoHotelDayError,
)
from hotel_agent.api.rate_limiter import TokenBucketRateLimiter
from hotel_agent.api.schemas import (
    ActionResponse,
    AssignRequest,
    BookingsResponse,
    CleanRequest,
    EventsResponse,
    HotelResponse,
    Identifier,
    ReplyRequest,
    RepairRequest,
    RoomsResponse,
    StatusResponse,
)
from hotel_agent.config import Settings

logger = logging.getLogger("hotel_agent.api")

_ResponseT = TypeVar("_ResponseT", bound=HotelResponse)

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 3  # retries after the first attempt, GET only
DEFAULT_BACKOFF_BASE_SECONDS = 0.5
DEFAULT_BACKOFF_MAX_SECONDS = 8.0
_MAX_ERROR_BODY_CHARS = 500
_MIN_RATIO_WINDOW_SECONDS = 1.0


class HotelApiClient:
    """Typed gateway to the hotel API.

    Every request (including retries) first takes a token from the shared rate
    limiter. Only GET requests are retried, and only for transient failures
    (transport errors, timeouts, HTTP 5xx and 429). POST requests are sent once.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # The key is only placed in the header; it is never logged.
        self._http = httpx.AsyncClient(
            base_url=settings.secrets.hotel_api_base_url + "/",
            headers={
                "Authorization": f"Bearer {settings.secrets.hotel_api_key.get_secret_value()}",
                "Accept": "application/json",
            },
            timeout=timeout_seconds,
            transport=transport,
        )
        self._limiter = TokenBucketRateLimiter(settings.rate_limit_per_second)
        self._max_retries = max_retries
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds

        self._last_hotel_time: Any = None
        self._anchor: tuple[datetime, float] | None = None  # (hotel time, monotonic)
        self._time_ratio: float | None = None
        self._warned_unparseable_time = False

    # --- lifecycle -------------------------------------------------------------

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    # --- hotel time ------------------------------------------------------------

    @property
    def last_hotel_time(self) -> Any:
        """Raw `hotel_time` from the most recent response (format unconfirmed)."""
        return self._last_hotel_time

    @property
    def hotel_time_ratio(self) -> float | None:
        """Hotel seconds per real second, or None until it can be measured."""
        return self._time_ratio

    def _record_hotel_time(self, raw: Any) -> None:
        """Store the raw value; update the ratio when it parses (ISO-8601 or HH:MM[:SS])."""
        if raw is None:
            return
        self._last_hotel_time = raw
        parsed = self._parse_hotel_time(raw)
        if parsed is None:
            if not self._warned_unparseable_time:
                self._warned_unparseable_time = True
                logger.info("hotel_time %r is not a known format; skipping time-ratio measurement", raw)
            return
        now = time.monotonic()
        if self._anchor is None or parsed < self._anchor[0]:
            # First reading, or hotel time went backwards (a new hotel day): re-anchor.
            self._anchor = (parsed, now)
            self._time_ratio = None
            return
        anchor_hotel, anchor_real = self._anchor
        real_elapsed = now - anchor_real
        if real_elapsed < _MIN_RATIO_WINDOW_SECONDS:
            return
        ratio = (parsed - anchor_hotel).total_seconds() / real_elapsed
        first = self._time_ratio is None
        self._time_ratio = ratio
        logger.log(
            logging.INFO if first else logging.DEBUG,
            "hotel_time=%r hotel/real time ratio=%.2f",
            raw,
            ratio,
        )

    @staticmethod
    def _parse_hotel_time(raw: Any) -> datetime | None:
        """Parse an ISO-8601 datetime, or a bare ``HH:MM[:SS]`` (observed: ``'06:19'``).

        A bare time of day is placed on a fixed dummy date; only differences matter.
        """
        if not isinstance(raw, str):
            return None
        value = raw.strip()
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
        try:
            return datetime.combine(date(2000, 1, 1), dt_time.fromisoformat(value))
        except ValueError:
            return None

    # --- GET endpoints ---------------------------------------------------------

    async def get_status(self) -> StatusResponse:
        """`GET /status`."""
        return await self._get("status", StatusResponse)

    async def get_rooms(self) -> RoomsResponse:
        """`GET /rooms`."""
        return await self._get("rooms", RoomsResponse)

    async def get_bookings(self) -> BookingsResponse:
        """`GET /bookings` (refreshed hourly, may be stale). Fetches every page and merges them."""
        merged = await self._get("bookings", BookingsResponse)
        for page in range(2, (merged.pages or 1) + 1):
            extra = await self._get("bookings", BookingsResponse, params={"page": page})
            merged.bookings.extend(extra.bookings)
        return merged

    async def get_events(self, after: Identifier | None = None) -> EventsResponse:
        """`GET /events?after=N` (max 50 events). Omit `after` for the first call."""
        params = None if after is None else {"after": after}
        return await self._get("events", EventsResponse, params=params)

    # --- POST endpoints (never retried) ----------------------------------------

    async def assign(self, booking_id: Identifier, room: Identifier) -> ActionResponse:
        """`POST /assign`. The hotel does not validate, and may move a staying guest."""
        body = AssignRequest(booking_id=booking_id, room=room)
        return await self._post("assign", body, ActionResponse)

    async def clean(self, room: Identifier) -> ActionResponse:
        """`POST /clean`."""
        return await self._post("clean", CleanRequest(room=room), ActionResponse)

    async def repair(self, room: Identifier) -> ActionResponse:
        """`POST /repair`."""
        return await self._post("repair", RepairRequest(room=room), ActionResponse)

    async def reply(
        self, message_id: Identifier, text: str, topics: list[str], escalate: bool
    ) -> ActionResponse:
        """`POST /reply`. Raises `ValueError` (pydantic) if a topic is not allowed."""
        body = ReplyRequest(message_id=message_id, text=text, topics=topics, escalate=escalate)
        return await self._post("reply", body, ActionResponse)

    # --- request plumbing ------------------------------------------------------

    async def _get(
        self, path: str, model: type[_ResponseT], params: dict[str, Any] | None = None
    ) -> _ResponseT:
        attempt = 0
        while True:
            try:
                response = await self._send("GET", path, params=params)
                if not self._is_transient_status(response.status_code):
                    return self._parse(response, model)
                error: HotelApiError = self._status_error("GET", path, response)
                retry_after = self._retry_after_seconds(response)
            except HotelApiTransportError as exc:
                error, retry_after = exc, None
            if attempt >= self._max_retries:
                raise error
            delay = self._backoff_delay(attempt, retry_after)
            attempt += 1
            logger.warning(
                "GET /%s failed (%s); retry %d/%d in %.2fs",
                path,
                error,
                attempt,
                self._max_retries,
                delay,
            )
            await asyncio.sleep(delay)

    async def _post(self, path: str, body: BaseModel, model: type[_ResponseT]) -> _ResponseT:
        payload = body.model_dump(mode="json")
        response = await self._send("POST", path, json=payload)
        logger.info(
            "POST /%s %s -> HTTP %s %s",
            path, payload, response.status_code, response.text[:200].replace("\n", " "),
        )
        return self._parse(response, model)

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Take a rate-limit token and perform one HTTP attempt."""
        await self._limiter.acquire()
        logger.debug("%s /%s", method, path)
        try:
            return await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HotelApiTransportError(
                f"{method} /{path} failed: {type(exc).__name__}: {exc}"
            ) from exc

    def _parse(self, response: httpx.Response, model: type[_ResponseT]) -> _ResponseT:
        """Raise on non-2xx; otherwise validate the JSON body and track hotel_time."""
        method, path = response.request.method, response.request.url.path
        if not response.is_success:
            raise self._status_error(method, path, response)
        try:
            result = model.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise HotelApiResponseError(
                f"{method} {path}: unexpected response body ({exc})",
                status=response.status_code,
                body=response.text[:_MAX_ERROR_BODY_CHARS],
            ) from exc
        self._record_hotel_time(result.hotel_time)
        return result

    @staticmethod
    def _status_error(method: str, path: str, response: httpx.Response) -> HotelApiError:
        try:
            body: Any = response.json()
        except ValueError:
            body = response.text[:_MAX_ERROR_BODY_CHARS]
        error_cls = {409: NoHotelDayError, 410: HotelDayOverError}.get(
            response.status_code, HotelApiError
        )
        return error_cls(
            f"{method} {path} returned HTTP {response.status_code}",
            status=response.status_code,
            body=body,
        )

    @staticmethod
    def _is_transient_status(status: int) -> bool:
        return status == 429 or 500 <= status < 600

    def _backoff_delay(self, attempt: int, retry_after: float | None) -> float:
        """Exponential backoff with jitter; honours a numeric Retry-After (capped)."""
        delay = min(self._backoff_max, self._backoff_base * (2**attempt))
        delay *= random.uniform(0.5, 1.0)
        if retry_after is not None:
            delay = max(delay, min(retry_after, self._backoff_max))
        return delay

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        value = response.headers.get("Retry-After")
        try:
            return max(0.0, float(value)) if value is not None else None
        except ValueError:
            return None
