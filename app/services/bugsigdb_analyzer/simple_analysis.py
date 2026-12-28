"""
analyze_paper_simple — single-LLM-call BugSigDB field extraction (v1 API).
"""

import asyncio
import logging
import time
from typing import Any, Dict, Optional

import app.services.bugsigdb_analyzer as _pkg
from app.utils.credential_masking import mask_exception_message
from app.utils.config import ANALYSIS_TIMEOUT, INCLUDE_INDEX_TERMS
from app.utils.llm_response import is_llm_error_response, is_llm_timeout_response
from app.utils import run_failures

from . import cache_policy
from .condition_disambiguation import disambiguate_condition
from .constants import EXTRACTION_PROMPT, _current_timestamp
from .field_extraction import (
    _avg_confidence,
    _build_curation_summary,
    _field_results_from_unified_payload,
    _heuristic_payload_from_text,
    _parse_json_object,
    _postprocess_field_results,
    _resolve_diff_abundance,
    extract_year,
)
from .parsing import build_analysis_text

logger = logging.getLogger(__name__)

# Payload provenance, surfaced as result["extraction_source"] so a curator
# (or a benchmark) can tell a real model answer from the regex fallback.
SOURCE_LLM = "llm"
SOURCE_HEURISTIC = "heuristic"

# One retry for an empty/unparseable LLM answer. At temperature 0 a second
# identical call is cheap insurance against a transient provider hiccup
# (truncated stream, safety-filtered reply, rate-limit error text), and
# far better than silently handing the paper to the regex heuristic.
_LLM_ATTEMPTS = 2


# ---------------------------------------------------------------------------
# LLM extraction with retry (shared by the v1 and v2 pipelines)
# ---------------------------------------------------------------------------


async def _extract_payload_with_retry(
    *,
    context_text: str,
    title: str,
    journal: str,
    year: Any,
    pmid: str = "",
) -> Dict[str, Any]:
    """Run the unified extraction prompt in JSON mode, retrying once when the
    model returns nothing parseable.

    Returns the parsed payload tagged ``_source="llm"`` (and
    ``_answered_by``: the model the provider says answered), or ``{}`` when both
    attempts fail (or the call times out) so the caller can fall back to the
    heuristic extractor. Never raises.
    """
    unified_qa = _pkg.get_unified_qa()
    if unified_qa is None:
        logger.error("UnifiedQA not available for PMID %s — check LLM API keys", pmid)
        return {}

    prompt = EXTRACTION_PROMPT.format(
        title=title or "",
        journal=journal or "",
        year=year if year is not None else "",
        paper_content=context_text or "",
    )

    for attempt in range(1, _LLM_ATTEMPTS + 1):
        response: Dict[str, Any] = {}
        try:
            chat_call = unified_qa.chat(prompt, json_mode=True)
            response = (
                await asyncio.wait_for(chat_call, timeout=ANALYSIS_TIMEOUT)
                if asyncio.iscoroutine(chat_call)
                else chat_call
            ) or {}
        except asyncio.TimeoutError:
            # Don't retry a timeout: a second ANALYSIS_TIMEOUT-long wait would
            # double the worst-case latency for a provider that is already
            # too slow. The heuristic fallback is the bounded answer.
            logger.warning(
                "LLM extraction timed out after %ss for PMID %s (attempt %d/%d)",
                ANALYSIS_TIMEOUT,
                pmid,
                attempt,
                _LLM_ATTEMPTS,
            )
            return {}
        except Exception as e:
            logger.warning(
                "LLM extraction failed for PMID %s (attempt %d/%d): %s",
                pmid,
                attempt,
                _LLM_ATTEMPTS,
                mask_exception_message(e),
            )

        # chat() reports its own (shorter) timeout as a response, not as an
        # exception. Same rule as above: don't wait and pay a second time.
        if is_llm_timeout_response(response):
            logger.warning(
                "LLM provider timed out for PMID %s (attempt %d/%d)",
                pmid,
                attempt,
                _LLM_ATTEMPTS,
            )
            return {}

        # Check for an error reply before parsing: its text can embed the
        # provider's JSON error body, which would otherwise be accepted as an
        # answer with every field missing, and cached.
        payload = (
            {}
            if is_llm_error_response(response)
            else _parse_json_object(response["text"])
        )
        if payload:
            payload["_source"] = SOURCE_LLM
            answered_by = response.get("model_version") or response.get("model")
            if answered_by:
                payload["_answered_by"] = answered_by
            return payload

        if attempt < _LLM_ATTEMPTS:
            logger.warning(
                "Empty or unparseable LLM payload for PMID %s (attempt %d/%d); retrying",
                pmid,
                attempt,
                _LLM_ATTEMPTS,
            )

    logger.warning(
        "No usable LLM payload for PMID %s after %d attempts", pmid, _LLM_ATTEMPTS
    )
    return {}


