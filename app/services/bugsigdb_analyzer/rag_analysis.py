"""
analyze_paper_with_rag — RAG-augmented BugSigDB field extraction (v2 API),
plus the backward-compat single-field analysis path
(analyze_single_field).
"""

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

import app.services.bugsigdb_analyzer as _pkg
from app.utils.credential_masking import mask_exception_message
from app.utils.config import ANALYSIS_TIMEOUT, GEMINI_API_KEY, INCLUDE_INDEX_TERMS
from app.utils import run_failures

from . import cache_policy
from .condition_disambiguation import disambiguate_condition
from .constants import _current_timestamp
from .field_extraction import (
    _avg_confidence,
    _build_curation_summary,
    _field_results_from_unified_payload,
    _parse_json_object,
    _postprocess_field_results,
    _resolve_diff_abundance,
    create_empty_field_result,
    extract_year,
)
from .parsing import build_analysis_text
from .simple_analysis import (
    SOURCE_HEURISTIC,
    SOURCE_LLM,
    _extract_payload_with_retry,
    _heuristic_payload,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# analyze_paper_with_rag
# ---------------------------------------------------------------------------


async def analyze_paper_with_rag(
    pmid: str,
    rag_config: Optional[Dict] = None,
    use_rag: bool = True,
    force_refresh: bool = False,
) -> Optional[Dict]:
    """Analyse a paper with optional RAG augmentation.

    Like v1, a finished result is stored and returned again until something
    that produced it changes (here also the RAG settings) or *force_refresh*.
    """
    async with cache_policy.paper_lock(cache_policy.PIPELINE_V2, pmid):
        return await _analyze_paper_with_rag(pmid, rag_config, use_rag, force_refresh)


async def _analyze_paper_with_rag(
    pmid: str, rag_config: Optional[Dict], use_rag: bool, force_refresh: bool
) -> Optional[Dict]:
    start_time = time.time()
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

        # Normalise rag_config to a plain dict
        if hasattr(rag_config, "model_dump"):
            rag_config_dict = rag_config.model_dump(exclude_none=True)
        elif hasattr(rag_config, "dict"):
            rag_config_dict = rag_config.dict()
        elif isinstance(rag_config, dict):
            rag_config_dict = rag_config
        else:
            rag_config_dict = None

        use_rag_final = use_rag and (
            rag_config_dict is None or rag_config_dict.get("enabled", True)
        )

        # ── Cache check (as in simple_analysis.py) ─────────────────────────
        fingerprint = cache_policy.fingerprint(
            cache_policy.PIPELINE_V2,
            rag_options=(rag_config_dict or {}) if use_rag_final else None,
        )
        if not force_refresh:
            cached = cache_policy.find(
                cache_manager, pmid, cache_policy.PIPELINE_V2, fingerprint
            )
            if cached and cache_policy.is_reusable(cache_manager, cached):
                logger.info("Returning stored RAG analysis for PMID %s", pmid)
                return await cache_policy.serve(cached, pmid)
            if cached and cache_policy.is_fallback(cache_manager, cached):
                previous = cached

        logger.info("Starting RAG analysis for PMID %s (RAG=%s)", pmid, use_rag_final)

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

        # A retry with the same text repeats only what failed: the RAG steps
        # and then the LLM call, or else just the lookups on its stored answer.
        stored_answer = cache_policy.stored_answer(previous, analysis_text)
        if stored_answer and not cache_policy.lookups_failed(previous):
            cache_policy.confirm_text(cache_manager, pmid, previous, texts)
            return await cache_policy.serve(previous, pmid)
        retrying_rag = bool(stored_answer) and cache_policy.rag_failed(previous)
        retrying_lookups = bool(stored_answer) and not retrying_rag

        # ── Optional chunking ──────────────────────────────────────────────
        chunks = None
        if (
            use_rag_final
            and full_text
            and len(full_text) > 1_000
            and not retrying_lookups
        ):
            try:
                from app.utils.chunking import ChunkingService

                chunker = ChunkingService(chunk_chars=3_000, overlap=100)
                chunks = await chunker.chunk_markdown(
                    markdown=analysis_text,
                    doc_name=f"PMID_{pmid}",
                    doc_key=pmid,
                )
                logger.info(
                    "Created %d section-aware chunks for PMID %s", len(chunks), pmid
                )
            except Exception as chunk_error:
                run_failures.note(cache_policy.RAG_FAILURE)
                logger.warning(
                    "Chunking failed for PMID %s: %s",
                    pmid,
                    mask_exception_message(chunk_error),
                )
                chunks = None

        # ── Optional RAG context retrieval ─────────────────────────────────
        context_for_prompt = analysis_text
        rag_service = None
        if use_rag_final and chunks:
            try:
                from app.services.advanced_rag import AdvancedRAGService

                _rc = rag_config_dict or {}
                rag_service = AdvancedRAGService(
                    rerank_method=_rc.get("rerank_method", "hybrid"),
                    evidence_k=_rc.get("evidence_k"),
                    max_sources=_rc.get("max_sources"),
                    use_10_scale=_rc.get("use_10_scale", True),
                )
                context_for_prompt = await rag_service.get_contextual_context(
                    chunks=chunks,
                    query=(
                        "Extract host species, body site, condition, sequencing type, "
                        "sample size and differential abundance metadata."
                    ),
                    top_k=_rc.get("top_k_chunks"),
                    evidence_k=_rc.get("evidence_k"),
                    max_sources=_rc.get("max_sources"),
                )
            except Exception as rag_error:
                run_failures.note(cache_policy.RAG_FAILURE)
                logger.warning(
                    "RAG context retrieval failed for PMID %s: %s",
                    pmid,
                    mask_exception_message(rag_error),
                )

        processing_time = time.time() - start_time

        # ── LLM extraction (JSON mode, one retry) ──────────────────────────
        if retrying_rag and failures:
            logger.info("RAG steps still failing for PMID %s", pmid)
            return await cache_policy.serve(previous, pmid)
        if retrying_lookups:
            payload = stored_answer
        else:
            payload = await _extract_payload_with_retry(
                context_text=context_for_prompt,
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

        # Report what actually ran rather than the DEFAULT_MODEL label.
        model_label = _pkg.describe_active_model()

        # ── Assemble result dict ───────────────────────────────────────────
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
            "analysis_timestamp": _current_timestamp(),
            "model_used": model_label,
            # "llm" or "heuristic": whether the fields came from the model
            # or from the regex fallback after the LLM returned nothing usable.
            "extraction_source": extraction_source,
            # RAG-specific extras (not consumed by data.R; useful for debugging)
            "processing_time": processing_time,
            "rag_enabled": use_rag_final,
            "rag_stats": None,
            "rag_config_used": rag_config_dict if use_rag_final else None,
        }

        if use_rag_final and chunks:
            result["rag_stats"] = _collect_rag_stats(
                rag_service=rag_service,
                chunks=chunks,
                field_results=field_results,
                rag_config_dict=rag_config_dict,
                processing_time=processing_time,
            )
        elif retrying_lookups:
            result["rag_stats"] = previous["analysis_data"].get("rag_stats")

        logger.info(
            "RAG analysis completed for PMID %s in %.2fs (source=%s)",
            pmid,
            processing_time,
            extraction_source,
        )

        # Only an LLM answer is cached (see simple_analysis.py).
        if extraction_source != SOURCE_LLM:
            logger.info("Not caching heuristic-fallback RAG result for PMID %s", pmid)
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
                "Not replacing the finished RAG result for PMID %s with an "
                "incomplete one",
                pmid,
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
                pipeline=cache_policy.PIPELINE_V2,
            )
        except Exception as cache_error:
            logger.warning(
                "Unable to cache RAG analysis for PMID %s: %s",
                pmid,
                mask_exception_message(cache_error),
            )

        return result

    except Exception as e:
        logger.error(
            "Error in RAG analysis for PMID %s: %s", pmid, mask_exception_message(e)
        )
        return await cache_policy.serve(previous, pmid) if previous else None


