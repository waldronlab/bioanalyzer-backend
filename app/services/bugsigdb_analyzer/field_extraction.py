"""
Turning raw LLM/heuristic payloads into normalized field results: FieldDict
builders, cache-quality checks, JSON/heuristic parsers, postprocessing
fixes, LLM-driven structured-metadata extraction, and differential
abundance detection.
"""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import app.services.bugsigdb_analyzer as _pkg
from app.normalization.body_site import normalize_body_site
from app.normalization.condition import normalize_condition
from app.normalization.grounding import TIER_AUTO, TIER_REVIEW, tier_for
from app.normalization.host_species import normalize_host_species
from app.normalization.region_category import body_region, condition_category
from app.normalization.sample_size import normalize_sample_size
from app.normalization.sequencing_type import normalize_sequencing_type
from app.normalization.types import NormalizedTerm
from app.utils.config import ANALYSIS_TIMEOUT
from app.utils.credential_masking import mask_exception_message

from .constants import EXTRACTION_PROMPT, FIELD_KEYS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared disease-phrase regex (used by both the heuristic fallback and
# _postprocess_field_results, so the two don't drift apart in coverage).
#
# Tries "patients with X"-style phrasing first, then "X patients"-style
# (disease name before the noun, e.g. "colorectal cancer patients") - a
# benchmark against BugSigDB's real curated corpus (see
# docs/BUGSIGDB_ACCURACY_BENCHMARK.md) found the single-pattern version
# missed most disease-before-noun phrasing, silently falling through to a
# short generic keyword list ("cancer", "diabetes", ...) that discarded the
# actual subtype the paper studied.
# ---------------------------------------------------------------------------

_DISEASE_SUFFIX = r"(?:syndrome|disease|disorder|infection|cancer|carcinoma|diabetes|colitis|arthritis)"
# A single word (letters/digits/internal hyphens only - no spaces).
_WORD = r"[a-z0-9][a-z0-9\-]*"
# Common non-disease-modifier words explicitly excluded from the "filler"
# slot below. A word-count bound alone (e.g. up to 4 filler words) isn't
# enough: re.search takes the leftmost starting position that satisfies the
# whole pattern, so "gut microbiota in colorectal cancer patients" would
# still match starting at "gut" (4 filler words, within any cap {0,4}+),
# capturing the unrelated preceding clause instead of just "colorectal
# cancer". Rejecting stopwords/prepositions/study-jargon from filler slots
# forces the match to start immediately before the real modifier word(s).
_STOPWORDS = (
    r"in|of|was|is|were|are|the|a|an|with|from|and|or|to|for|at|on|by|"
    r"this|that|these|those|study|studies|during|among|our|we|showed|had|"
    r"recruited|collected|enrolled|included|examined|analyzed|analysed|"
    r"compared|studied|obtained|identified|selected|screened"
)
_FILLER = rf"(?!(?:{_STOPWORDS})\b){_WORD}"
_DISEASE_PHRASE_PATTERNS = (
    re.compile(
        rf"\b(?:patients?|individuals?|subjects?)\s+(?:with|diagnosed with|suffering from)\s+"
        rf"((?:{_FILLER}\s+){{0,3}}{_DISEASE_SUFFIX})\b"
    ),
    re.compile(rf"\b((?:{_FILLER}\s+){{0,3}}{_DISEASE_SUFFIX})\s+patients?\b"),
)


def _find_disease_phrase(lower_text: str) -> Optional[str]:
    """Find the most specific disease/condition phrase in already-lowercased
    text, trying 'patients with X' style first, then 'X patients' style."""
    for pattern in _DISEASE_PHRASE_PATTERNS:
        m = pattern.search(lower_text)
        if m:
            return m.group(1).strip()
    return None


# ---------------------------------------------------------------------------
# Field provenance and the trust gate on the "auto" tier
# ---------------------------------------------------------------------------

# field["source"]: where a field's value came from. "auto" (no curator review)
# is only ever earned by an LLM extraction backed by evidence - see
# _apply_condition_evidence_gate.
SOURCE_LLM = "llm"
SOURCE_HEURISTIC = "heuristic"  # _heuristic_payload_from_text regex fallback
SOURCE_REGEX = "regex"  # _postprocess_field_results deterministic override

# A count in free text, keeping the original 5-digit cap: "1,234".."99,999"
# with a thousands separator, or up to 5 plain digits. Larger comma numbers
# (population/GWAS cohorts such as "n = 129,155") behave exactly as before.
_COUNT_PATTERN = r"(\d{1,2},\d{3}(?![,\d])|\d{1,5})"

_HUMAN_TAXON = "NCBITaxon:9606"
# Words that suggest a human study. Several ("controls", "subjects") are
# species-ambiguous, so callers check explicit animal mentions as well.
_HUMAN_CUE_RE = re.compile(
    r"\b(?:humans?|men|women|participants?|subjects?|volunteers?|patients?"
    r"|athletes?|controls?)\b"
)
# Naming a non-human host blocks the "assume human" override in
# _postprocess_field_results. Only mouse/rat used to block it, so a zebrafish,
# piglet or macaque study whose host the LLM missed, and whose text mentions a
# "control group", was recorded as Homo sapiens. The list is limited to terms
# that almost always name the animal being studied. Food and pet nouns
# ("chicken", "pigs", "cow's milk", "dogs", "cats") and words common in human
# papers ("murine models", "swine flu") are left out on purpose: blocking the
# override there would lose recall on human studies.
_NON_HUMAN_HOST_RE = re.compile(
    r"\b(?:mouse|mice|rats?|mus\s+musculus|rattus\s+norvegicus"
    r"|zebrafish|danio\s+rerio|piglets?|sus\s+scrofa|gallus\s+gallus"
    r"|broilers?|rabbits|oryctolagus\s+cuniculus|macaques?|rhesus\s+monkeys?"
    r"|non-?human\s+primates?|marmosets?|hamsters?|guinea\s+pigs?|ferrets?"
    r"|drosophila|c\.\s*elegans|caenorhabditis)\b"
)

# Below this self-reported condition_confidence (see EXTRACTION_PROMPT: 0.4 =
# ambiguous, 0.2 = guessed) the condition is never auto-accepted.
MIN_AUTO_CONDITION_CONFIDENCE = 0.5
# The prompt asks for <= 200 characters; leave slack for the section prefix
# and models that overshoot, but keep a runaway answer out of the results.
_EVIDENCE_MAX_CHARS = 300

# Qualifiers the prompt tells the model to DROP from a disease name
# ("severe periodontitis" -> "periodontitis"). The post-LLM regex override
# must not add them back by treating "severe X" as "a more specific X".
# "chronic"/"acute" are deliberately absent: they are often part of the
# disease entity itself.
_DISEASE_QUALIFIER_WORDS = frozenset(
    {
        "severe",
        "mild",
        "moderate",
        "refractory",
        "active",
        "inactive",
        "quiescent",
        "early",
        "late",
        "onset",
        "advanced",
        "stage",
        "grade",
        "drug",
        "treatment",
        "therapy",
        "multidrug",
        "resistant",
        "resistance",
        "generalized",
        "generalised",
        "localized",
        "localised",
        "recurrent",
        "persistent",
        "uncomplicated",
        "complicated",
    }
)


def _only_adds_qualifiers(current_value: str, new_phrase: str) -> bool:
    """True when *new_phrase* is *current_value* plus only severity/stage/
    resistance/activity qualifiers (e.g. "periodontitis" -> "severe
    periodontitis") - i.e. not a genuinely more specific disease entity."""
    current = set(current_value.casefold().replace("-", " ").split())
    extra = [
        w for w in new_phrase.casefold().replace("-", " ").split() if w not in current
    ]
    if not extra:
        return True
    staged = "stage" in extra or "grade" in extra
    return all(
        w in _DISEASE_QUALIFIER_WORDS
        or (staged and re.fullmatch(r"[ivx]+|\d+[a-c]?", w) is not None)
        for w in extra
    )


def _cap_tier_at_review(field: Dict[str, Any]) -> None:
    """Never let *field* skip curator review."""
    if field.get("mapping_tier") == TIER_AUTO:
        field["mapping_tier"] = TIER_REVIEW


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_unit_float(value: Any) -> Optional[float]:
    """A float in [0, 1], or None for a missing/invalid value."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return max(0.0, min(1.0, number))


def _condition_list(payload: Dict[str, Any]) -> List[str]:
    """The LLM's "conditions" list (most important first) as plain, de-duplicated
    strings, with condition_raw first if the model left it out of the list."""
    raw_list = payload.get("conditions")
    if isinstance(raw_list, str):
        raw_list = [raw_list]
    if not isinstance(raw_list, list):
        raw_list = []
    out: List[str] = []
    seen = set()
    primary = _clean_str(payload.get("condition_raw"))
    for item in ([primary] if primary else []) + raw_list:
        text = _clean_str(item)
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out


def _apply_condition_evidence_gate(
    condition: Dict[str, Any], payload: Dict[str, Any], conditions: List[str]
) -> None:
    """Attach the LLM's comparison/evidence/confidence to the condition field
    and cap its tier at "review" unless the extraction is backed by a quoted
    evidence sentence and a confidence >= MIN_AUTO_CONDITION_CONFIDENCE.

    Every key is optional in the payload: a model (or an older cached payload)
    that omits them yields empty values and a "review" cap, never an error.
    """
    evidence = _clean_str(payload.get("condition_evidence"))
    if len(evidence) > _EVIDENCE_MAX_CHARS:
        evidence = evidence[: _EVIDENCE_MAX_CHARS - 3].rstrip() + "..."
    llm_confidence = _parse_unit_float(payload.get("condition_confidence"))
    condition["comparison"] = _clean_str(payload.get("condition_comparison"))
    condition["evidence"] = evidence
    condition["alternatives"] = list(conditions)
    condition["llm_confidence"] = llm_confidence
    if (
        not evidence
        or llm_confidence is None
        or llm_confidence < MIN_AUTO_CONDITION_CONFIDENCE
    ):
        _cap_tier_at_review(condition)


# ---------------------------------------------------------------------------
# Search tags (every normalized term a paper could be found by)
# ---------------------------------------------------------------------------

_TAG_SPLIT_RE = re.compile(r"[,;]")
_AND_SPLIT_RE = re.compile(r"\s+and\s+", re.IGNORECASE)
_MIN_SECONDARY_TAG_CONFIDENCE = 0.5


# Positional/size modifiers that can open a coordinated phrase ("small and
# large intestine"); any other single word before " and " starts a new term.
_PHRASE_MODIFIERS = frozenset(
    {
        "small",
        "large",
        "upper",
        "lower",
        "proximal",
        "distal",
        "left",
        "right",
        "anterior",
        "posterior",
        "inner",
        "outer",
    }
)
# Safety bound on secondary values normalised per field (cost, not recall:
# past runs never exceeded 6 tags per field).
_MAX_SECONDARY_TAG_PIECES = 5


def _split_multi_value(raw: Any) -> List[str]:
    """Split "a and b, c; d" into trimmed, non-empty pieces. A positional/size
    modifier before " and " followed by a multi-word right side ("small and
    large intestine") is one phrase; every other " and " separates terms
    ("gut and oral cavity")."""
    text = _clean_str(raw)
    if not text:
        return []
    out: List[str] = []
    for chunk in _TAG_SPLIT_RE.split(text):
        parts = [p.strip() for p in _AND_SPLIT_RE.split(chunk) if p.strip()]
        i = 0
        while i < len(parts):
            if (
                i + 1 < len(parts)
                and parts[i].lower() in _PHRASE_MODIFIERS
                and len(parts[i + 1].split()) > 1
            ):
                out.append(f"{parts[i]} and {parts[i + 1]}")
                i += 2
            else:
                out.append(parts[i])
                i += 1
    return out


def _append_tag(tags: List[Dict[str, Any]], label: Any, ontology_id: Any) -> None:
    """Add a tag unless empty or a duplicate (by ID, else by lowercased label)."""
    label = _clean_str(label)
    oid = _clean_str(ontology_id)
    if not label and not oid:
        return
    for t in tags:
        if oid and t["ontology_id"]:
            if t["ontology_id"].casefold() == oid.casefold():
                return
        elif (
            not oid
            and not t["ontology_id"]
            and t["label"].casefold() == label.casefold()
        ):
            return
    tags.append({"label": label, "ontology_id": oid})


# Coarse search level attached to each tag, per field: body-site tags get
# "region", condition tags get "category" (None when the tag maps to none).
_COARSE_LEVELS = {
    "body_site": ("region", body_region),
    "condition": ("category", condition_category),
}


def _add_coarse_levels(tags: List[Dict[str, Any]], field_key: str) -> None:
    """Set tag["region"] / tag["category"] in place (body_site / condition
    tags only; other fields are left as they are). Offline table lookup and
    keyword rules - see app.normalization.region_category."""
    level = _COARSE_LEVELS.get(field_key)
    if level is None:
        return
    key, mapper = level
    for tag in tags:
        try:
            tag[key] = mapper(tag.get("label") or "", tag.get("ontology_id") or "")
        except Exception as e:
            logger.warning("Coarse-level mapping failed: %s", mask_exception_message(e))
            tag[key] = None


def _tag_key(label: Any, ontology_id: Any) -> str:
    oid = _clean_str(ontology_id)
    return oid.casefold() if oid else "label:" + _clean_str(label).casefold()


_FAILED = object()  # sentinel: the normalizer raised for this piece


def _build_search_tags(
    primary: Dict[str, Any],
    pieces: List[str],
    normalizer: Any,
    raw_input: Any = "",
    primary_extra: Optional[Tuple[str, str]] = None,
) -> Tuple[List[Dict[str, str]], set]:
    """(tags, secondary_keys): the primary (value/ontology_id) first, then
    *primary_extra* (the primary's pre-snap grounded term, a (label, id) pair),
    then each piece normalized with *normalizer* (followed by that term's own
    `pre_snap`, if any). Never raises. No LLM call is made (the normalizers
    use local vocab, OLS and embeddings only). A piece equal to *raw_input*
    (the text the primary was normalized from) is not normalized again.
    ABSENT secondary terms (empty / "not reported") are skipped. A piece
    whose normalization fails, or whose ontology mapping is below 0.5
    confidence, is kept as a free-text tag (the piece itself, no ID) rather
    than dropped, so a text search still finds it. secondary_keys holds the
    tag keys that secondary pieces produced themselves (used to keep a tag
    the primary alone didn't earn)."""
    tags: List[Dict[str, str]] = []
    has_primary = primary.get("status") != "ABSENT"
    if has_primary:
        _append_tag(tags, primary.get("value"), primary.get("ontology_id"))
        if primary_extra:
            _append_tag(tags, primary_extra[0], primary_extra[1])
    skip_raw = _clean_str(raw_input).casefold()
    secondary_keys: set = set()
    primary_raw = _clean_str(primary.get("raw")).casefold()
    unique_pieces: List[str] = []
    seen_raw = {skip_raw, primary_raw} - {""}
    for piece in pieces:
        folded = piece.casefold()
        if folded in seen_raw:
            continue
        seen_raw.add(folded)
        unique_pieces.append(piece)
    for piece in unique_pieces[:_MAX_SECONDARY_TAG_PIECES]:
        try:
            term = normalizer(piece)
        except Exception as e:
            logger.warning(
                "Search-tag normalization failed: %s", mask_exception_message(e)
            )
            term = _FAILED
        if term is not _FAILED and not isinstance(term, NormalizedTerm):
            continue
        if term is not _FAILED and term.status == "ABSENT":
            continue
        if term is _FAILED or (
            float(term.mapping_confidence or 0.0) < _MIN_SECONDARY_TAG_CONFIDENCE
        ):
            # No usable ontology mapping: keep the paper's own words.
            secondary_keys.add(_tag_key(piece, ""))
            _append_tag(tags, piece, "")
            continue
        secondary_keys.add(_tag_key(term.label, term.ontology_id))
        _append_tag(tags, term.label, term.ontology_id)
        pre = getattr(term, "pre_snap", None)
        if pre:
            secondary_keys.add(_tag_key(pre[0], pre[1]))
            _append_tag(tags, pre[0], pre[1])
    return tags, secondary_keys


def _attach_search_tags(
    field: Dict[str, Any],
    pieces: List[str],
    normalizer: Any,
    raw_input: Any,
    primary_extra: Optional[Tuple[str, str]] = None,
    field_key: str = "",
) -> None:
    """Set field["tags"] (with each tag's coarse level for *field_key*, see
    `_add_coarse_levels`), and a private "_primary_tag" record that
    `_refresh_primary_tag` consumes (and removes) once the final primary is
    known."""
    tags, secondary_keys = _build_search_tags(
        field, pieces, normalizer, raw_input, primary_extra
    )
    _add_coarse_levels(tags, field_key)
    field["tags"] = tags
    if field.get("status") != "ABSENT":
        key = _tag_key(field.get("value"), field.get("ontology_id"))
        extra_key = _tag_key(*primary_extra) if primary_extra else None
        field["_primary_tag"] = {
            "key": key,
            "independent": key in secondary_keys,
            "extra_key": extra_key,
            "extra_independent": extra_key in secondary_keys,
        }


def _refresh_primary_tag(field: Any, field_key: str = "") -> None:
    """Re-put the field's current primary value first in field["tags"], after
    postprocessing/disambiguation may have changed it. No normalization. If the
    primary changed, the rejected original primary is dropped from the tags
    unless another entry independently produced the same term, or it had no
    ontology ID (free text is the paper's own wording and stays searchable).
    Coarse levels are recomputed for *field_key* (see `_add_coarse_levels`)."""
    if not isinstance(field, dict):
        return
    original = field.pop("_primary_tag", None)
    if "tags" not in field:
        return
    final_key = _tag_key(field.get("value"), field.get("ontology_id"))
    # Only the rejected primary itself is dropped; its pre-snap term is the
    # paper's own grounded term and stays (keep-both).
    drop = set()
    if (
        isinstance(original, dict)
        and original.get("key") != final_key
        and not original.get("independent")
        and not str(original.get("key") or "").startswith("label:")
    ):
        drop.add(original.get("key"))
    if not field_key:
        # Older callers: keep whichever coarse level the tags already carry.
        old_tags = [t for t in field.get("tags") or [] if isinstance(t, dict)]
        for candidate, (level_key, _mapper) in _COARSE_LEVELS.items():
            if any(level_key in t for t in old_tags):
                field_key = candidate
    tags: List[Dict[str, str]] = []
    if field.get("status") != "ABSENT":
        _append_tag(tags, field.get("value"), field.get("ontology_id"))
    for t in field.get("tags") or []:
        if _tag_key(t.get("label"), t.get("ontology_id")) in drop:
            continue
        _append_tag(tags, t.get("label"), t.get("ontology_id"))
    _add_coarse_levels(tags, field_key)
    field["tags"] = tags


# ---------------------------------------------------------------------------
# FieldResult builders
# ---------------------------------------------------------------------------


def _build_field_result(
    value: Any,
    status: str,
    confidence: Optional[float] = None,
    *,
    ontology_id: str = "",
    mapping_confidence: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Build the canonical FieldDict stored under result['fields'][key].

    Keys and semantics must never be renamed without updating data.R.
    """
    if confidence is None:
        confidence = (
            0.85
            if status == "PRESENT"
            else (0.65 if status == "PARTIALLY_PRESENT" else 0.0)
        )
    map_conf = (
        float(mapping_confidence)
        if mapping_confidence is not None
        else float(confidence)
    )
    return {
        "value": "" if status == "ABSENT" else ("" if value is None else str(value)),
        "status": status,
        "confidence": float(confidence),
        "ontology_id": ontology_id or "",
        "mapping_confidence": map_conf,
        "reason_if_missing": (
            "" if status != "ABSENT" else "Information not found in the paper"
        ),
        "mapping_tier": "none",
        "mapping_candidates": [],
    }


def _build_field_result_from_term(term: Any) -> Dict[str, Any]:
    """Build a FieldDict from a NormalizedTerm.

    Includes a `raw` key holding the pre-normalization text (currently
    populated only by normalize_sequencing_type, e.g. when a stated method
    has no BugSigDB value and the label is left blank) so the original
    wording isn't lost.
    """
    if not isinstance(term, NormalizedTerm):
        raise TypeError("expected NormalizedTerm")
    conf = (
        0.85
        if term.status == "PRESENT"
        else (0.65 if term.status == "PARTIALLY_PRESENT" else 0.0)
    )
    result = _build_field_result(
        term.label,
        term.status,
        confidence=conf,
        ontology_id=term.ontology_id,
        mapping_confidence=term.mapping_confidence,
    )
    result["raw"] = term.raw
    tier = tier_for(term)
    result["mapping_tier"] = tier
    result["mapping_candidates"] = (
        [{"label": label, "ontology_id": oid} for label, oid in term.candidates]
        if tier != TIER_AUTO
        else []
    )
    return result


# ---------------------------------------------------------------------------
# Cache quality check
# ---------------------------------------------------------------------------


def _is_low_quality_cached_result(analysis_data: Dict[str, Any]) -> bool:
    """Return True when every essential field in a cached result is ABSENT."""
    fields = analysis_data.get("fields") if isinstance(analysis_data, dict) else None
    if not isinstance(fields, dict) or not fields:
        return True
    for key in FIELD_KEYS:
        field = fields.get(key)
        if not isinstance(field, dict):
            return False
        if str(field.get("status", "")).upper() != "ABSENT":
            return False
    return True


# ---------------------------------------------------------------------------
# JSON / heuristic parsers
# ---------------------------------------------------------------------------


def _parse_json_object(raw_text: str) -> Dict[str, Any]:
    """The first JSON *object* in an LLM reply, or {} if there is none.

    Only a dict counts. `json.loads` happily returns a list, string or number
    for replies like `[{...}]`, `"n/a"` or `42`; the callers index the result
    as a dict (`payload["_source"] = ...`), so those used to raise TypeError
    and lose the whole paper instead of retrying / falling back.
    """
    if not raw_text:
        return {}
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = raw_text.find("{")
    end = raw_text.rfind("}") + 1
    if start != -1 and end > start:
        try:
            parsed = json.loads(raw_text[start:end])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    # A fenced block, for replies with stray braces outside the fence.
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw_text, flags=re.S)
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _coerce_raw_text(value: Any, *, first_only: bool = False) -> Optional[str]:
    """Coerce an LLM `*_raw` value to the string the normalizers expect.

    The prompt asks for strings, but JSON mode does not stop a model returning
    a list (["human", "mouse"]), a number or a bool. The normalizers call
    str methods on the value, so those raised TypeError and lost the paper.
    Lists follow the prompt's own rules: joined with " and " (multiple
    species/sites/methods), or the first entry when `first_only` (condition_raw
    is conditions[0]). Bools/dicts carry no usable value and become None.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool) or isinstance(value, dict):
        return None
    if isinstance(value, (list, tuple)):
        items = [
            str(v).strip()
            for v in value
            if v is not None
            and not isinstance(v, (bool, dict, list))
            and str(v).strip()
        ]
        if not items:
            return None
        return items[0] if first_only else " and ".join(items)
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _heuristic_payload_from_text(text: str) -> Dict[str, Any]:
    """Best-effort field extraction when the LLM returns invalid/empty JSON."""
    t = (text or "").strip()
    if not t:
        return {}
    lower = t.lower()

    # Check explicit animal mentions first: "controls"/"subjects"/etc. below
    # are weak, species-ambiguous cues (animal studies use "controls" too,
    # e.g. "wild-type controls") - checking them first via if/elif would let
    # them mask an explicit "mice"/"rats" mention elsewhere in the same text.
    host_species_raw = None
    if re.search(r"\b(mouse|mice)\b", lower):
        host_species_raw = "mouse"
    elif re.search(r"\b(rat|rats)\b", lower):
        host_species_raw = "rat"
    elif _HUMAN_CUE_RE.search(lower):
        host_species_raw = "human"

    body_site_raw = None
    if re.search(r"\b(fecal|faecal|feces|faeces|stool)\b", lower):
        body_site_raw = "fecal samples"
    elif re.search(r"\b(oral|saliva|salivary)\b", lower):
        body_site_raw = "oral"
    elif re.search(r"\b(skin|dermal|cutaneous)\b", lower):
        body_site_raw = "skin"

    condition_raw = _find_disease_phrase(lower)
    if not condition_raw:
        # Try a real (if generic) disease keyword before falling back to
        # "healthy" - a text mentioning both "healthy controls" and
        # "parkinson" is a disease-vs-healthy-comparator study, and the
        # disease name is what should be extracted, not the comparator.
        for term in [
            "kostmann syndrome",
            "obesity",
            "diabetes",
            "cancer",
            "ibd",
            "crohn",
            "ulcerative colitis",
            "parkinson",
            "alzheimer",
        ]:
            if term in lower:
                condition_raw = term
                break
        if not condition_raw and re.search(
            r"\b(healthy controls?|healthy sedentary)\b", lower
        ):
            condition_raw = "healthy"

    sequencing_type_raw = None
    if "16s" in lower:
        sequencing_type_raw = "16S rRNA gene sequencing"
    elif "shotgun" in lower or "metagenomic" in lower:
        sequencing_type_raw = "shotgun metagenomics"
    elif re.search(r"\b18s\b", lower):
        sequencing_type_raw = "18S rRNA gene sequencing"
    elif re.search(r"\bITS[12]?\b", t) or "internal transcribed spacer" in lower:
        sequencing_type_raw = "ITS amplicon sequencing"
    elif re.search(r"\b(?:q|dd)pcr\b|\breal-time pcr\b", lower):
        sequencing_type_raw = "qPCR"
    elif "high-throughput sequencing" in lower:
        sequencing_type_raw = "high-throughput sequencing"
    elif "sequencing" in lower:
        sequencing_type_raw = "sequencing"

    sample_size_raw: Optional[int] = None
    # Thousands separators are part of the number: `\d{1,5}\b` alone read
    # "n = 1,234" as 1 and "1,234 participants" as 234.
    n_match = re.search(rf"\bn\s*=\s*{_COUNT_PATTERN}\b", lower)
    if n_match:
        sample_size_raw = int(n_match.group(1).replace(",", ""))
    else:
        mentions = [
            int(m.group(1).replace(",", ""))
            for m in re.finditer(
                rf"\b{_COUNT_PATTERN}\s+(?:participants?|subjects?|patients?|controls?|samples?|men|women)\b",
                lower,
            )
        ]
        if mentions:
            sample_size_raw = max(mentions)

    has_diff_abundance = bool(
        re.search(
            r"\b(significant(?:ly)?|differential(?:ly)?|enriched|depleted|p\s*[<=>]\s*0?\.\d+)\b",
            lower,
        )
    )
    return {
        "host_species_raw": host_species_raw,
        "body_site_raw": body_site_raw,
        "condition_raw": condition_raw,
        "sequencing_type_raw": sequencing_type_raw,
        "sample_size_raw": sample_size_raw,
        # Confidence must never be 0.0 while the boolean is True - both are
        # derived from the same match so they can't disagree (previously the
        # confidence regex lacked the boolean regex's "(?:ly)?"/enriched/
        # depleted alternatives, so e.g. "significantly enriched" set
        # has_differential_abundance=True with confidence=0.0).
        "has_differential_abundance": has_diff_abundance,
        "differential_abundance_confidence": 0.6 if has_diff_abundance else 0.0,
        "_source": "heuristic",
    }


def _build_curation_summary(field_results: Dict[str, Dict[str, Any]]) -> str:
    """Brief curator-facing summary from normalized field values."""
    parts: List[str] = []
    condition = field_results.get("condition", {})
    if condition.get("status") != "ABSENT" and condition.get("value"):
        parts.append(f"Condition: {condition['value']}.")
    host = field_results.get("host_species", {})
    body = field_results.get("body_site", {})
    if host.get("status") != "ABSENT" and host.get("value"):
        parts.append(f"Host: {host['value']}.")
    if body.get("status") != "ABSENT" and body.get("value"):
        parts.append(f"Body site: {body['value']}.")
    return " ".join(parts).strip()


def _postprocess_field_results(
    field_results: Dict[str, Dict[str, Any]],
    analysis_text: str,
) -> Dict[str, Dict[str, Any]]:
    """Apply deterministic fixes for obvious extraction misses."""
    text = (analysis_text or "").lower()
    out = dict(field_results or {})

    # --- host_species: if ABSENT but text clearly mentions humans, patch it ---
    # The human-cue regex includes weak, species-ambiguous words ("controls",
    # "subjects") that animal studies use too (e.g. "wild-type controls") -
    # require the absence of an explicit animal mention before assuming human,
    # so a mouse/rat study whose host_species the LLM missed doesn't get
    # force-corrected to "Homo sapiens".
    host = dict(out.get("host_species") or {})
    if (
        host.get("status") == "ABSENT"
        and _HUMAN_CUE_RE.search(text)
        and not _NON_HUMAN_HOST_RE.search(text)
    ):
        host.update(
            {
                "value": "Homo sapiens",
                "status": "PRESENT",
                "ontology_id": _HUMAN_TAXON,
                "mapping_confidence": 1.0,
                "confidence": max(float(host.get("confidence", 0.0) or 0.0), 0.75),
                "reason_if_missing": "",
                "source": SOURCE_REGEX,
                # A regex guess, so capped at "review" like the condition
                # override below. Keeping the ABSENT field's "none" tier showed
                # a grounded NCBITaxon ID as UNGROUNDED.
                "mapping_tier": TIER_REVIEW,
            }
        )
        out["host_species"] = host

    # --- condition: if text names a (more specific) disease, normalise it ---
    condition = dict(out.get("condition") or {})
    disease = _find_disease_phrase(text)
    if disease:
        current_value = str(condition.get("value") or "").strip()
        # Fill a gap (ABSENT) outright; only overwrite an existing value when
        # the newly found phrase is a more specific version of it ("cancer" ->
        # "colorectal cancer"). Being merely longer isn't enough: BugSigDB's
        # Condition is the factor the compared groups differ by, which is
        # often not a disease ("Diet", "Delivery method"), and an unrelated
        # "patients with X" phrase anywhere in the paper used to overwrite it.
        #
        # Adding only a severity/stage/resistance/activity qualifier is not
        # "more specific" in BugSigDB's sense: curators record the disease
        # entity ("periodontitis", not "severe periodontitis"), and the
        # extraction prompt tells the LLM to drop such qualifiers.
        should_apply = condition.get("status") == "ABSENT" or (
            len(disease) > len(current_value)
            and current_value.casefold() in disease.casefold()
            and not _only_adds_qualifiers(current_value, disease)
        )
        if should_apply:
            cond_term = normalize_condition(disease)
            if cond_term.status != "ABSENT":
                # mapping_tier/mapping_candidates must be recomputed for this
                # *new* ontology_id, not inherited from whatever term used to
                # be in this dict - otherwise a legitimately-earned "auto"
                # tier on the old ontology_id would silently carry over onto
                # a different ID that tier_for() never actually graded (the
                # same "auto" safety invariant this field guards elsewhere -
                # see app.normalization.grounding.tier_for).
                #
                # A regex phrase match never went through the LLM's
                # comparison/evidence step, so it is capped at "review" like
                # the heuristic fallback, and marked source="regex".
                tier = tier_for(cond_term)
                if tier == TIER_AUTO:
                    tier = TIER_REVIEW
                condition.update(
                    {
                        "value": cond_term.label,
                        "status": cond_term.status,
                        "ontology_id": cond_term.ontology_id,
                        "mapping_confidence": cond_term.mapping_confidence,
                        "confidence": max(
                            float(condition.get("confidence", 0.0) or 0.0), 0.75
                        ),
                        "reason_if_missing": "",
                        "mapping_tier": tier,
                        "mapping_candidates": (
                            [
                                {"label": label, "ontology_id": oid}
                                for label, oid in cond_term.candidates
                            ]
                            if tier != TIER_AUTO
                            else []
                        ),
                        "source": SOURCE_REGEX,
                    }
                )
                out["condition"] = condition

    return out


# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------


async def _extract_structured_metadata(
    *,
    context_text: str,
    title: str,
    journal: str,
    year: Any,
) -> Dict[str, Any]:
    unified_qa = _pkg.get_unified_qa()
    if unified_qa is None:
        return {}
    prompt = EXTRACTION_PROMPT.format(
        title=title or "",
        journal=journal or "",
        year=year if year is not None else "",
        paper_content=context_text or "",
    )
    chat_call = unified_qa.chat(prompt)
    response = (
        await asyncio.wait_for(chat_call, timeout=ANALYSIS_TIMEOUT)
        if asyncio.iscoroutine(chat_call)
        else chat_call
    )
    return _parse_json_object(response.get("text", ""))


def _field_results_from_unified_payload(
    payload: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """
    Map the unified-prompt JSON payload to the result['fields'] dict.

    Keys used here MUST match FIELD_KEYS and the column names expected by data.R.
    """
    source = (
        SOURCE_HEURISTIC if payload.get("_source") == SOURCE_HEURISTIC else SOURCE_LLM
    )
    # condition_raw is conditions[0] per the prompt; fall back to the list if
    # the model filled "conditions" but left condition_raw empty.
    conditions = _condition_list(payload)
    condition_raw = _coerce_raw_text(payload.get("condition_raw"), first_only=True)
    if not _clean_str(condition_raw) and conditions:
        condition_raw = conditions[0]

    host_term = normalize_host_species(
        _coerce_raw_text(payload.get("host_species_raw"))
    )
    body_term = normalize_body_site(_coerce_raw_text(payload.get("body_site_raw")))
    cond_term = normalize_condition(condition_raw)
    seq_term = normalize_sequencing_type(
        _coerce_raw_text(payload.get("sequencing_type_raw"))
    )
    samp_term = normalize_sample_size(_coerce_raw_text(payload.get("sample_size_raw")))

    field_results = {
        "host_species": _build_field_result_from_term(host_term),
        "body_site": _build_field_result_from_term(body_term),
        "condition": _build_field_result_from_term(cond_term),
        "sequencing_type": _build_field_result_from_term(seq_term),
        "sample_size": _build_field_result_from_term(samp_term),
    }
    for field in field_results.values():
        field["source"] = source

    _apply_condition_evidence_gate(field_results["condition"], payload, conditions)

    _attach_search_tags(
        field_results["condition"],
        conditions,
        normalize_condition,
        condition_raw,
        cond_term.pre_snap,
        field_key="condition",
    )
    for key, raw_key, normalizer in (
        ("host_species", "host_species_raw", normalize_host_species),
        ("body_site", "body_site_raw", normalize_body_site),
    ):
        _attach_search_tags(
            field_results[key],
            _split_multi_value(payload.get(raw_key)),
            normalizer,
            payload.get(raw_key),
            field_key=key,
        )

    # Heuristic payloads get a confidence cap — they are less reliable
    if source == SOURCE_HEURISTIC:
        for key in FIELD_KEYS:
            field = field_results.get(key, {})
            status = field.get("status")
            if status == "PRESENT":
                field["confidence"] = min(
                    float(field.get("confidence", 0.0) or 0.0), 0.75
                )
            elif status == "PARTIALLY_PRESENT":
                field["confidence"] = min(
                    float(field.get("confidence", 0.0) or 0.0), 0.60
                )
            # A regex keyword match never ran the LLM verification step that
            # the "auto" tier's whole premise depends on (see
            # app.normalization.grounding.tier_for) - a heuristic-sourced
            # field must never skip curator review just because its raw
            # guess happened to be an exact static-dict match.
            _cap_tier_at_review(field)

    return field_results


def _avg_confidence(field_results: Dict[str, Dict[str, Any]]) -> float:
    if not field_results:
        return 0.0
    values = [float(f.get("confidence", 0.0)) for f in field_results.values()]
    return sum(values) / len(values)


def _resolve_diff_abundance(
    payload: Dict[str, Any], fallback_text: str
) -> Tuple[bool, float]:
    try:
        has_da = bool(payload.get("has_differential_abundance", False))
        conf = max(
            0.0, min(1.0, float(payload.get("differential_abundance_confidence", 0.0)))
        )
        return has_da, conf
    except (TypeError, ValueError):
        return detect_differential_abundance(fallback_text)


def extract_year(pub_date_text: Any) -> Optional[int]:
    """Extract a 4-digit year from a publication-date string."""
    match = re.search(r"\b(19|20)\d{2}\b", str(pub_date_text))
    return int(match.group(0)) if match else None


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------


def create_empty_field_result(field_name: str) -> Dict:
    """Return a safe ABSENT FieldDict when extraction fails."""
    return {
        "value": None,
        "status": "ABSENT",
        "confidence": 0.0,
        "ontology_id": "",
        "mapping_confidence": 0.0,
        "reason_if_missing": "Analysis failed or timed out",
        "mapping_tier": "none",
        "mapping_candidates": [],
    }


def detect_differential_abundance(text: str) -> Tuple[bool, float]:
    """Heuristic detector for differential abundance signals in text."""
    if not text or not str(text).strip():
        return False, 0.0

    t = str(text).lower()

    strong_patterns = [
        r"\bdifferential(?:ly)? abundant\b",
        r"\bdifferential abundance\b",
        r"\bsignificant(?:ly)? (?:different|difference)\b",
        r"\benriched\b",
        r"\bdepleted\b",
        r"\bup-?regulated\b",
        r"\bdown-?regulated\b",
        r"\bfdr\b",
        r"\badjusted p(?:-|\s*)value\b",
    ]
    medium_patterns = [
        r"\bcompared to\b",
        r"\bversus\b|\bvs\.\b|\bvs\b",
        r"\bdifference(?:s)? in\b",
        r"\bassociated with\b",
        r"\bincrease(?:d)?\b|\bdecrease(?:d)?\b",
    ]
    weak_patterns = [
        r"\b(relative )?abundance\b",
        r"\bcomposition\b",
        r"\bdysbiosis\b",
        r"\b(beta|alpha) diversity\b",
        r"\bcommunity structure\b",
    ]

    def _count(patterns: List[str]) -> int:
        return sum(1 for p in patterns if re.search(p, t, re.IGNORECASE))

    strong = _count(strong_patterns)
    medium = _count(medium_patterns)
    weak = _count(weak_patterns)

    score = 0.0
    if strong:
        score = 0.75 + min(0.25, 0.08 * (strong - 1) + 0.05 * medium + 0.03 * weak)
    elif medium:
        score = 0.45 + min(0.35, 0.08 * (medium - 1) + 0.05 * weak)
    elif weak:
        score = min(0.35, 0.10 + 0.08 * weak)

    score = max(0.0, min(1.0, score))
    return score >= 0.6, float(score)
