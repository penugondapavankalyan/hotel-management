"""Pure guardrail functions applied to everything the LLM returns (and to guest text).

Nothing here does I/O. Rules (from the hotel brief):
* only the eight allowed topics survive;
* ``escalate`` is True exactly when the guest wants money back or someone could get hurt
  (topics ``refund`` / ``safety``, or the text says so), otherwise False;
* a reply that promises money is replaced by a safe template (only a manager can agree);
* an empty or over-long reply is replaced by a template.
"""

from __future__ import annotations

import re
from typing import Any

from hotel_agent.domain.rooms import is_valid_room
from hotel_agent.domain.validator import RoomPreferences
from hotel_agent.llm.prompts import TOPICS

ALLOWED_TOPICS: frozenset[str] = frozenset(TOPICS)
ESCALATING_TOPICS: frozenset[str] = frozenset({"refund", "safety"})
MAX_REPLY_CHARS = 400

# Safe reply used whenever the original text cannot be trusted. It never mentions money.
MANAGER_REVIEW_REPLY = (
    "Thank you for letting us know. A manager will review your message "
    "and get back to you as soon as possible."
)

_MONEY_RE = re.compile(
    r"refund|reimburs|compensat|money\s*back|credit|voucher|repay|pay\s*you\s*back",
    re.IGNORECASE,
)
_PROMISE_RE = re.compile(
    r"\bwill\b|\bwe'?ll\b|\bi'?ll\b|\bwould\b|\bshall\b|guarantee|granted|approved|promise|"
    r"entitled|\bwe\s+(?:are\s+)?(?:issu|giv|offer|send|process)\w*|\bcan\s+offer\b",
    re.IGNORECASE,
)
# Guest text that signals money-back / injury risk (used to force escalation).
_MONEY_BACK_TEXT_RE = re.compile(
    r"refund|money\s*back|reimburs|compensat|get\s+my\s+money|pay\s*me\s*back|charge\s*back",
    re.IGNORECASE,
)
_INJURY_TEXT_RE = re.compile(
    r"injur|\bhurt\b|bleed|blood|\bfire\b|smoke|gas\s+leak|smell\w*\s+(?:of\s+)?gas|"
    r"\bsparks?\b|electric\w*\s+shock|\bburn(?:t|ed|s|ing)?\b|\bfell\b|\bfall(?:en|ing)?\b|"
    r"broken\s+glass|\bunsafe\b|dangerous|\bflood\w*|ambulance|\bdoctor\b|allergic|"
    r"can'?t\s+breathe|\bchoking\b|\bfaint\w*",
    re.IGNORECASE,
)


def sanitize_topics(raw: Any) -> list[str]:
    """Keep only allowed topics (lower-cased, de-duplicated, in the order given)."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        topic = item.strip().lower()
        if topic in ALLOWED_TOPICS and topic not in out:
            out.append(topic)
    return out


def indicates_money_back(text: str) -> bool:
    """True if the guest text asks for money back."""
    return bool(_MONEY_BACK_TEXT_RE.search(text or ""))


def indicates_injury_risk(text: str) -> bool:
    """True if the guest text suggests someone could get hurt."""
    return bool(_INJURY_TEXT_RE.search(text or ""))


def enforce_topics_and_escalation(raw_topics: Any, text: str = "") -> tuple[list[str], bool]:
    """Return (topics, escalate) after guardrails.

    Text that asks for money back adds ``refund``; text that suggests injury risk adds
    ``safety``. ``escalate`` is True iff the final topics include refund or safety.
    """
    topics = sanitize_topics(raw_topics)
    if indicates_money_back(text) and "refund" not in topics:
        topics.append("refund")
    if indicates_injury_risk(text) and "safety" not in topics:
        topics.append("safety")
    escalate = any(topic in ESCALATING_TOPICS for topic in topics)
    return topics, escalate


def promises_money(reply: str) -> bool:
    """True if the reply mentions money/refund/compensation together with promise language."""
    return bool(_MONEY_RE.search(reply) and _PROMISE_RE.search(reply))


def sanitize_reply(reply: Any, safe_reply: str = MANAGER_REVIEW_REPLY) -> str:
    """Return the reply if it is acceptable, otherwise ``safe_reply``.

    Replaced when: not a string, empty, longer than MAX_REPLY_CHARS, or promising money.
    """
    if not isinstance(reply, str):
        return safe_reply
    text = " ".join(reply.split())
    if not text or len(text) > MAX_REPLY_CHARS or promises_money(text):
        return safe_reply
    return text


def coerce_bool(value: Any) -> bool:
    """True only for a real True or the string 'true'."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() == "true"


_ROOM_TYPES = ("single", "double", "family")


def _clean_floors(raw: Any) -> list[int] | None:
    if not isinstance(raw, (list, tuple, set)):
        return None
    floors = sorted({f for f in raw if isinstance(f, int) and not isinstance(f, bool) and 1 <= f <= 4})
    return floors or None


def _clean_floor(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and 1 <= raw <= 4:
        return raw
    return None


def _clean_rooms(raw: Any) -> list[str] | None:
    if not isinstance(raw, (list, tuple, set)):
        return None
    rooms = sorted({str(r).strip() for r in raw if isinstance(r, (str, int)) and is_valid_room(r)})
    return rooms or None


def preferences_from_dict(raw: Any) -> RoomPreferences:
    """Build a RoomPreferences from untrusted LLM output, dropping anything invalid.

    Floors must be 1-4, rooms must exist, ``quiet`` must be a real bool. Contradictory
    floor bounds (min > max) are dropped.
    """
    if not isinstance(raw, dict):
        return RoomPreferences()
    min_floor = _clean_floor(raw.get("min_floor"))
    max_floor = _clean_floor(raw.get("max_floor"))
    if min_floor is not None and max_floor is not None and min_floor > max_floor:
        min_floor = max_floor = None
    quiet = raw.get("quiet")
    min_room_type = raw.get("min_room_type")
    if not isinstance(min_room_type, str) or min_room_type.strip().lower() not in _ROOM_TYPES:
        min_room_type = None
    else:
        min_room_type = min_room_type.strip().lower()
    step_free = raw.get("step_free")
    return RoomPreferences(
        floors_allowed=_clean_floors(raw.get("floors_allowed")),
        floors_avoided=_clean_floors(raw.get("floors_avoided")),
        min_floor=min_floor,
        max_floor=max_floor,
        preferred_rooms=_clean_rooms(raw.get("preferred_rooms")),
        avoid_rooms=_clean_rooms(raw.get("avoid_rooms")),
        quiet=quiet if isinstance(quiet, bool) else None,
        min_room_type=min_room_type,
        step_free=True if step_free is True else None,
    )
