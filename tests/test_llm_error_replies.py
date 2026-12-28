"""Provider failures that chat() returns as text must not count as answers."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("defusedxml")

from app.services.bugsigdb_analyzer.simple_analysis import (
    _extract_payload_with_retry,
    analyze_paper_simple,
)
from app.utils import llm_response

# Shape of a real litellm Gemini error: the text embeds a JSON object.
QUOTA_TEXT = (
    "Error: litellm.RateLimitError: GeminiException - "
    '{"error": {"code": 429, "message": "Quota exceeded"}}'
)
QUOTA = {"text": QUOTA_TEXT, "confidence": 0.0, "error": QUOTA_TEXT[7:]}
TIMEOUT = {"text": "Request timed out after 60.0 seconds", "error": "timeout"}
GOOD = {"text": '{"host_species_raw": "human", "condition_raw": "IBD"}'}


def _extract(*replies):
    qa = MagicMock()
    qa.chat = AsyncMock(side_effect=list(replies))
    with patch("app.services.bugsigdb_analyzer.get_unified_qa", return_value=qa):
        payload = asyncio.run(
            _extract_payload_with_retry(
                context_text="ctx", title="t", journal="j", year=2020, pmid="1"
            )
        )
    return payload, qa.chat.await_count


def test_error_with_embedded_json_is_retried():
    payload, calls = _extract(QUOTA, GOOD)
    assert payload["host_species_raw"] == "human"
    assert calls == 2


@pytest.mark.parametrize(
    "reply", [QUOTA, {"text": QUOTA_TEXT}, {"text": f"[{QUOTA_TEXT}]"}]
)
def test_repeated_error_is_no_answer(reply):
    assert _extract(reply, reply) == ({}, 2)


@pytest.mark.parametrize(
    "reply", [TIMEOUT, {"text": "[Error: Request timed out after 60 seconds]"}]
)
def test_provider_timeout_is_not_retried(reply):
    assert _extract(reply, GOOD) == ({}, 1)
    assert llm_response.is_llm_timeout_response(reply)


def test_an_answer_is_not_an_error():
    assert _extract(GOOD) == ({**json.loads(GOOD["text"]), "_source": "llm"}, 1)


def test_quota_error_uses_the_heuristic_and_is_not_cached(monkeypatch):
    monkeypatch.setenv("CONDITION_LLM_DISAMBIGUATION", "0")
    qa = MagicMock()
    qa.chat = AsyncMock(return_value=QUOTA)
    cache = MagicMock()
    cache.get_analysis_result.return_value = None
    cache.is_cache_valid.return_value = False
    retriever = MagicMock()
    retriever.get_texts_for_analysis_async = AsyncMock(
        return_value={
            "title": "A Test Paper",
            "abstract": "Fecal samples of 30 patients, 16S rRNA sequencing.",
            "full_text": "",
            "publication_date": "2023-05-01",
            "journal": "Test Journal",
            "authors": [],
        }
    )
    pkg = "app.services.bugsigdb_analyzer"
    with (
        patch(f"{pkg}.get_unified_qa", return_value=qa),
        patch(f"{pkg}.get_cache_manager", return_value=cache),
        patch(f"{pkg}.get_pubmed_retriever", return_value=retriever),
        patch(f"{pkg}.is_in_bugsigdb", return_value=False),
    ):
        result = asyncio.run(analyze_paper_simple("12345678"))
    assert result["extraction_source"] == "heuristic"
    cache.store_analysis_result.assert_not_called()
