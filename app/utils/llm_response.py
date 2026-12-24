"""Recognise the error-shaped replies LLMProviderManager.chat() returns.

LLMProviderManager.chat() never raises on a provider error or timeout. It
returns a normal-looking response dict instead::

    {"text": "Error: <masked provider error>", "confidence": 0.0, "error": ...}
    {"text": "Request timed out after 60 seconds", "confidence": 0.0,
     "error": "timeout"}

Callers that only wrap the call in ``try/except`` therefore never see the
failure and treat the error message as model output. These helpers let them
check explicitly. The extraction path is unaffected: it parses JSON, and the
error text never parses.
"""

from __future__ import annotations

import re
from typing import Any

# The exact text prefixes LLMProviderManager.chat() puts in "text" on failure.
_ERROR_TEXT_RE = re.compile(r"^\s*(Error: |Request timed out after \d)")


def looks_like_llm_error_text(text: Any) -> bool:
    """True if ``text`` is the error text LLMProviderManager.chat() emits."""
    return isinstance(text, str) and bool(_ERROR_TEXT_RE.match(text))


def is_llm_error_response(response: Any) -> bool:
    """True if a chat() response is a failure rather than model output.

    A failure is a non-dict, a dict with a truthy ``"error"`` key, a missing or
    blank ``"text"``, or text in the error format above.
    """
    if not isinstance(response, dict):
        return True
    if response.get("error"):
        return True
    text = response.get("text")
    if not isinstance(text, str) or not text.strip():
        return True
    return looks_like_llm_error_text(text)
