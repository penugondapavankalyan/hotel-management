"""High-level LLM facade: try the model, apply guardrails, fall back to rules on any LLMError."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Literal

import httpx

from hotel_agent.config import Settings
from hotel_agent.domain.validator import RoomPreferences
from hotel_agent.llm.client import OllamaClient
from hotel_agent.llm.errors import LLMError
from hotel_agent.llm.fallback import (
    classify_message_fallback,
    fallback_reply,
    interpret_comment_fallback,
)
from hotel_agent.llm.guardrails import (
    MANAGER_REVIEW_REPLY,
    coerce_bool,
    enforce_topics_and_escalation,
    preferences_from_dict,
    promises_money,
    sanitize_reply,
)
from hotel_agent.llm.notice import NoticePlan, parse_notice_fallback, plan_from_llm
from hotel_agent.llm.prompts import COMMENT_SYSTEM, MESSAGE_SYSTEM, NOTICE_SYSTEM, wrap_guest_text

logger = logging.getLogger("hotel_agent.llm")

# Value shipped in configurations.json until the user picks a model (plan open item 1).
PLACEHOLDER_MODEL = "CHANGE_ME_OLLAMA_MODEL"


@dataclass(frozen=True)
class MessageAnalysis:
    """Guardrailed analysis of a guest message, ready for `POST /reply`."""

    topics: list[str] = field(default_factory=list)
    escalate: bool = False
    broken_item: bool = False
    reply: str = MANAGER_REVIEW_REPLY
    source: Literal["llm", "fallback"] = "fallback"


class LLMService:
    """Comment interpretation and message analysis with guaranteed rule-based fallback.

    If ``settings.llm.model`` is still the placeholder, the LLM is never called: one
    warning is logged at construction and every call uses the fallback.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._day_end = settings.hotel_day.end.strftime("%H:%M")
        self._client: OllamaClient | None = None
        if settings.llm.model.strip() == PLACEHOLDER_MODEL:
            logger.warning(
                "LLM model is still the placeholder %s in configurations.json; "
                "using rule-based fallback only",
                PLACEHOLDER_MODEL,
            )
        else:
            self._client = OllamaClient(settings, transport=transport)

    @property
    def llm_enabled(self) -> bool:
        """False when the model is the placeholder (fallback only)."""
        return self._client is not None

    async def aclose(self) -> None:
        """Close the Ollama HTTP client, if any."""
        if self._client is not None:
            await self._client.aclose()

    async def interpret_comment(self, text: str) -> RoomPreferences:
        """Turn a booking comment into RoomPreferences (LLM first, keywords on failure)."""
        text = (text or "").strip()
        if not text:
            return RoomPreferences()
        fallback = interpret_comment_fallback(text)
        if self._client is not None:
            try:
                raw = await self._client.chat_json(
                    COMMENT_SYSTEM, wrap_guest_text(text), cache_key=("comment", text)
                )
                prefs = preferences_from_dict(raw)
                # Safety net: a wheelchair-type comment is step-free no matter how the model
                # phrased it, and step-free is never relaxed (unlike floor preferences).
                if fallback.step_free and not prefs.step_free:
                    prefs = replace(prefs, step_free=True)
                return prefs
            except LLMError as exc:
                logger.warning("LLM comment interpretation failed (%s); using fallback", exc)
        return fallback

    async def analyse_message(self, text: str) -> MessageAnalysis:
        """Classify a guest message and draft a safe reply (LLM first, rules on failure)."""
        text = (text or "").strip()
        if self._client is not None and text:
            try:
                raw = await self._client.chat_json(
                    MESSAGE_SYSTEM, wrap_guest_text(text), cache_key=("message", text)
                )
                return self._from_llm(raw, text)
            except LLMError as exc:
                logger.warning("LLM message analysis failed (%s); using fallback", exc)
        return self._from_fallback(text)

    async def parse_notice(self, text: str) -> NoticePlan | None:
        """Turn a notice into a room-hold plan, or None if it is not (or not clearly) a hold.

        The LLM extracts rooms, start time and duration; every field is validated in code. If
        the LLM fails or finds nothing, a strict regex parser gets one go. None means "take no
        action"; the caller logs it loudly.
        """
        text = (text or "").strip()
        if not text:
            return None
        if self._client is not None:
            try:
                raw = await self._client.chat_json(
                    NOTICE_SYSTEM, wrap_guest_text(text), cache_key=("notice", text)
                )
                plan = plan_from_llm(raw, self._day_end)
                if plan is not None:
                    return plan
            except LLMError as exc:
                logger.warning("LLM notice parsing failed (%s); using regex fallback", exc)
        return parse_notice_fallback(text, self._day_end)

    @staticmethod
    def _from_llm(raw: dict[str, Any], text: str) -> MessageAnalysis:
        if "topics" not in raw or "reply" not in raw:
            raise LLMError("LLM answer is missing topics or reply")
        topics, escalate = enforce_topics_and_escalation(raw.get("topics"), text)
        if not topics:
            topics, escalate, _ = classify_message_fallback(text)
        reply_in = raw.get("reply")
        if isinstance(reply_in, str) and promises_money(reply_in):
            safe = MANAGER_REVIEW_REPLY
        else:
            safe = fallback_reply(topics)
        return MessageAnalysis(
            topics=topics,
            escalate=escalate,
            broken_item=coerce_bool(raw.get("broken_item")),
            reply=sanitize_reply(reply_in, safe),
            source="llm",
        )

    @staticmethod
    def _from_fallback(text: str) -> MessageAnalysis:
        topics, escalate, broken_item = classify_message_fallback(text)
        return MessageAnalysis(
            topics=topics,
            escalate=escalate,
            broken_item=broken_item,
            reply=fallback_reply(topics),
            source="fallback",
        )
