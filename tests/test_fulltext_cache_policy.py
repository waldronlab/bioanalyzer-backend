"""Abstract-only results caused by a failed full-text fetch are not treated
like complete results (app/services/bugsigdb_analyzer/cache_policy.py).

Before: a PMC timeout returned "" for the full text - the same as "this paper
isn't in PMC" - and the abstract-only analysis was cached like any other,
replacing a good full-text row.

The cache tests use a real SQLite CacheManager in tmp_path; only PubMed and
the LLM are faked.
"""

import asyncio
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("defusedxml")

from app.services import data_retrieval
from app.services.bugsigdb_analyzer import cache_policy
from app.services.bugsigdb_analyzer.rag_analysis import analyze_paper_with_rag
from app.services.bugsigdb_analyzer.simple_analysis import analyze_paper_simple
from app.services.cache_manager import CacheManager
from app.services.data_retrieval import (
    FULLTEXT_DISABLED,
    FULLTEXT_FAILED,
    FULLTEXT_NOT_AVAILABLE,
    FULLTEXT_RETRIEVED,
    AnalysisTexts,
    PubMedRetriever,
)
from app.utils import run_failures

PMID = "12345678"


# --------------------------------------------------------------------------- #
# Retrieval reports why the full text is missing
# --------------------------------------------------------------------------- #


@pytest.fixture
def retriever(monkeypatch):
    r = PubMedRetriever.__new__(PubMedRetriever)  # no NCBI connectivity check
    monkeypatch.setattr(
        r,
        "get_paper_metadata_async",
        AsyncMock(return_value={"title": "T", "abstract": "A"}),
    )
    monkeypatch.setattr(data_retrieval, "USE_FULLTEXT", True)
    return r


def _texts(r):
    return asyncio.run(r.get_texts_for_analysis_async(PMID))


def test_retrieved_full_text(retriever, monkeypatch):
    monkeypatch.setattr(retriever, "_get_pmc_id_from_pmid", lambda pmid: "PMC1")
    monkeypatch.setattr(retriever, "_get_pmc_fulltext_by_id", lambda pmc: "BODY")
    texts = _texts(retriever)
    assert texts["full_text"] == "BODY"
    assert texts.full_text_status == FULLTEXT_RETRIEVED


def test_paper_not_in_pmc_is_complete(retriever, monkeypatch):
    # elink answered, with no PMC link: a real "no full text", not a failure.
    monkeypatch.setattr(
        retriever, "_make_request", lambda *a, **k: "<eLinkResult></eLinkResult>"
    )
    texts = _texts(retriever)
    assert texts["full_text"] == ""
    assert texts.full_text_status == FULLTEXT_NOT_AVAILABLE


def test_ncbi_failure_during_pmc_lookup_is_a_failure(retriever, monkeypatch):
    # _make_request returns None after its retries are exhausted; this used to
    # look exactly like "not in PMC".
    monkeypatch.setattr(retriever, "_make_request", lambda *a, **k: None)
    texts = _texts(retriever)
    assert texts["full_text"] == ""
    assert texts.full_text_status == FULLTEXT_FAILED
    assert texts.full_text_error == "network_error"


def test_pmc_efetch_failure_is_a_failure(retriever, monkeypatch):
    monkeypatch.setattr(retriever, "_get_pmc_id_from_pmid", lambda pmid: "PMC1")
    monkeypatch.setattr(retriever, "_make_request", lambda *a, **k: None)
    texts = _texts(retriever)
    assert texts.full_text_status == FULLTEXT_FAILED


def test_full_text_timeout_is_a_failure(retriever, monkeypatch):
    async def slow(pmid):
        await asyncio.sleep(5)
        return "too late"

    monkeypatch.setattr(retriever, "get_pmc_fulltext_async", slow)
    monkeypatch.setattr(data_retrieval, "FULLTEXT_FETCH_TIMEOUT", 0.01)
    texts = _texts(retriever)
    assert texts["full_text"] == ""
    assert texts.full_text_status == FULLTEXT_FAILED
    assert texts.full_text_error == "timeout"