def _collect_rag_stats(
    *,
    rag_service: Optional[Any],
    chunks: List,
    field_results: Dict[str, Dict[str, Any]],
    rag_config_dict: Optional[Dict],
    processing_time: float,
) -> Dict[str, Any]:
    _rc = rag_config_dict or {}
    rag_metrics: Dict[str, Any] = {}
    if rag_service is not None:
        try:
            rag_metrics = rag_service.get_rerank_metrics()
        except Exception as e:
            logger.warning(
                "Failed to compute RAG rerank metrics: %s", mask_exception_message(e)
            )

    return {
        "chunks_processed": len(chunks),
        "chunks_ranked": rag_metrics.get("chunks_reranked", len(chunks)),
        "chunks_summarized": min(_rc.get("top_k_chunks", 10), len(chunks)),
        "avg_relevance_score": rag_metrics.get("avg_relevance_score", 0.75),
        "max_relevance_score": rag_metrics.get("max_relevance_score", 0.0),
        "min_relevance_score": rag_metrics.get("min_relevance_score", 0.0),
        "avg_confidence": _avg_confidence(field_results),
        "rerank_method": _rc.get("rerank_method", "hybrid"),
        "summary_length": _rc.get("summary_length", "medium"),
        "evidence_k": _rc.get("evidence_k"),
        "max_sources": _rc.get("max_sources"),
        "use_10_scale": _rc.get("use_10_scale", True),
        "rerank_processing_time": rag_metrics.get("processing_time", 0.0),
        "avg_chunk_processing_time": rag_metrics.get("avg_chunk_processing_time", 0.0),
        "processing_time": processing_time,
    }


# ---------------------------------------------------------------------------
# analyze_single_field  (backward compat)
# ---------------------------------------------------------------------------


