"""Rule-based fallback: keyword classifier, fixed reply templates, keyword room preferences.

Used when the LLM is unavailable, not configured, or returns something unusable.
Templates never mention money, refunds or compensation as something we grant.
"""

from __future__ import annotations

import re

from hotel_agent.domain.validator import RoomPreferences
from hotel_agent.llm.guardrails import enforce_topics_and_escalation

_BROKEN = (
    r"broken|not\s+working|n'?t\s+work|stopped\s+working|out\s+of\s+order|faulty|cracked|"
    r"jammed|\bstuck\b|leak|drip|clogged|blocked|flicker|no\s+(?:hot\s+)?water|no\s+power|"
    r"won'?t\s+(?:turn|close|open|lock|flush)|burning\s+smell|smells?\s+(?:of\s+)?(?:burn|smoke|gas)|sparks?|smoke|short[\s-]?circuit"
)

# Topic -> regex of guest wording. A message may match several topics.
_TOPIC_PATTERNS: dict[str, re.Pattern[str]] = {
    topic: re.compile(pattern, re.IGNORECASE)
    for topic, pattern in {
        "room_problem": (
            _BROKEN + r"|dirty|filthy|stain|smell|stink|too\s+(?:hot|cold)|cockroach|bed\s*bugs?|"
            r"\bac\b|air\s*con|heating|wi-?fi|\btv\b|shower|toilet|\btap\b|\blamp\b|\bkey\s*card"
        ),
        "noise": (
            r"\bnois(?:e|y)\b|\bloud\b|\bmusic\b|\bparty\b|\bshouting\b|\bscream|"
            r"\bconstruction\b|\bdrilling\b|can'?t\s+sleep"
        ),
        "late_arrival": (
            r"arriv\w*\s+late|late\s+arriv|\blate\s+(?:check-?\s?in|tonight|evening)|"
            r"after\s+midnight|running\s+late|delayed\s+flight"
        ),
        "early_checkin": (
            r"early\s+(?:check-?\s?in|arriv)|check-?\s?in\s+early|arrive\s+early|"
            r"before\s+(?:noon|\d{1,2}\s*(?:am|pm))"
        ),
        "refund": r"refund|money\s*back|reimburs|compensat|get\s+my\s+money|pay\s*me\s*back|charge\s*back",
        "lost_property": (
            r"\blost\b|left\s+(?:behind|my|in)|misplaced|"
            r"missing\s+(?:my|wallet|phone|bag|passport|keys?)|forgot\w*\s+(?:my|in)"
        ),
        "safety": (
            r"injur|\bhurt\b|bleed|blood|\bfire\b|smoke|gas\s+leak|smell\w*\s+(?:of\s+)?gas|\bsparks?\b|"
            r"electric\w*\s+shock|\bburn(?:t|ed|s|ing)?\b|\bfell\b|\bfall(?:en|ing)?\b|broken\s+glass|"
            r"\bunsafe\b|dangerous|\bflood\w*|ambulance|\bdoctor\b|allergic|can'?t\s+breathe|"
            r"\bchoking\b|\bfaint\w*|intruder|\bthreat"
        ),
        "question": (
            r"\?|\b(?:how|what|where|when|which|who)\b|\bwondering\b|"
            r"\bplease\s+(?:tell|let\s+me\s+know)\b"
        ),
    }.items()
}

_BROKEN_ITEM_RE = re.compile(_BROKEN, re.IGNORECASE)

# Reply order when several topics apply: most urgent first.
_TOPIC_PRIORITY: tuple[str, ...] = (
    "safety",
    "refund",
    "room_problem",
    "noise",
    "lost_property",
    "late_arrival",
    "early_checkin",
    "question",
)

REPLY_TEMPLATES: dict[str, str] = {
    "safety": "Your safety matters. Please keep away from any danger; we are sending a member of staff right away.",
    "refund": "A manager will review your request and contact you directly.",
    "room_problem": "Sorry about the problem in your room. We are sending someone to look at it.",
    "noise": "Sorry about the noise. We will ask our team to look into it right away.",
    "lost_property": "Sorry to hear that. Our team will search for your item and let you know what we find.",
    "late_arrival": "Thank you for telling us. Your room will be ready whenever you arrive.",
    "early_checkin": "Thank you for asking. We will do our best to have your room ready early.",
    "question": "Thank you for your message. A member of our team will get back to you shortly.",
}
_MAX_TEMPLATES_IN_REPLY = 2