def test_full_text_disabled(retriever, monkeypatch):
    monkeypatch.setattr(data_retrieval, "USE_FULLTEXT", False)
    assert _texts(retriever).full_text_status == FULLTEXT_DISABLED


def test_returned_dict_contents_are_unchanged(retriever, monkeypatch):
    """The status rides on attributes: the dict itself has the same keys."""
    monkeypatch.setattr(retriever, "_make_request", lambda *a, **k: None)
    texts = _texts(retriever)
    assert isinstance(texts, dict) and isinstance(texts, AnalysisTexts)
    assert set(texts) == {
        "title",
        "abstract",
        "full_text",
        "journal",
        "authors",
        "publication_date",
        "mesh_terms",
        "keywords",
    }


# --------------------------------------------------------------------------- #
# Caching: a real CacheManager, faked PubMed and LLM
# --------------------------------------------------------------------------- #

GOOD = '{"host_species_raw": "human", "condition_raw": "IBD"}'


@pytest.fixture(autouse=True)
def _no_disambiguation(monkeypatch):
    monkeypatch.setenv("CONDITION_LLM_DISAMBIGUATION", "0")
    # A failed OLS lookup makes a result incomplete as well; not the subject here.
    monkeypatch.setattr(run_failures, "note", lambda service: None)


@pytest.fixture
def cache(tmp_path):
    return CacheManager(
        cache_dir=str(tmp_path), db_path=str(tmp_path / "analysis_cache.db")
    )


def _age_row(cache, hours):
    """Make the stored rows for PMID look *hours* old."""
    when = (datetime.now() - timedelta(hours=hours)).isoformat()
    with sqlite3.connect(cache.db_path) as conn:
        for table in ("analysis_cache", "analysis_results"):
            conn.execute(
                f"UPDATE {table} SET timestamp = ? WHERE pmid = ?", (when, PMID)
            )


def _row(cache, pipeline="v1"):
    """The one stored result for PMID made by *pipeline*."""
    with sqlite3.connect(cache.db_path) as conn:
        [(fingerprint,)] = conn.execute(
            "SELECT fingerprint FROM analysis_results WHERE pmid = ? AND pipeline = ?",
            (PMID, pipeline),
        ).fetchall()
    return cache.get_analysis_result(PMID, fingerprint=fingerprint)


def _retriever_double(status, full_text=""):
    texts = AnalysisTexts(
        {
            "title": "A Test Paper",
            "abstract": "Abstract about 30 human patients.",
            "full_text": full_text,
            "publication_date": "2023-05-01",
            "journal": "Test Journal",
            "authors": ["A. Author"],
        }
    )
    texts.full_text_status = status
    texts.full_text_error = "timeout" if status == FULLTEXT_FAILED else ""
    r = MagicMock()
    r.get_texts_for_analysis_async = AsyncMock(return_value=texts)
    return r


def _qa():
    qa = MagicMock()
    qa.chat = AsyncMock(return_value={"text": GOOD})
    return qa


async def _analyze(cache, retriever, *, refresh=False, rag=False):
    with (
        patch("app.services.bugsigdb_analyzer.get_cache_manager", return_value=cache),
        patch(
            "app.services.bugsigdb_analyzer.get_pubmed_retriever",
            return_value=retriever,
        ),
        patch("app.services.bugsigdb_analyzer.get_unified_qa", return_value=_qa()),
        patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False),
    ):
        if rag:
            return await analyze_paper_with_rag(PMID, use_rag=False)
        return await analyze_paper_simple(PMID, force_refresh=refresh)


def _status(cache, pipeline="v1"):
    return _row(cache, pipeline)["metadata"].get("full_text_status")


@pytest.mark.asyncio
async def test_incomplete_result_is_cached_with_its_reason(cache):
    retriever = _retriever_double(FULLTEXT_FAILED)
    result = await _analyze(cache, retriever)
    row = _row(cache)
    assert row["metadata"]["full_text_status"] == FULLTEXT_FAILED
    assert row["metadata"]["full_text_error"] == "timeout"
    # The API result itself has no new keys.
    assert "full_text_status" not in result
    assert row["analysis_data"] == result


