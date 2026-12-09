"""Async token-bucket rate limiter shared by every hotel API call."""

from __future__ import annotations

import asyncio
import time


class TokenBucketRateLimiter:
    """Token bucket that is safe for many concurrent coroutines.

    Tokens refill continuously at `rate_per_second` up to `capacity`. `acquire()`
    waits until a token is available. A single lock serialises callers (FIFO), so
    concurrent callers can never over-spend the bucket.

    `capacity` defaults to 1 so requests are evenly spaced (at most `rate` in any
    one-second window). A larger capacity allows bursts, which can exceed the
    hotel's per-second limit in a sliding window, so only raise it deliberately.
    """

    def __init__(self, rate_per_second: float, capacity: int = 1) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be > 0")
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._rate = float(rate_per_second)
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until one token is available, then consume it."""
        async with self._lock:
            while True:
                self._refill()
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                await asyncio.sleep((1.0 - self._tokens) / self._rate)

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now
