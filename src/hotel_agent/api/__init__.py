"""Hotel API client: gateway, rate limiter, schemas, and errors."""

from hotel_agent.api.client import HotelApiClient
from hotel_agent.api.errors import (
    HotelApiError,
    HotelDayOverError,
    HotelApiResponseError,
    HotelApiTransportError,
    NoHotelDayError,
)
from hotel_agent.api.rate_limiter import TokenBucketRateLimiter

__all__ = [
    "HotelApiClient",
    "HotelApiError",
    "HotelDayOverError",
    "HotelApiResponseError",
    "NoHotelDayError",
    "HotelApiTransportError",
    "TokenBucketRateLimiter",
]
