"""PubMed publication types on the v1/v2 results (publication_types, is_review).

Reviews and meta-analyses can describe differential abundance reported by
other studies, so they trip the signature flag; is_review lets a caller
drop them without changing what has_differential_abundance means.
"""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

pytest.importorskip("defusedxml")

from app.api.models.api_models import PaperAnalysisResult
from app.services.bugsigdb_analyzer.rag_analysis import analyze_paper_with_rag
from app.services.bugsigdb_analyzer.simple_analysis import analyze_paper_simple
from app.services.data_retrieval import (
    REVIEW_PUBLICATION_TYPES,
    PubMedRetriever,
    is_review_publication,
)


def _pubmed_xml(*pub_types: str) -> bytes:
    types = "".join(
        f"<PublicationType UI='D0'>{t}</PublicationType>" for t in pub_types
    )
    return f"""<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle><MedlineCitation>
  <PMID>1</PMID>
  <Article>
    <Journal><Title>Gut</Title>
      <JournalIssue><PubDate><Year>2021</Year></PubDate></JournalIssue></Journal>
    <ArticleTitle>A title</ArticleTitle>
    <Abstract><AbstractText>An abstract.</AbstractText></Abstract>
    <PublicationTypeList>{types}</PublicationTypeList>
  </Article>
</MedlineCitation></PubmedArticle></PubmedArticleSet>
""".encode()


def _metadata(xml: bytes):
    retriever = PubMedRetriever.__new__(PubMedRetriever)
    retriever._make_request = Mock(return_value=xml)
    return retriever.fetch_paper_metadata("1")


def test_metadata_lists_publication_types_in_order_without_duplicates():
    md = _metadata(
        _pubmed_xml("Journal Article", "Review", "Journal Article", "Research Support")
    )
    assert md["publication_types"] == ["Journal Article", "Review", "Research Support"]


def test_metadata_without_publication_type_list_is_empty():
    md = _metadata(_pubmed_xml())
    assert md["publication_types"] == []


@pytest.mark.parametrize(
    "types",
    [
        ["Journal Article", "Review"],
        ["Systematic Review"],
        ["Meta-Analysis", "Journal Article"],
        ["Network Meta-Analysis"],
        ["Scoping Review"],
        ["  review  "],
    ],
)
def test_review_types_are_reviews(types):
    assert is_review_publication(types)


@pytest.mark.parametrize(
    "types",
    [
        [],
        None,
        ["Journal Article"],
        ["Randomized Controlled Trial", "Journal Article"],
        # Letters/comments can report primary data; they are not reviews.
        ["Letter"],
        ["Comment", "Editorial"],
        ["Review of Reported Cases"],
    ],
)
def test_other_types_are_not_reviews(types):
    assert not is_review_publication(types)


def test_review_constant_is_lowercase():
    assert all(t == t.lower() for t in REVIEW_PUBLICATION_TYPES)


@pytest.mark.asyncio
async def test_texts_for_analysis_include_publication_types(monkeypatch):
    import app.services.data_retrieval as dr

    monkeypatch.setattr(dr, "USE_FULLTEXT", False)
    retriever = PubMedRetriever.__new__(PubMedRetriever)
    retriever._make_request = Mock(return_value=_pubmed_xml("Review"))
    texts = await retriever.get_texts_for_analysis_async("1")
    assert texts["publication_types"] == ["Review"]


# ---------------------------------------------------------------------------
# v1 / v2 result dicts
# ---------------------------------------------------------------------------

_PAYLOAD = (
    '{"has_differential_abundance": true, "differential_abundance_confidence": 0.9}'
)


def _retriever(pub_types):
    r = MagicMock()
    texts = {
        "title": "A Test Paper",
        "abstract": "An abstract.",
        "full_text": "",
        "publication_date": "2023",
        "journal": "Test Journal",
        "authors": [],
    }
    if pub_types is not None:
        texts["publication_types"] = pub_types
    r.get_texts_for_analysis_async = AsyncMock(return_value=texts)
    return r


def _cache():
    c = MagicMock()
    c.get_analysis_result.return_value = None
    c.is_cache_valid.return_value = False
    return c


def _qa():
    qa = MagicMock()
    qa.chat = AsyncMock(return_value={"text": _PAYLOAD})
    return qa


@pytest.fixture(autouse=True)
def _no_disambiguation(monkeypatch):
    monkeypatch.setenv("CONDITION_LLM_DISAMBIGUATION", "0")


@pytest.mark.asyncio
@pytest.mark.parametrize("use_rag", [False, True])
@pytest.mark.parametrize(
    "pub_types, expected_review",
    [
        (["Journal Article", "Review"], True),
        (["Journal Article"], False),
        (None, False),
    ],
)
@patch("app.services.bugsigdb_analyzer.is_in_bugsigdb", return_value=False)
@patch("app.services.bugsigdb_analyzer.get_unified_qa")
@patch("app.services.bugsigdb_analyzer.get_pubmed_retriever")
@patch("app.services.bugsigdb_analyzer.get_cache_manager")
async def test_results_carry_publication_types_and_review_flag(
    mock_cache, mock_retriever, mock_qa, _in_db, pub_types, expected_review, use_rag
):
    mock_cache.return_value = _cache()
    mock_retriever.return_value = _retriever(pub_types)
    mock_qa.return_value = _qa()

    if use_rag:
        result = await analyze_paper_with_rag("12345678", use_rag=False)
    else:
        result = await analyze_paper_simple("12345678")

    assert result["publication_types"] == (pub_types or [])
    assert result["is_review"] is expected_review
    # The review flag does not change the signature flag itself.
    assert result["has_differential_abundance"] is True


def test_api_model_keeps_publication_fields_and_defaults_to_none():
    base = dict(
        pmid="1",
        title="t",
        authors=[],
        journal="j",
        publication_date="2020",
        fields={},
        curation_summary="",
        analysis_timestamp="now",
        processing_time=0.0,
        model_used="m",
    )
    old = PaperAnalysisResult(**base)
    assert old.publication_types is None and old.is_review is None
    new = PaperAnalysisResult(**base, publication_types=["Review"], is_review=True)
    assert new.model_dump()["publication_types"] == ["Review"]
    assert new.model_dump()["is_review"] is True
