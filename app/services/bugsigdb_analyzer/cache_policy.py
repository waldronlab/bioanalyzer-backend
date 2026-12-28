"""Which stored analysis answers a request, and which results are stored.

A hosted LLM can answer the same prompt differently each time, so the only way
to get the same result on a rerun is to keep the first one. A finished result
is therefore reused with no time limit, until something that produced it
changes. "Something" is the fingerprint: pipeline (v1/v2), PIPELINE_VERSION,
model, prompts, and the settings that affect the answer (see fingerprint()).
A different fingerprint is a different row, so changing the model and back
returns the original result, and v1 and v2 never see each other's.

Not final, so retried on a later run:

* heuristic results (the LLM gave nothing usable) are never stored;
* incomplete results are stored but served for only
  INCOMPLETE_CACHE_VALIDITY_HOURS. That is: the PMC full-text fetch failed, a
  lookup service was down (app/utils/run_failures.py), or the LLM's JSON had
  none of the fields. A retry that has no more to go on than the first attempt
  returns the stored result instead of asking the LLM again; and
* an incomplete result never replaces a finished one.

``in_bugsigdb`` is looked up again every time a stored result is served.

Changes to the paper on PubMed/PMC (MeSH terms added later, full text released
after an embargo) are not looked for: checking needs a fetch on every rerun,
and would change results by itself. ``refresh=true`` picks them up.

Rows in the older ``analysis_cache`` table have no fingerprint, so nobody can
say what produced them. They are left in place and v1 serves them as it always
did, for CACHE_VALIDITY_HOURS, if the model matches.
"""

import asyncio
import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple
from weakref import WeakValueDictionary

import app.services.bugsigdb_analyzer as _pkg
from app.normalization import embedding_match
from app.normalization.bugsigdb_vocabulary import get_vocabulary
from app.services import bugsigdb_check
from app.utils import config

from . import condition_disambiguation
from .constants import EXTRACTION_PROMPT
from .field_extraction import _is_low_quality_cached_result

FULLTEXT_FAILED = "failed"  # app.services.data_retrieval.FULLTEXT_FAILED

PIPELINE_V1 = "v1"
PIPELINE_V2 = "v2"

# Add 1 when a code change alters what an analysis returns for the same LLM
# answer or changes what the LLM is sent: normalization, lookup tables,
# post-processing, section budgets, the RAG steps. Stored results are then
# analysed again (one LLM call per paper), so don't change it for refactors.
# The prompts, the model and the settings below are tracked automatically.
PIPELINE_VERSION = 1

# app.utils.config names that change the answer. Read with getattr, so a name
# that doesn't exist (yet) counts as None.
_ANSWER_SETTINGS = (
    "USE_FULLTEXT",
    "INCLUDE_INDEX_TERMS",
    "LLM_TEMPERATURE",
    "LLM_SEED",
)
_RAG_SETTINGS = (
    "RAG_SUMMARY_LENGTH",
    "RAG_SUMMARY_QUALITY",
    "RAG_MAX_SUMMARY_KEY_POINTS",
    "RAG_RERANK_METHOD",
    "RAG_TOP_K_CHUNKS",
)

# run_failures names used by the RAG steps: these spoil the LLM's input, not
# just the lookups made on its answer.
RAG_FAILURE = "rag"


