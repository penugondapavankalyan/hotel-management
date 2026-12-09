"""Clock-time helpers shared by the services.

Hotel times seen so far are bare 24h ``HH:MM`` strings (``hotel_time``, event times) and,
for booking arrivals, 12h strings such as ``2:35pm``. Everything here works on seconds
since midnight; a hotel day never crosses midnight (06:00-22:00).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap]m)?$", re.IGNORECASE)


def parse_clock(value: Any) -> float | None:
    """Seconds since midnight for ``HH:MM[:SS]``, ``H:MMam/pm`` or an ISO-8601 datetime.

    Returns None for anything else (never guesses).
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = _CLOCK_RE.match(text)
    if match:
        hour, minute, second = int(match[1]), int(match[2]), int(match[3] or 0)
        meridiem = (match[4] or "").lower()
        if meridiem:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if meridiem == "pm" else 0)
        if hour > 23 or minute > 59 or second > 59:
            return None
        return float(hour * 3600 + minute * 60 + second)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return float(parsed.hour * 3600 + parsed.minute * 60 + parsed.second)


def format_clock(seconds: float) -> str:
    """``HH:MM`` for seconds since midnight (wraps at 24h)."""
    total = int(seconds) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}"