def classify_message_fallback(text: str) -> tuple[list[str], bool, bool]:
    """Return (topics, escalate, broken_item) using keywords only.

    Falls back to ``["question"]`` when nothing matches so every message has a topic.
    """
    text = text or ""
    matched = [topic for topic, rx in _TOPIC_PATTERNS.items() if rx.search(text)]
    broken_item = bool(_BROKEN_ITEM_RE.search(text))
    if broken_item and "room_problem" not in matched:
        matched.append("room_problem")
    topics, escalate = enforce_topics_and_escalation(matched, text)
    if not topics:
        topics = ["question"]
    return topics, escalate, broken_item


def fallback_reply(topics: list[str]) -> str:
    """Build a reply from fixed templates for the given topics (most urgent first, max two)."""
    ordered = [t for t in _TOPIC_PRIORITY if t in topics] or ["question"]
    return " ".join(REPLY_TEMPLATES[t] for t in ordered[:_MAX_TEMPLATES_IN_REPLY])


_QUIET_RE = re.compile(
    r"\bquiet\b|\bpeaceful\b|light\s+sleeper|away\s+from\s+(?:the\s+)?(?:street|road|lift|elevator|noise)",
    re.IGNORECASE,
)
_GROUND_RE = re.compile(
    r"ground\s+floor|first\s+floor|\blow(?:est)?\s+floor|\bfloor\s*1\b|\b1st\s+floor", re.IGNORECASE
)
_HIGH_RE = re.compile(
    r"high(?:er|est)?\s+floor|top\s+floor|upper\s+floor|\bfloor\s*[34]\b|\b[34](?:rd|th)\s+floor",
    re.IGNORECASE,
)
_LOW_RE = re.compile(
    r"low(?:er)?\s+floor|not\s+too\s+high|\bfloor\s*2\b|\b2nd\s+floor", re.IGNORECASE
)


_STEP_FREE_RE = re.compile(
    r"wheelchair|wheel\s+chair|walking\s+(?:frame|aid|stick)|mobility|"
    r"(?:cannot|can't|can not|unable to)\s+(?:use\s+|climb\s+)?(?:the\s+)?stairs|no\s+stairs|step[\s-]?free",
    re.IGNORECASE,
)
_BIGGER_RE = re.compile(
    r"bigger\s+(?:bed|room)|larger\s+(?:bed|room)|(?:extra|another)\s+(?:guest|person|bed)|"
    r"(?:is|are)\s+joining\s+(?:me|us)",
    re.IGNORECASE,
)
# Two or more extra people: "two friends", "my wife and two kids", "3 more people", "the whole family".
_MANY_RE = re.compile(
    r"\b(?:two|three|four|five|six|2|3|4|5|6)\s+(?:more\s+|extra\s+|other\s+)?"
    r"(?:friends?|people|persons?|guests?|kids?|children|relatives?|cousins?|sisters?|brothers?)\b|"
    r"\bwhole\s+family\b|\bfamily\s+of\s+(?:three|four|five|six|3|4|5|6)\b",
    re.IGNORECASE,
)


def interpret_comment_fallback(text: str) -> RoomPreferences:
    """Keyword-based RoomPreferences from a booking comment.

    Produces ``quiet``, ``min_floor``, ``max_floor``, ``step_free`` and ``min_room_type``.
    Anything else (e.g. "near the lift") is ignored.
    """
    text = text or ""
    step_free = True if _STEP_FREE_RE.search(text) else None
    # Option 3: one extra person -> double; two or more extra people -> family.
    if _MANY_RE.search(text):
        min_room_type = "family"
    elif _BIGGER_RE.search(text):
        min_room_type = "double"
    else:
        min_room_type = None
    quiet = True if _QUIET_RE.search(text) else None
    min_floor: int | None = None
    max_floor: int | None = None
    if _GROUND_RE.search(text):
        min_floor, max_floor = 1, 1
    elif _HIGH_RE.search(text):
        min_floor = 3
    elif _LOW_RE.search(text):
        max_floor = 2
    return RoomPreferences(
        quiet=quiet,
        min_floor=min_floor,
        max_floor=max_floor,
        step_free=step_free,
        min_room_type=min_room_type,
    )