def _sha256(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def _canonical_model(name: Any) -> str:
    """One spelling per model: the Google SDK's "models/x" is LiteLLM's
    "gemini/x"."""
    name = str(name or "")
    return f"gemini/{name[len('models/'):]}" if name.startswith("models/") else name


def _rag_model() -> str:
    from app.models.llm_provider import LLMProviderManager

    provider = config.RAG_SUMMARY_PROVIDER or LLMProviderManager.detect_provider()
    model = config.RAG_SUMMARY_MODEL or LLMProviderManager.DEFAULT_MODELS.get(provider)
    return f"{provider}:{model}"


def fingerprint(pipeline: str, rag_options: Optional[Dict[str, Any]] = None) -> str:
    """Hash of everything on our side that decides an analysis' result.

    The model is the configured name. Google sometimes answers a retired name
    with a newer model; which one answered is recorded with the result
    ("answered_by") but isn't part of this, so that such a switch doesn't
    change results nobody asked to redo.

    *rag_options* (v2 with RAG on) are the request's RAG settings.
    """
    parts: Dict[str, Any] = {
        "pipeline": pipeline,
        "version": PIPELINE_VERSION,
        "model": _canonical_model(_pkg.describe_active_model()),
        "prompts": [EXTRACTION_PROMPT, condition_disambiguation.DISAMBIGUATION_PROMPT],
        "settings": {name: getattr(config, name, None) for name in _ANSWER_SETTINGS},
        "disambiguation": condition_disambiguation.enabled(),
        "embedding": (
            [
                os.getenv("CONDITION_EMBEDDING_MODEL", embedding_match.DEFAULT_MODEL),
                embedding_match.threshold(),
            ]
            if embedding_match.enabled()
            else None
        ),
        "grounding": os.getenv("GROUNDING_BACKEND_MODE", "chain").strip().lower(),
        "vocabulary": get_vocabulary().terms(),
    }
    if rag_options is not None:
        parts["rag"] = {
            "options": rag_options,
            "model": _rag_model(),
            "settings": {name: getattr(config, name, None) for name in _RAG_SETTINGS},
        }
    return _sha256(parts)


# ---------------------------------------------------------------------------
# One analysis per paper at a time
# ---------------------------------------------------------------------------

_locks: "WeakValueDictionary[Tuple[str, str], asyncio.Lock]" = WeakValueDictionary()


def paper_lock(pipeline: str, pmid: str) -> asyncio.Lock:
    """Held while a paper is analysed, so a second request made meanwhile gets
    the first one's stored result instead of its own, different, LLM answer."""
    key = (pipeline, str(pmid))
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


# ---------------------------------------------------------------------------
# What is recorded with a result
# ---------------------------------------------------------------------------


def coverage_metadata(texts: Dict[str, Any]) -> Dict[str, str]:
    """The cache-metadata entries describing how much of the paper was read.

    Read from the attributes of data_retrieval.AnalysisTexts; a plain dict
    (mocked or older retriever) has none and counts as complete.
    """
    return {
        "full_text_status": str(getattr(texts, "full_text_status", "") or ""),
        "full_text_error": str(getattr(texts, "full_text_error", "") or ""),
    }


def provenance_metadata(
    analysis_text: str, payload: Dict[str, Any], failures: List[str]
) -> Dict[str, Any]:
    """What a later retry needs: the LLM's answer, a hash of the text it was
    given, and what went wrong."""
    answer = {k: v for k, v in payload.items() if not k.startswith("_")}
    return {
        "text_sha256": _sha256(analysis_text),
        "llm_payload": answer,
        "answered_by": payload.get("_answered_by"),
        "failures": sorted(failures),
        # A JSON object without a single field we asked for is not the model
        # saying "none of these are in the paper".
        "empty_answer": not any(key.endswith("_raw") for key in answer),
    }


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _metadata(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    metadata = (row or {}).get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _failures(row: Optional[Dict[str, Any]]) -> List[str]:
    return list(_metadata(row).get("failures") or [])


def is_incomplete(row: Optional[Dict[str, Any]]) -> bool:
    metadata = _metadata(row)
    return bool(
        metadata.get("full_text_status") == FULLTEXT_FAILED
        or metadata.get("failures")
        or metadata.get("empty_answer")
    )


def find(
    cache_manager: Any, pmid: str, pipeline: str, key: str
) -> Optional[Dict[str, Any]]:
    """The stored row for this paper and fingerprint, else (v1) an older row
    without a fingerprint that the same model made."""
    row = cache_manager.get_analysis_result(pmid, fingerprint=key)
    if row or pipeline != PIPELINE_V1:
        return row or None
    row = cache_manager.get_analysis_result(pmid)
    if not row or "rag_enabled" in (row.get("analysis_data") or {}):
        return None  # nothing, or v2's: the two used to share this table
    made_by = row.get("source")
    if made_by and _canonical_model(made_by) != _canonical_model(
        _pkg.describe_active_model()
    ):
        return None
    return row


def _is_fresh(cache_manager: Any, row: Dict[str, Any], hours: float) -> bool:
    return bool(
        cache_manager.is_cache_valid(row.get("timestamp", ""), max_age_hours=hours)
    )


def has_answer(row: Optional[Dict[str, Any]]) -> bool:
    """True if the row holds an LLM answer. In an old row, which doesn't say
    what the LLM replied, at least one field must have been found."""
    if (row or {}).get("fingerprint"):
        return not _metadata(row).get("empty_answer")
    analysis = (row or {}).get("analysis_data") or {}
    return analysis.get(
        "extraction_source", "llm"
    ) == "llm" and not _is_low_quality_cached_result(analysis)


def is_reusable(cache_manager: Any, row: Dict[str, Any]) -> bool:
    """Serve it as is? Finished results always, incomplete and old ones only
    while fresh."""
    if is_incomplete(row):
        return _is_fresh(cache_manager, row, config.INCOMPLETE_CACHE_VALIDITY_HOURS)
    if row.get("fingerprint"):
        return True
    return has_answer(row) and _is_fresh(
        cache_manager, row, config.CACHE_VALIDITY_HOURS
    )


def is_fallback(cache_manager: Any, row: Dict[str, Any]) -> bool:
    """Worth returning if analysing the paper again gets nowhere?"""
    return bool(row.get("fingerprint")) or _is_fresh(
        cache_manager, row, config.CACHE_VALIDITY_HOURS
    )


def stored_answer(row: Optional[Dict[str, Any]], analysis_text: str) -> Dict[str, Any]:
    """The LLM's stored answer, as _extract_payload_with_retry() returned it,
    if it was given this same text, else {}."""
    metadata = _metadata(row)
    if metadata.get("empty_answer") or metadata.get("text_sha256") != _sha256(
        analysis_text
    ):
        return {}
    answer = metadata.get("llm_payload")
    if not answer:
        return {}
    return {
        **answer,
        "_source": "llm",
        "_answered_by": metadata.get("answered_by"),
    }


def lookups_failed(row: Optional[Dict[str, Any]]) -> bool:
    return bool(_failures(row))


def rag_failed(row: Optional[Dict[str, Any]]) -> bool:
    return RAG_FAILURE in _failures(row)


async def serve(row: Dict[str, Any], pmid: str) -> Dict[str, Any]:
    """The stored result, with ``in_bugsigdb`` as of now."""
    result = dict(row.get("analysis_data") or {})
    stored = bool(result.get("in_bugsigdb"))

    def current() -> bool:
        if _pkg.is_in_bugsigdb(pmid):
            return True
        # "No" means nothing while the BugSigDB export can't be loaded.
        if bugsigdb_check.export_loaded():
            return False
        return stored

    # In a thread: this may download the export.
    now = await asyncio.to_thread(current)
    if now != stored:
        result["in_bugsigdb"] = now
    return result


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def confirm_text(
    cache_manager: Any, pmid: str, row: Dict[str, Any], texts: Dict[str, Any]
) -> None:
    """A retry read the same text as before. If the full-text fetch worked
    this time, there is none to be had and the stored result is final."""
    coverage = coverage_metadata(texts)
    if coverage["full_text_status"] == FULLTEXT_FAILED:
        return
    cache_manager.store_analysis_result(
        pmid=pmid,
        analysis_data=row["analysis_data"],
        metadata={**_metadata(row), **coverage},
        source=row.get("source", ""),
        confidence=row.get("confidence") or 0.0,
        fingerprint=row["fingerprint"],
        pipeline=row.get("pipeline", ""),
    )


def should_store(
    cache_manager: Any, pmid: str, key: str, metadata: Dict[str, Any]
) -> bool:
    """False if an incomplete result would replace a finished one (e.g. a
    refresh=true request during a PMC outage)."""
    if not is_incomplete({"metadata": metadata}):
        return True
    existing = cache_manager.get_analysis_result(pmid, fingerprint=key)
    return not existing or is_incomplete(existing)
