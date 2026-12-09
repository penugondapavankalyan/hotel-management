"""Errors raised by the LLM layer."""

from __future__ import annotations


class LLMError(Exception):
    """The LLM could not give a usable answer (timeout, HTTP error, invalid JSON).

    Callers catch this and fall back to the rule-based path.
    """
