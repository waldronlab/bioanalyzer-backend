"""Body site normalization aligned with UBERON labels and IDs."""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from app.normalization.local_lookup import local_lookup
from app.normalization.ols import ols_search
from app.normalization.text import normalize_lookup_text
from app.normalization.types import (
    LookupMatcher,
    NormalizedTerm,
    is_null_like,
    normalize_spelling,
)

BODY_SITE_LOOKUP: Dict[str, Tuple[str, str]] = {
    "small intestine": ("small intestine", "UBERON:0002108"),
    "large intestine": ("large intestine", "UBERON:0000059"),
    "oral cavity": ("oral cavity", "UBERON:0000167"),
    "feces": ("feces", "UBERON:0001988"),
    "fecal": ("feces", "UBERON:0001988"),
    "stool": ("feces", "UBERON:0001988"),
    # Tissue phrasings must be listed ahead of the "intestinal" specimen
    # alias below: LookupMatcher prefers the longest matching key, so these
    # win outright. A paper saying "intestinal biopsy" sampled tissue, not
    # stool, and BugSigDB curates that as its own value (UBERON:0000160) -
    # confirmed on PMIDs 26181352 and 35188868. The bare "intestinal" alias
    # stays pointed at feces on purpose; see the specimen-alias test.
    "intestinal biopsy": ("intestine", "UBERON:0000160"),
    "intestinal tissue": ("intestine", "UBERON:0000160"),
    "intestinal biopsies": ("intestine", "UBERON:0000160"),
    # "gut" names the digestive tract (an exact UBERON synonym of
    # UBERON:0001555, a value BugSigDB itself curates), not a specimen: it
    # used to map to feces, which turned every gut-tissue study into a stool
    # study. Searching the "gut" region still finds both.
    "gut": ("digestive tract", "UBERON:0001555"),
    "intestine": ("feces", "UBERON:0001988"),
    "intestinal": ("feces", "UBERON:0001988"),
    "colon": ("colon", "UBERON:0001155"),
    "colonic": ("colon", "UBERON:0001155"),
    "rectal": ("rectum", "UBERON:0001052"),
    "rectum": ("rectum", "UBERON:0001052"),
    "saliva": ("saliva", "UBERON:0001836"),
    "salivary": ("saliva", "UBERON:0001836"),
    # "oral", "mouth" and "dental" are sites, not saliva: they used to map to
    # saliva (UBERON:0001836), which mislabelled dental plaque, tongue and
    # mucosa studies. "oral"/"mouth" now name their own UBERON terms (both
    # BugSigDB values); "dental" has no key, so "dental plaque" and
    # "subgingival dental plaque" resolve to their own terms via the local
    # UBERON store.
    "oral": ("oral cavity", "UBERON:0000167"),
    "mouth": ("mouth", "UBERON:0000165"),
    "tongue": ("tongue", "UBERON:0001723"),
    "buccal": ("cheek", "UBERON:0001567"),
    "vagina": ("vagina", "UBERON:0000996"),
    "vaginal": ("vagina", "UBERON:0000996"),
    "cervical": ("uterine cervix", "UBERON:0000002"),
    "uterine": ("uterus", "UBERON:0000995"),
    "skin": ("skin", "UBERON:0002097"),
    "cutaneous": ("skin", "UBERON:0002097"),
    "dermal": ("skin", "UBERON:0002097"),
    "lung": ("lung", "UBERON:0002048"),
    "pulmonary": ("lung", "UBERON:0002048"),
    "bronchial": ("bronchus", "UBERON:0002185"),
    "nasal": ("nasal cavity", "UBERON:0001707"),
    "nasopharyngeal": ("nasopharynx", "UBERON:0001728"),
    "sputum": ("lung", "UBERON:0002048"),
    "blood": ("blood", "UBERON:0000178"),
    "serum": ("blood", "UBERON:0000178"),
    "plasma": ("blood", "UBERON:0000178"),
    "urine": ("urine", "UBERON:0001088"),
    "urinary": ("urinary bladder", "UBERON:0001255"),
    "bladder": ("urinary bladder", "UBERON:0001255"),
}


_MATCHER = LookupMatcher(BODY_SITE_LOOKUP)


_OVERRIDE_CONFIDENCE_FLOOR = 0.9


