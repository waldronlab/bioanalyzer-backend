"""Tests for app.utils.llm_response (LLM error-shaped reply detection)."""

import pytest

from app.utils.llm_response import is_llm_error_response, looks_like_llm_error_text


@pytest.mark.parametrize(
    "response",
    [
        {"text": "Error: litellm.APIConnectionError", "confidence": 0.0, "error": "x"},
        {"text": "Request timed out after 60 seconds", "error": "timeout"},
        # Error text even without the "error" key (e.g. an older cache entry).
        {"text": "Error: something failed"},
        {"text": ""},
        {"text": "   "},
        {},
        None,
        "not a dict",
    ],
)
def test_failures_are_detected(response):
    assert is_llm_error_response(response)


@pytest.mark.parametrize(
    "text",
    [
        "The study enrolled 40 patients with Crohn's disease.",
        # The word "error" inside real model output is not a failure.
        "Measurement error was low; samples were sequenced with 16S rRNA.",
        "SCORE: 8",
    ],
)
def test_real_model_output_is_not_a_failure(text):
    assert not is_llm_error_response({"text": text, "confidence": 0.7})
    assert not looks_like_llm_error_text(text)