async def analyze_single_field(
    text: str,
    field_name: str,
    question: str,
    pmid: str,
    chunks: Optional[List] = None,
    rag_config: Optional[Dict] = None,
) -> Dict:
    try:
        context_text = await _build_single_field_context(
            text, field_name, question, chunks, rag_config
        )
        return await _query_single_field(context_text, field_name, question, pmid)
    except asyncio.TimeoutError:
        logger.warning("Field %s timed out for PMID %s", field_name, pmid)
        return create_empty_field_result(field_name)
    except Exception as e:
        logger.error(
            "Error analysing field %s for PMID %s: %s",
            field_name,
            pmid,
            mask_exception_message(e),
        )
        return create_empty_field_result(field_name)


async def _build_single_field_context(
    text: str,
    field_name: str,
    question: str,
    chunks: Optional[List],
    rag_config: Optional[Dict],
) -> str:
    if not chunks:
        return text[:2_000]
    _rc = rag_config or {}
    try:
        from app.services.advanced_rag import AdvancedRAGService

        if _rc.get("enabled", True):
            from app.services.contextual_summarization import SummarizationConfig

            svc = AdvancedRAGService(
                summary_provider=_rc.get("summary_provider"),
                summary_model=_rc.get("summary_model"),
                rerank_method=_rc.get("rerank_method"),
                evidence_k=_rc.get("evidence_k"),
                max_sources=_rc.get("max_sources"),
                use_10_scale=_rc.get("use_10_scale", True),
            )
            if _rc.get("summary_length") or _rc.get("summary_quality"):
                svc.summarization_service.config = SummarizationConfig(
                    summary_length=_rc.get("summary_length", "medium"),
                    quality=_rc.get("summary_quality", "balanced"),
                    use_cache=_rc.get("use_cache", True),
                )
        else:
            svc = AdvancedRAGService()
        ctx = await svc.get_contextual_context(
            chunks=chunks,
            query=question,
            top_k=_rc.get("top_k_chunks"),
            evidence_k=_rc.get("evidence_k"),
            max_sources=_rc.get("max_sources"),
        )
        logger.info("RAG context for field %s: %d chars", field_name, len(ctx))
        return ctx
    except Exception as rag_error:
        logger.warning(
            "RAG failed for field %s; using plain text: %s",
            field_name,
            mask_exception_message(rag_error),
        )
        return text[:2_000]


async def _query_single_field(
    context_text: str, field_name: str, question: str, pmid: str
) -> Dict:
    prompt = (
        f"Context: {context_text}\n\n"
        f"Question: {question}\n\n"
        "Respond ONLY with a JSON object (no markdown):\n"
        "{\n"
        '    "value": "specific answer or null if not found",\n'
        '    "status": "PRESENT|PARTIALLY_PRESENT|ABSENT",\n'
        '    "confidence": 0.0-1.0,\n'
        '    "reason_if_missing": "explanation if absent"\n'
        "}"
    )
    unified_qa = _pkg.get_unified_qa()
    if unified_qa is None:
        logger.error("UnifiedQA not available — check GEMINI_API_KEY")
        return create_empty_field_result(field_name)

    chat_call = unified_qa.chat(prompt, json_mode=True)
    response = (
        await asyncio.wait_for(chat_call, timeout=ANALYSIS_TIMEOUT)
        if asyncio.iscoroutine(chat_call)
        else chat_call
    )
    answer_text = response.get("text", "")

    if answer_text.startswith("Error:") and (
        "Paper-QA" in answer_text or "router" in answer_text.lower()
    ):
        logger.info("Falling back to GeminiQA for field %s", field_name)
        try:
            from app.models.gemini_qa import GeminiQA

            response = await asyncio.wait_for(
                GeminiQA(api_key=GEMINI_API_KEY).chat(prompt, json_mode=True),
                timeout=ANALYSIS_TIMEOUT,
            )
            answer_text = response.get("text", "")
        except Exception as fb_err:
            logger.error("GeminiQA fallback failed: %s", mask_exception_message(fb_err))
            return create_empty_field_result(field_name)

    parsed = _parse_json_object(answer_text)
    if parsed:
        return {
            "value": parsed.get("value"),
            "status": parsed.get("status", "ABSENT"),
            "confidence": float(
                parsed.get("confidence", response.get("confidence", 0.0))
            ),
            "reason_if_missing": parsed.get("reason_if_missing", ""),
        }

    confidence = response.get("confidence", 0.0)
    if not answer_text or confidence < 0.3:
        return create_empty_field_result(field_name)

    if confidence >= 0.8 and answer_text.lower() not in {
        "not found",
        "not available",
        "none",
        "n/a",
    }:
        status = "PRESENT"
    elif confidence >= 0.4:
        status = "PARTIALLY_PRESENT"
    else:
        status = "ABSENT"

    return {
        "value": answer_text if status != "ABSENT" else None,
        "status": status,
        "confidence": confidence,
        "reason_if_missing": (
            "" if status != "ABSENT" else "Information not found in the paper"
        ),
    }
