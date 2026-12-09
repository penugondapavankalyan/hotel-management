"""Minimal async client for Ollama's `/api/chat` endpoint (non-streaming, JSON output)."""

from __future__ import annotations

import copy
import json
import logging
import re
from collections import OrderedDict
from typing import Any

import httpx

from hotel_agent.config import Settings
from hotel_agent.llm.errors import LLMError

logger = logging.getLogger("hotel_agent.llm")

DEFAULT_CACHE_SIZE = 256
# Some models (observed: gemma4:cloud) wrap the JSON in a ```json ... ``` fence even with format=json.
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*(.*?)\s*```$", re.DOTALL)


def _parse_json_object(content: str) -> Any:
    """json.loads that also accepts a markdown-fenced answer or text around one {...} object."""
    text = content.strip()
    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


class OllamaClient:
    """Sends one chat request per call and returns the parsed JSON object.

    Request: ``POST {base}/api/chat`` with ``stream=false``, ``format="json"``,
    ``options.num_predict`` = max tokens and ``options.temperature`` = 0.
    Response: ``{"message": {"content": "<json text>"}, ...}``.

    Successful answers are kept in a bounded LRU cache keyed by the caller's
    key (kind + guest text). Failures are never cached and never retried;
    the caller falls back to rules instead.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        cache_size: int = DEFAULT_CACHE_SIZE,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = settings.llm.model
        self._max_tokens = settings.llm.max_tokens
        # The key is only placed in the header; it is never logged.
        self._http = httpx.AsyncClient(
            base_url=settings.secrets.ollama_base_url + "/",
            headers={
                "Authorization": f"Bearer {settings.secrets.ollama_api_key.get_secret_value()}",
                "Accept": "application/json",
            },
            timeout=settings.llm.timeout_seconds,
            transport=transport,
        )
        self._cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._cache_size = max(1, cache_size)

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._http.aclose()

    async def chat_json(self, system: str, user: str, *, cache_key: tuple[str, str]) -> dict[str, Any]:
        """Return the model's JSON object answer, from cache when possible.

        Raises LLMError on timeout, network/HTTP error, or a non-object/invalid JSON answer.
        """
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            logger.debug("LLM cache hit (%s)", cache_key[0])
            return copy.deepcopy(cached)

        payload = {
            "model": self._model,
            "stream": False,
            "format": "json",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "options": {"temperature": 0, "num_predict": self._max_tokens},
        }
        try:
            response = await self._http.post("api/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise LLMError("Ollama request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise LLMError(f"Ollama returned HTTP {response.status_code}")

        try:
            content = response.json()["message"]["content"]
            result = _parse_json_object(content)
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMError("Ollama answer was not valid JSON") from exc
        if not isinstance(result, dict):
            raise LLMError("Ollama answer was not a JSON object")

        self._cache[cache_key] = copy.deepcopy(result)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return result
