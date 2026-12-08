"""Which analysis results are cached, and for how long they are reused.

A result produced from the abstract alone because the PMC full-text fetch
failed (timeout, network or parse error) is incomplete: it would have been
analysed from the full text on a good day. It used to be cached like any
other result and served for CACHE_VALIDITY_HOURS (24 h by default), and it
also replaced a good full-text row for the same PMID. Now:

* the cache row's metadata records ``full_text_status`` / ``full_text_error``
  (from ``PubMedRetriever.get_texts_for_analysis_async``'s ``AnalysisTexts``)
  - kept out of the result itself, so API responses and the curator CSV are
  unchanged;
* an incomplete row is reused for INCOMPLETE_CACHE_VALIDITY_HOURS (1 h by
  default), then recomputed, and kept as the fallback if recomputing fails;
* an incomplete result never replaces a fresh, complete LLM row; and
* any complete result replaces an incomplete row.

Rows written before this existed carry no status and count as complete, as
they always did.

The cache is still keyed by PMID alone (see docs/DEVELOPER_GUIDE.md, "Analysis
cache"): v1 and v2 results, and results from different models, share one row.
"""

from typing import Any, Dict, Optional

from app.utils import config

from .field_extraction import _is_low_quality_cached_result

FULLTEXT_FAILED = "failed"  # app.services.data_retrieval.FULLTEXT_FAILED


def coverage_metadata(texts: Dict[str, Any]) -> Dict[str, str]:
    """The cache-metadata entries describing how much of the paper was read.

    Read from the attributes of data_retrieval.AnalysisTexts; a plain dict
    (mocked or older retriever) has none and counts as complete.
    """
    return {
        "full_text_status": str(getattr(texts, "full_text_status", "") or ""),
        "full_text_error": str(getattr(texts, "full_text_error", "") or ""),
    }


def is_incomplete(cached_row: Optional[Dict[str, Any]]) -> bool:
    metadata = (cached_row or {}).get("metadata") or {}
    return isinstance(metadata, dict) and (
        metadata.get("full_text_status") == FULLTEXT_FAILED
    )


def is_reusable(cache_manager: Any, cached_row: Dict[str, Any]) -> bool:
    """Fresh enough to serve: the normal TTL, or the short one if incomplete."""
    hours = (
        config.INCOMPLETE_CACHE_VALIDITY_HOURS
        if is_incomplete(cached_row)
        else config.CACHE_VALIDITY_HOURS
    )
    return bool(
        cache_manager.is_cache_valid(
            cached_row.get("timestamp", ""), max_age_hours=hours
        )
    )


def is_fallback(cache_manager: Any, cached_row: Dict[str, Any]) -> bool:
    """An incomplete row past its short TTL but inside the normal one: worth
    returning if recomputing it fails, as before it was served outright."""
    return is_incomplete(cached_row) and bool(
        cache_manager.is_cache_valid(
            cached_row.get("timestamp", ""),
            max_age_hours=config.CACHE_VALIDITY_HOURS,
        )
    )


def should_store(cache_manager: Any, pmid: str, metadata: Dict[str, Any]) -> bool:
    """False if storing would replace a fresh, complete LLM row with an
    incomplete result (e.g. a refresh=true request during a PMC outage)."""
    if metadata.get("full_text_status") != FULLTEXT_FAILED:
        return True
    try:
        existing = cache_manager.get_analysis_result(pmid)
    except Exception:
        return True
    if not isinstance(existing, dict) or is_incomplete(existing):
        return True
    analysis = existing.get("analysis_data") or {}
    if not isinstance(analysis, dict):
        return True
    if analysis.get(
        "extraction_source", "llm"
    ) != "llm" or _is_low_quality_cached_result(analysis):
        return True
    return not cache_manager.is_cache_valid(
        existing.get("timestamp", ""), max_age_hours=config.CACHE_VALIDITY_HOURS
    )