def _heuristic_payload(analysis_text: str) -> Dict[str, Any]:
    """Regex fallback payload, always tagged ``_source="heuristic"`` (the
    extractor tags it too, but an empty-text result would not be)."""
    payload = dict(_heuristic_payload_from_text(analysis_text) or {})
    payload["_source"] = SOURCE_HEURISTIC
    return payload


# ---------------------------------------------------------------------------
# analyze_paper_simple
# ---------------------------------------------------------------------------


async def analyze_paper_simple(
    pmid: str, force_refresh: bool = False
) -> Optional[Dict[str, Any]]:
    """
    Extract BugSigDB fields from a paper (single LLM call, cache-aware).

    A finished result is stored and returned again on later calls, however
    old, until the model, prompts or settings change (see cache_policy) or
    *force_refresh* asks for a new analysis.

    Returns a result dict conforming to the Output contract at the top of
    this module, or None when no content can be retrieved.
    """
    async with cache_policy.paper_lock(cache_policy.PIPELINE_V1, pmid):
        return await _analyze_paper_simple(pmid, force_refresh)


async def _analyze_paper_simple(
    pmid: str, force_refresh: bool
) -> Optional[Dict[str, Any]]:
    # A stored result that isn't final: analyse again, and return this one if
    # that gets no further.
    previous: Optional[Dict[str, Any]] = None
    failures = run_failures.start()
    try:
        cache_manager = _pkg.get_cache_manager()
        pubmed_retriever = _pkg.get_pubmed_retriever()

        if pubmed_retriever is None:
            logger.error("PubMedRetriever not available — check NCBI_API_KEY")
            return None

        # ── Cache check ────────────────────────────────────────────────────
        fingerprint = cache_policy.fingerprint(cache_policy.PIPELINE_V1)
        if force_refresh:
            logger.info("Force-refresh for PMID %s; bypassing cache", pmid)
        else:
            cached = cache_policy.find(
                cache_manager, pmid, cache_policy.PIPELINE_V1, fingerprint
            )
            if cached and cache_policy.is_reusable(cache_manager, cached):
                logger.info("Returning stored analysis for PMID %s", pmid)
                return await cache_policy.serve(cached, pmid)
            if cached and cache_policy.is_fallback(cache_manager, cached):
                logger.info("Stored result for PMID %s isn't final; retrying", pmid)
                previous = cached

        # ── Retrieve content ───────────────────────────────────────────────
        start_time = time.time()
        logger.info("Starting simple analysis for PMID %s", pmid)
        texts = await pubmed_retriever.get_texts_for_analysis_async(pmid)

        if not texts.get("title") and not texts.get("abstract"):
            logger.warning("No content found for PMID %s", pmid)
            return await cache_policy.serve(previous, pmid) if previous else None

        title = texts.get("title", "")
        abstract = texts.get("abstract", "")
        full_text = texts.get("full_text", "")
        year = extract_year(texts.get("publication_date", ""))

        analysis_text = build_analysis_text(
            title,
            abstract,
            full_text,
            mesh_terms=texts.get("mesh_terms"),
            keywords=texts.get("keywords"),
            include_index_terms=INCLUDE_INDEX_TERMS,
        )
        if not analysis_text.strip():
            logger.warning("No analysable text for PMID %s", pmid)
            return None

        # ── LLM extraction (JSON mode, one retry) ──────────────────────────
        # On a retry with the same text, keep the LLM's stored answer and only
        # repeat the lookups that failed; if none did, there is nothing to redo.
        payload = cache_policy.stored_answer(previous, analysis_text)
        retrying_lookups = bool(payload)
        if retrying_lookups:
            if not cache_policy.lookups_failed(previous):
                cache_policy.confirm_text(cache_manager, pmid, previous, texts)
                return await cache_policy.serve(previous, pmid)
        else:
            payload = await _extract_payload_with_retry(
                context_text=analysis_text,
                title=title,
                journal=texts.get("journal", ""),
                year=year if year is not None else "",
                pmid=pmid,
            )
        if not payload and cache_policy.has_answer(previous):
            logger.warning("LLM failed for PMID %s; returning stored result", pmid)
            return await cache_policy.serve(previous, pmid)
        if not payload:
            logger.warning(
                "No LLM payload for PMID %s after retry; using heuristic fallback",
                pmid,
            )
            payload = _heuristic_payload(analysis_text)
        extraction_source = payload.get("_source", SOURCE_HEURISTIC)

        # Normalization can make blocking network calls (NCBI/OLS fallback
        # lookups) - run off the event loop so a slow lookup doesn't stall
        # other concurrent requests.
        field_results = await asyncio.to_thread(
            _field_results_from_unified_payload, payload
        )
        field_results = _postprocess_field_results(field_results, analysis_text)
        if retrying_lookups and failures:
            logger.info("Lookups still failing for PMID %s: %s", pmid, failures)
            return await cache_policy.serve(previous, pmid)
        if "condition" in field_results:
            field_results["condition"] = await disambiguate_condition(
                field_results["condition"],
                title=title,
                abstract=abstract,
                unified_qa=_pkg.get_unified_qa(),
                pmid=pmid,
                context=analysis_text,
            )
        has_diff_abund, diff_abund_conf = _resolve_diff_abundance(
            payload, analysis_text
        )

        processing_time = time.time() - start_time

        # Report what actually ran rather than the DEFAULT_MODEL label.
        model_label = _pkg.describe_active_model()

        # ── Assemble result dict ───────────────────────────────────────────
        # Key names here are the single source of truth — data.R reads these.
        result: Dict[str, Any] = {
            "pmid": pmid,
            "title": title,
            "authors": texts.get("authors", []),
            "journal": texts.get("journal", ""),
            "publication_date": texts.get("publication_date", ""),
            "year": year if year is not None else "",
            "has_differential_abundance": has_diff_abund,
            "differential_abundance_confidence": diff_abund_conf,
            "in_bugsigdb": _pkg.is_in_bugsigdb(pmid),
            "fields": field_results,
            "curation_summary": _build_curation_summary(field_results),
            "processing_time": processing_time,
            "analysis_timestamp": _current_timestamp(),
            "model_used": model_label,
            # "llm" or "heuristic": whether the fields came from the model
            # or from the regex fallback after the LLM returned nothing usable.
            "extraction_source": extraction_source,
        }

        logger.info(
            "Simple analysis completed for PMID %s in %.2fs (source=%s)",
            pmid,
            processing_time,
            extraction_source,
        )

        # ── Cache result ───────────────────────────────────────────────────
        # Only an LLM answer is cached. A heuristic result means the LLM
        # failed (outage, rate limit, timeout); caching it would keep serving
        # regex-quality fields after the provider recovered.
        if extraction_source != SOURCE_LLM:
            logger.info("Not caching heuristic-fallback result for PMID %s", pmid)
            return result
        cache_metadata = {
            "title": title,
            "journal": texts.get("journal", ""),
            "publication_date": texts.get("publication_date", ""),
            "authors": texts.get("authors", []),
            **cache_policy.coverage_metadata(texts),
            **cache_policy.provenance_metadata(analysis_text, payload, failures),
        }
        if not cache_policy.should_store(
            cache_manager, pmid, fingerprint, cache_metadata
        ):
            logger.info(
                "Not replacing the finished result for PMID %s with an "
                "incomplete one (full text: %s; failed: %s)",
                pmid,
                cache_metadata["full_text_error"] or "ok",
                failures or "nothing",
            )
            return result
        try:
            cache_manager.store_analysis_result(
                pmid=pmid,
                analysis_data=result,
                metadata=cache_metadata,
                source=model_label,
                confidence=_avg_confidence(field_results),
                fingerprint=fingerprint,
                pipeline=cache_policy.PIPELINE_V1,
            )
        except Exception as cache_error:
            logger.warning(
                "Unable to cache analysis for PMID %s: %s",
                pmid,
                mask_exception_message(cache_error),
            )

        return result

    except Exception as e:
        logger.error(
            "Error in simple analysis for PMID %s: %s",
            pmid,
            mask_exception_message(e),
        )
        return await cache_policy.serve(previous, pmid) if previous else None