@pytest.mark.asyncio
async def test_incomplete_result_is_reused_only_for_the_short_ttl(cache):
    await _analyze(cache, _retriever_double(FULLTEXT_FAILED))
    retriever = _retriever_double(FULLTEXT_FAILED)

    _age_row(cache, 0.5)  # within INCOMPLETE_CACHE_VALIDITY_HOURS (1 h)
    await _analyze(cache, retriever)
    retriever.get_texts_for_analysis_async.assert_not_called()

    _age_row(cache, 2)  # past it, though inside the normal 24 h
    await _analyze(cache, retriever)
    retriever.get_texts_for_analysis_async.assert_called_once()


@pytest.mark.asyncio
async def test_later_full_text_replaces_incomplete_result(cache):
    await _analyze(cache, _retriever_double(FULLTEXT_FAILED))
    _age_row(cache, 2)

    full = _retriever_double(FULLTEXT_RETRIEVED, full_text="METHODS: 30 humans.")
    await _analyze(cache, full)
    full.get_texts_for_analysis_async.assert_called_once()
    assert _status(cache) == FULLTEXT_RETRIEVED

    # Now complete: served from then on without refetching.
    again = _retriever_double(FULLTEXT_RETRIEVED)
    _age_row(cache, 24 * 365)
    await _analyze(cache, again)
    again.get_texts_for_analysis_async.assert_not_called()


@pytest.mark.asyncio
async def test_incomplete_result_does_not_replace_complete_row(cache):
    await _analyze(cache, _retriever_double(FULLTEXT_RETRIEVED, full_text="BODY"))
    # refresh=true during a PMC outage:
    result = await _analyze(cache, _retriever_double(FULLTEXT_FAILED), refresh=True)
    assert result is not None
    assert _status(cache) == FULLTEXT_RETRIEVED


@pytest.mark.asyncio
async def test_v2_incomplete_result_does_not_replace_complete_row(cache):
    await _analyze(cache, _retriever_double(FULLTEXT_RETRIEVED, full_text="BODY"))
    await _analyze(cache, _retriever_double(FULLTEXT_FAILED), rag=True)
    assert _status(cache) == FULLTEXT_RETRIEVED
    assert _status(cache, "v2") == FULLTEXT_FAILED


@pytest.mark.asyncio
async def test_incomplete_result_does_not_replace_an_old_complete_row(cache):
    """Finished results don't expire, so their age makes no difference."""
    await _analyze(cache, _retriever_double(FULLTEXT_RETRIEVED, full_text="BODY"))
    _age_row(cache, 48)
    await _analyze(cache, _retriever_double(FULLTEXT_FAILED), refresh=True)
    assert _status(cache) == FULLTEXT_RETRIEVED


@pytest.mark.asyncio
async def test_incomplete_row_is_the_fallback_when_recompute_finds_nothing(cache):
    first = await _analyze(cache, _retriever_double(FULLTEXT_FAILED))
    _age_row(cache, 2)
    empty = MagicMock()
    empty.get_texts_for_analysis_async = AsyncMock(return_value={})
    assert await _analyze(cache, empty) == first


@pytest.mark.parametrize(
    "status", [FULLTEXT_NOT_AVAILABLE, FULLTEXT_DISABLED, FULLTEXT_RETRIEVED]
)
@pytest.mark.asyncio
async def test_complete_results_do_not_expire(cache, status):
    await _analyze(cache, _retriever_double(status))
    _age_row(cache, 24 * 365)
    again = _retriever_double(status)
    await _analyze(cache, again)
    again.get_texts_for_analysis_async.assert_not_called()


def test_plain_dict_texts_count_as_complete():
    """Mocked or older retrievers return a plain dict: no status, complete."""
    assert cache_policy.coverage_metadata({"full_text_status": "failed"}) == {
        "full_text_status": "",
        "full_text_error": "",
    }