def _resolve_structure_override(
    raw_text: str, generic_ontology_id: str
) -> Optional[NormalizedTerm]:
    """When a static-dict key is the *only* match for `raw_text`, check
    whether the full raw text is actually naming a more specific real
    UBERON term that the shorter, more generic key steamrolled - e.g.
    "Ascending colon" contains "colon" (-> generic UBERON:0001155) but is
    itself a real, different, more specific UBERON term
    (`UBERON:0001156`); "Mucosa of oral region" contains "oral" (-> oral
    cavity) but is itself a real, more specific UBERON term
    (`UBERON:0003343`).

    Deliberately keyed off `local_lookup()` against the *complete* local
    UBERON store (thousands of real terms/synonyms) rather than hand-adding
    a dict key for every phrasing this might come up in - see
    docs/GROUNDING_ARCHITECTURE.md's 2026-08-09 semantic-hardening section
    for why "add more dictionary exceptions" was explicitly rejected as the
    general fix here (it only ever covers the specific phrasings someone
    happened to test).

    Applied unconditionally to every single static match, not a curated
    subset of "eligible" keys (an earlier version of this function - see
    git history / the semantic-hardening doc section - restricted this to
    a hand-picked `_OVERRIDABLE_GENERIC_KEYS` set; removed once an audit of
    every key in `BODY_SITE_LOOKUP` against the real local store confirmed
    the two guards below are sufficient on their own, and that the
    allowlist was only adding maintenance burden, not safety: every bare
    dict key's own local_lookup result is either the *same* CURIE as the
    dict already returns - guard 1 below makes that a no-op - or below the
    confidence ceiling - guard 2 below makes that a no-op too).

    Two guards, both required, both load-bearing:

    1. **Confidence must be at the local_lookup ceiling** (see
       `_OVERRIDE_CONFIDENCE_FLOOR`'s docstring for the real calibration
       evidence) - a weak/ambiguous/uncertain local match never overrides
       the existing default. This is also what keeps a *generic* input
       ("Colon" alone) from ever being pushed *toward* an over-specific
       guess: `local_lookup("colon")` resolves to the same generic
       `UBERON:0001155` the dict already returns, and even where a local
       match exists for a shorter/looser generic word ("skin" -> "zone of
       skin" at 0.85, "gut" -> "digestive tract" at 0.56) it lands below
       the ceiling and is correctly ignored - "deepest node always wins"
       is never this function's behavior; only "the input text itself
       names a different, exactly-matched real term" is.
    2. **The local match's CURIE must differ from what the static dict
       already returned** (`generic_ontology_id`) - otherwise a plain,
       already-correct exact match (e.g. "Nasal cavity" hitting the
       "nasal" key) would be needlessly re-wrapped through `local_lookup`'s
       confidence cap and downgraded from "auto" (1.0) to "review" (0.9)
       for zero actual information gain. A real bug of exactly this shape,
       found by tracing this function's own behavior against every dict
       key rather than assumed, is what prompted adding this guard.

    Returns None (keep the static dict's answer) whenever either guard
    fails - including when local_lookup itself is ambiguous between two
    real structures (e.g. "mouth" vs "oral opening") but still passes both
    guards; that ambiguity surfaces to the caller as the overriding term's
    own `candidates`, which is strictly more informative than a confident-
    but-wrong or confidently-too-coarse answer, not a case this function
    needs special-case logic for.

    Deliberately does NOT reject an override whose target is itself in
    UBERON's "organism substance" branch (a real check - is_a-only
    ancestry against UBERON:0000463 - that was built and tried here during
    an earlier semantic-hardening pass, then removed once it was checked
    against real data): "Dental plaque" (UBERON:0016482) is itself a real
    is_a descendant of "organism substance" in UBERON's actual graph,
    exactly like "saliva" is - but real BugSigDB ground truth curates
    "Dental plaque"/"Subgingival dental plaque"/"Supragingival dental
    plaque" as their own distinct, correct, common body-site values (322
    combined real occurrences), not as "saliva". A structure-vs-specimen
    filter would have blocked this exact fix. The real signal that matters
    here isn't which side of that ontological line the answer falls on -
    it's whether the *fuller, more specific* text resolves to a
    *different, well-evidenced* real term than the shorter key alone does,
    which the two guards above already establish on their own."""
    local_hit = local_lookup(
        normalize_spelling(normalize_lookup_text(raw_text)), ("uberon",)
    )
    if local_hit is None or not local_hit.ontology_id:
        return None
    if local_hit.mapping_confidence < _OVERRIDE_CONFIDENCE_FLOOR:
        return None
    if local_hit.ontology_id == generic_ontology_id:
        return None
    return local_hit


def normalize_body_site(raw_text: str) -> NormalizedTerm:
    """Return normalized body site label, UBERON ID, status, and mapping confidence."""
    if is_null_like(raw_text):
        return NormalizedTerm.absent()

    # Lowercase, collapse whitespace, strip edge punctuation and fold simple
    # plurals ("mesenteric lymph nodes" -> "mesenteric lymph node") so the
    # dictionary, local store and OLS all see the singular form.
    lowered = normalize_spelling(normalize_lookup_text(raw_text))
    matched = _MATCHER.match_all(lowered)

    if len(matched) == 1:
        _key, (label, uberon_id) = matched[0]
        override = _resolve_structure_override(raw_text, uberon_id)
        if override is not None:
            return override
        return NormalizedTerm(label, uberon_id, "PRESENT", 1.0)
    if len(matched) > 1:
        winning_key, (label, uberon_id) = matched[0]
        override = _resolve_structure_override(raw_text, uberon_id)
        if override is not None:
            label, uberon_id = override.label, override.ontology_id
        candidates = _MATCHER.candidates(lowered, winning_key, (label, uberon_id))
        return NormalizedTerm(
            label, uberon_id, "PARTIALLY_PRESENT", 0.9, candidates=candidates
        )

    local_hit = local_lookup(lowered, ("uberon",))
    if local_hit:
        return local_hit

    hit = ols_search(lowered, "uberon", "UBERON", mapping_confidence=0.9)
    if hit:
        label, uberon_id, conf = hit
        return NormalizedTerm(label, uberon_id, "PRESENT", conf)

    stripped = raw_text.strip()
    return NormalizedTerm(stripped, "", "PARTIALLY_PRESENT", 0.5)
