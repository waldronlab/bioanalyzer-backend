import csv
import time
from pathlib import Path

import pytest
import requests
from conftest import requires_real_ontology_store

from app.normalization import body_site as body_site_module
from app.normalization import condition as condition_module
from app.normalization import host_species as host_species_module
from app.normalization import ols as ols_module
from app.normalization import sample_size as sample_size_module
from app.normalization.body_site import normalize_body_site
from app.normalization.condition import (
    normalize_condition,
    _extract_clean_disease_name,
    _progressive_queries,
)
from app.normalization.host_species import normalize_host_species
from app.normalization.ols import format_ontology_id, ols_search
from app.normalization.sample_size import normalize_sample_size, _simple_word_to_num
from app.normalization.sequencing_type import (
    BUGSIGDB_SEQ_VOCAB,
    normalize_sequencing_type,
)
from app.normalization.types import is_null_like


@pytest.fixture(autouse=True)
def _no_ontology_cache(monkeypatch):
    """These tests exercise the live-lookup fallback paths directly, but
    host_species.py/ols.py persist resolved terms to a real on-disk SQLite
    cache (app.normalization.ontology_cache). Different tests below reuse
    the same example terms (e.g. "domestic cat") across host_species and
    OLS lookups, so without this, a cache entry written by an earlier test
    makes a later test's mocked HTTP response never get reached."""
    monkeypatch.setattr(host_species_module, "get_cached_term", lambda *a: None)
    monkeypatch.setattr(host_species_module, "store_cached_term", lambda *a: None)
    monkeypatch.setattr(ols_module, "get_cached_term", lambda *a: None)
    monkeypatch.setattr(ols_module, "store_cached_term", lambda *a: None)


class _DummyResponse:
    """Minimal stand-in for requests.Response used by the fakes below."""

    def __init__(self, json_data=None, status_code=200, raise_json_error=False):
        self._json_data = json_data
        self.status_code = status_code
        self._raise_json_error = raise_json_error

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} error")

    def json(self):
        if self._raise_json_error:
            raise ValueError("malformed JSON")
        return self._json_data


def test_format_ontology_id():
    assert format_ontology_id("EFO_0002508", "EFO") == "EFO:0002508"
    assert format_ontology_id("UBERON_0001988", "UBERON") == "UBERON:0001988"
    assert format_ontology_id("EFO:0002508", "EFO") == "EFO:0002508"


def test_host_species_normalization_variants():
    t = normalize_host_species("humans")
    assert t.label == "Homo sapiens"
    assert t.ontology_id == "NCBITaxon:9606"
    assert t.status == "PRESENT"
    assert t.mapping_confidence == 1.0

    t = normalize_host_species("mice model")
    assert t.label == "Mus musculus"
    assert t.ontology_id == "NCBITaxon:10090"

    t = normalize_host_species("rats")
    assert t.label == "Rattus norvegicus"
    assert t.ontology_id == "NCBITaxon:10116"

    t = normalize_host_species("dogs")
    assert t.label == "Canis lupus familiaris"
    assert t.ontology_id == "NCBITaxon:9615"

    t = normalize_host_species("")
    assert t.status == "ABSENT"


def test_host_species_animal_wins_over_life_stage_descriptor():
    """Regression test: "adult"/"infant"/"neonate" are life-stage words, not
    species cues - animal studies use them too ("adult mice", "infant rats",
    "neonate pigs"). The longest-match lookup must not let these generic,
    coincidentally-longer words outrank a short but explicit animal noun."""
    t = normalize_host_species("adult mice were studied")
    assert t.label == "Mus musculus"
    assert t.ontology_id == "NCBITaxon:10090"

    t = normalize_host_species("infant rats received treatment")
    assert t.label == "Rattus norvegicus"

    t = normalize_host_species("neonate pigs were sampled")
    assert t.label == "Sus scrofa"

    # Sanity check: pure-human phrasing with a genuine species cue still works.
    t = normalize_host_species("adult patients were recruited")
    assert t.label == "Homo sapiens"
    assert t.ontology_id == "NCBITaxon:9606"

    t = normalize_host_species("mice and rats")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.ontology_id != ""


def test_host_species_word_boundary_prevents_substring_false_positive():
    """Real, severe bug found in a 2026-08-09 adversarial review:
    LookupMatcher used raw substring matching (`key in lowered`), so the
    dict key "rat" (-> Rattus norvegicus, confidence 1.0, "auto" tier - no
    curator review) matched inside completely unrelated words like
    "laboratory" ("labo-RAT-ory"). Confirmed reproducible before the fix:
    every sentence below returned Rattus norvegicus at "auto" tier despite
    having nothing to do with rats. "laboratory" is one of the most common
    words in scientific writing - this was not a contrived edge case."""
    for text in [
        "laboratory conditions were controlled",
        "samples were processed in the laboratory",
        "operator error was ruled out",
        "separate cohorts were analyzed",
        "the demonstration used calibrated equipment",
        "generated using standard protocols",
    ]:
        t = normalize_host_species(text)
        assert not (t.status == "PRESENT" and t.mapping_confidence == 1.0), (
            f"false-positive species match for {text!r}: "
            f"label={t.label!r} id={t.ontology_id!r}"
        )

    # The fix must not regress genuine matches, including when the dict key
    # is a short word embedded in a longer *sentence* (not a longer word).
    assert normalize_host_species("rat").label == "Rattus norvegicus"
    assert normalize_host_species("rats").label == "Rattus norvegicus"
    assert normalize_host_species("the rat model showed").label == "Rattus norvegicus"


def test_host_species_ambiguity_detected_regardless_of_punctuation():
    """Real, severe false-AUTO bug found in a 2026-08-09 adversarial
    review: candidate/ambiguity detection used to run only when a literal
    "and"/"&"/"/"/"or" substring appeared anywhere in the text. A sentence
    like "Germ-free C57BL 6 mice were colonized with fecal microbiota from
    IBD patients" (no such substring - the slash was spelled out as a
    space) matched "patients" (8 chars, -> Homo sapiens) over "mice" (4
    chars, the actual study animal - "patients" refers to the human FMT
    donor) via plain longest-match, with the real second candidate ("mice")
    never computed at all - confidence 1.0, "auto" tier, completely wrong
    species, zero indication of ambiguity. Separately, the opposite failure
    also existed: a stray "/" in a strain name like "C57BL/6" triggered a
    needless confidence downgrade even with zero real ambiguity (only one
    real species matched). Both are fixed by determining ambiguity from
    whether a second, real, distinct species candidate exists - not from
    incidental punctuation."""
    donor_text_no_slash = (
        "Germ-free C57BL 6 mice were colonized with fecal microbiota "
        "from IBD patients"
    )
    donor_text_with_slash = (
        "Germ-free C57BL/6 mice were colonized with fecal microbiota "
        "from IBD patients"
    )
    for text in (donor_text_no_slash, donor_text_with_slash):
        t = normalize_host_species(text)
        assert not (
            t.status == "PRESENT" and t.mapping_confidence == 1.0
        ), f"false-AUTO for {text!r}: label={t.label!r} id={t.ontology_id!r}"
        assert any(
            label == "Mus musculus" for label, _ in t.candidates
        ), f"real 'Mus musculus' candidate missing for {text!r}: {t.candidates!r}"

    # A stray "/" with zero real ambiguity must NOT be needlessly downgraded.
    t = normalize_host_species("C57BL/6 mice were used for this experiment")
    assert t.label == "Mus musculus"
    assert t.status == "PRESENT"
    assert t.mapping_confidence == 1.0

    # Genuine ambiguity (two real species, no punctuation trigger at all)
    # must still be caught - this is the property the old code accidentally
    # got right only when a trigger substring happened to be present too.
    t = normalize_host_species("mice and rats")
    assert t.status == "PARTIALLY_PRESENT"


def test_body_site_word_boundary_prevents_substring_false_positive():
    """Same bug class as
    test_host_species_word_boundary_prevents_substring_false_positive:
    "colon" (-> UBERON:0001155, confidence 1.0) matched inside "semicolon"
    before the fix."""
    t = normalize_body_site("semicolon-separated values")
    assert not (t.status == "PRESENT" and t.mapping_confidence == 1.0)

    # Genuine matches must still work.
    assert normalize_body_site("colon biopsy").label == "colon"
    assert normalize_body_site("colonic tissue").label == "colon"


def test_body_site_normalization_variants():
    t = normalize_body_site("stool samples")
    assert t.label == "feces"
    assert t.ontology_id == "UBERON:0001988"
    assert t.status == "PRESENT"

    # "gut" names the digestive tract (UBERON:0001555), not feces: the
    # reviewer asked for the "gut" -> feces specimen lookup to go (#147).
    t = normalize_body_site("gut microbiome")
    assert t.label == "digestive tract"
    assert t.ontology_id == "UBERON:0001555"

    t = normalize_body_site("salivary swab")
    assert t.label == "saliva"
    assert t.ontology_id == "UBERON:0001836"

    t = normalize_body_site("nasal cavity swab")
    assert t.label == "nasal cavity"

    t = normalize_body_site("")
    assert t.status == "ABSENT"


@requires_real_ontology_store
def test_body_site_normalization_blood_plasma_specificity():
    # "blood plasma" is itself a real, more specific UBERON term
    # (UBERON:0001969, distinct from generic "blood") that real BugSigDB
    # ground truth confirms is the correct answer here - see the 2026-08-09
    # specificity-hardening pass's `_resolve_structure_override()` (this
    # file's `test_body_site_specificity_override_prefers_specific_
    # descendant_when_input_supports_it` has the full battery). Split out
    # from test_body_site_normalization_variants() (2026-08-10) since this
    # is the only assertion in that test needing the real local ontology
    # store - see tests/conftest.py's requires_real_ontology_store.
    t = normalize_body_site("blood plasma")
    assert t.label == "blood plasma"
    assert t.ontology_id == "UBERON:0001969"


def test_body_site_precise_anatomical_terms_outrank_specimen_type_alias():
    """Real bug found in a 2026-08 independent BugSigDB evaluation:
    "intestine" is kept as a specimen-type alias (-> feces; "oral" -> saliva
    was one too until #147)
    for casual paper text ("gut microbiome" usually means a fecal sample),
    but a precise anatomical term like "Small intestine"/"Oral cavity" is a
    real, different UBERON concept - BugSigDB's own curation confirmed
    dozens of real cases where these were silently mismatched to feces/
    saliva at "auto" tier. Fixed by adding the specific terms as their own,
    earlier-ordered dict keys so LookupMatcher.match_all() correctly
    surfaces the right concept (not just downgrades to review - the
    specific term must win outright, matching real UBERON labels)."""
    for text, expected_label, expected_id in [
        ("Small intestine", "small intestine", "UBERON:0002108"),
        ("Large intestine", "large intestine", "UBERON:0000059"),
        ("Oral cavity", "oral cavity", "UBERON:0000167"),
    ]:
        t = normalize_body_site(text)
        assert t.label == expected_label
        assert t.ontology_id == expected_id

    # Casual specimen text: "intestinal" still means stool; "gut" and
    # "oral" now name their own sites (digestive tract / oral cavity), no
    # longer feces / saliva (#147 review: those lookups hid dental plaque
    # and gut-tissue studies behind specimen terms).
    assert normalize_body_site("intestinal samples").label == "feces"
    assert normalize_body_site("gut microbiome").label == "digestive tract"
    assert normalize_body_site("oral swab").label == "oral cavity"


def test_body_site_tissue_phrasings_are_not_swallowed_by_the_specimen_alias():
    """Companion to the test above. The "intestinal" -> feces specimen alias
    is right for casual specimen text ("intestinal samples"), but a paper
    that says "intestinal biopsy" sampled tissue, and BugSigDB curates that
    as "intestine" (UBERON:0000160) - see PMIDs 26181352 and 35188868 in the
    100-paper ground-truth benchmark. Fixed the same way "Small intestine"
    was: longer, explicitly tissue-naming keys listed so LookupMatcher's
    longest-match picks them over the bare alias."""
    for text in ("intestinal biopsy", "Intestinal biopsies", "intestinal tissue"):
        t = normalize_body_site(text)
        assert t.label == "intestine"
        assert t.ontology_id == "UBERON:0000160"

    # The specimen alias itself must be completely unaffected.
    assert normalize_body_site("intestinal samples").label == "feces"
    assert normalize_body_site("gut microbiome").label == "digestive tract"


@requires_real_ontology_store
def test_body_site_local_store_override_catches_phrasings_beyond_the_static_dict():
    """2026-08-09 semantic-hardening follow-up: the fix above (adding
    "Small intestine"/"Oral cavity" as their own dict keys) only ever
    covers the exact phrasings someone thought to hand-add - real BugSigDB
    curation has many more real, distinct terms sharing a substring with a
    casual specimen-alias key ("dental"/"oral"/"intestinal" -> saliva/
    feces) that the static dict alone can't catch one at a time. Fixed
    generally: when a casual specimen-alias key is the *only* static match,
    body_site.py now also checks the local UBERON store against the full
    raw text (`_resolve_structure_override()`) and prefers a real, high-
    confidence, different match over the generic alias - not another
    hand-added dict entry per phrasing.

    Every (text, label, id) triple here is a real UBERON term confirmed
    against the local ontology store, and every text is a real, common
    BugSigDB body-site value ("Dental plaque" family: 322 combined real
    occurrences; "Intestinal mucosa": 62)."""
    for text, expected_label, expected_id in [
        ("Dental plaque", "dental plaque", "UBERON:0016482"),
        ("Subgingival dental plaque", "subgingival dental plaque", "UBERON:0016484"),
        (
            "Supragingival dental plaque",
            "supragingival dental plaque",
            "UBERON:0016485",
        ),
        ("Intestinal mucosa", "intestinal mucosa", "UBERON:0001242"),
        ("Mucosa of oral region", "mucosa of oral region", "UBERON:0003343"),
        ("Oral epithelium", "oral epithelium", "UBERON:0002424"),
    ]:
        t = normalize_body_site(text)
        assert t.label == expected_label, text
        assert t.ontology_id == expected_id, text
        # Never "auto" - local_lookup() is capped below the static dict's
        # confidence ceiling, so this still routes to curator review even
        # though it's now the *correct* candidate instead of a confident
        # wrong one.
        assert t.mapping_confidence < 1.0, text

    # "Mouth" now has its own static key (UBERON:0000165, BugSigDB's
    # "Mouth", 117 uses vs 6 for "Oral opening"), so it is a clean match;
    # it must not be "saliva".
    mouth = normalize_body_site("Mouth")
    assert mouth.label == "mouth"
    assert mouth.ontology_id == "UBERON:0000165"
    assert mouth.status == "PRESENT"

    # Casual specimen-collection phrasing has no matching full-text UBERON
    # term (confirmed against the real local store) and must keep using
    # the existing specimen-alias default, unaffected by this change.
    for text in (
        "gut microbiome",
        "oral swab",
        "intestinal samples",
        "stool sample",
        "fecal sample",
    ):
        t = normalize_body_site(text)
        assert t.mapping_confidence == 1.0, text

    # "gut" alone is a clean static match to the digestive tract (its
    # exact UBERON synonym), no longer feces.
    assert normalize_body_site("gut").label == "digestive tract"
    assert normalize_body_site("gut").mapping_confidence == 1.0

    # Bare "oral" names the oral cavity; "dental" alone has no key and no
    # UBERON label, so it is kept as free text (its region is still
    # "mouth" via app.normalization.region_category) - never saliva.
    assert normalize_body_site("oral").label == "oral cavity"
    assert normalize_body_site("dental").label != "saliva"


@requires_real_ontology_store
def test_body_site_structure_override_also_applies_in_the_ambiguous_multi_match_branch():
    """Final maintainer sign-off pass (2026-08-09): the override above was
    previously wired only into the single-static-match branch of
    normalize_body_site(). Two real, remaining coarser-wrong cases from
    this codebase's own independent BugSigDB evaluation - "Mucosa of small
    intestine" and "Wall of small intestine" - turned out to hit the
    *ambiguous* branch instead ("small intestine" and "intestine" both
    match as distinct static-dict values for this text), so the override
    never got a chance to notice the complete phrase is itself a real,
    more specific UBERON term. Extended to this branch too, verified safe
    against spurious-candidate reappearance (winning_key, not the
    override's answer, is what the candidate-exclusion check uses) before
    being applied - see body_site.py's comment at the call site."""
    for text, expected_label, expected_id in [
        ("Mucosa of small intestine", "mucosa of small intestine", "UBERON:0001204"),
        ("Wall of small intestine", "wall of small intestine", "UBERON:0001168"),
    ]:
        t = normalize_body_site(text)
        assert t.label == expected_label, text
        assert t.ontology_id == expected_id, text
        assert t.status == "PARTIALLY_PRESENT", text
        assert t.mapping_confidence == 0.9, text
        # The override must not leave a spurious, wrong-specificity
        # candidate behind for the same underlying mention.
        assert t.candidates == (), text

    # A genuinely different second concept in an ambiguous match must
    # still surface as a real candidate, unaffected by this change.
    multi_concept = normalize_body_site("Ascending colon and Saliva")
    assert multi_concept.status == "PARTIALLY_PRESENT"
    assert ("saliva", "UBERON:0001836") in multi_concept.candidates
    already_covered = normalize_body_site("Colon and feces")
    assert already_covered.status == "PARTIALLY_PRESENT"
    assert ("colon", "UBERON:0001155") in already_covered.candidates


@requires_real_ontology_store
def test_body_site_specificity_override_prefers_specific_descendant_when_input_supports_it():
    """Final Anatomical Specificity pass (2026-08-09, later same day):
    `_resolve_structure_override()` was generalized from a hand-picked
    allowlist of "eligible" keys to running on *every* single static
    match, after tracing the real execution path for "Ascending colon"
    and confirming the root cause was identical in shape to the earlier
    specimen-vs-structure bug (a shorter, more generic dict key winning
    over a real, more specific term for the complete input text) but for
    a key ("colon") that had never been added to the old allowlist.

    Every (specific input -> specific answer) pair below is a real UBERON
    term confirmed against the local store, and several are real
    coarser-but-valid mismatches this codebase's own independent BugSigDB
    evaluation found (see docs/GROUNDING_ARCHITECTURE.md)."""
    specific_cases = [
        ("Ascending colon", "ascending colon", "UBERON:0001156"),
        ("Descending colon", "descending colon", "UBERON:0001158"),
        ("Sigmoid colon", "sigmoid colon", "UBERON:0001159"),
        ("Left lung", "left lung", "UBERON:0002168"),
        ("Right lung", "right lung", "UBERON:0002167"),
        ("Skin of forehead", "skin of forehead", "UBERON:0016475"),
        ("Skin of forearm", "skin of forearm", "UBERON:0003403"),
        ("Skin of back", "skin of back", "UBERON:0001068"),
        ("Blood plasma", "blood plasma", "UBERON:0001969"),
        ("Blood serum", "blood serum", "UBERON:0001977"),
        ("Middle nasal meatus", "middle nasal meatus", "UBERON:0015219"),
    ]
    for text, expected_label, expected_id in specific_cases:
        t = normalize_body_site(text)
        assert t.label == expected_label, text
        assert t.ontology_id == expected_id, text
        # A full-text override is a fallback match, not a pre-audited
        # static-dict entry - stays below "auto" even though it's correct.
        assert t.mapping_confidence < 1.0, text

    # The critical safety direction: a *generic* input must never be
    # pushed toward a more specific descendant just because one exists -
    # "deepest node always wins" is explicitly not this mechanism's
    # behavior. Each of these must resolve to its own, unchanged, generic
    # term, at full "auto" confidence (1.0) - not silently downgraded to
    # "review" either, which was a real, separate bug found by tracing
    # this exact code path (a plain, already-correct exact match being
    # needlessly re-wrapped through local_lookup's confidence cap).
    generic_cases = [
        ("Colon", "colon", "UBERON:0001155"),
        ("Lung", "lung", "UBERON:0002048"),
        ("Skin", "skin", "UBERON:0002097"),
        ("Nasal cavity", "nasal cavity", "UBERON:0001707"),
        ("Tongue", "tongue", "UBERON:0001723"),
    ]
    for text, expected_label, expected_id in generic_cases:
        t = normalize_body_site(text)
        assert t.label == expected_label, text
        assert t.ontology_id == expected_id, text
        assert t.mapping_confidence == 1.0, text
        assert t.status == "PRESENT", text

    # Terms with no static-dict key at all were already correctly handled
    # by the pre-existing local_lookup miss-fallback (a different code
    # path than the override above) - confirmed unaffected.
    for text, expected_id in [
        ("Duodenum", "UBERON:0002114"),
        ("Jejunum", "UBERON:0002115"),
        ("Ileum", "UBERON:0002116"),
        ("Nasopharynx", "UBERON:0001728"),
        ("Pharynx", "UBERON:0006562"),
    ]:
        assert normalize_body_site(text).ontology_id == expected_id, text


def test_condition_normalization_variants():
    t = normalize_condition("Parkinson's disease patients")
    # BugSigDB's label for MONDO:0005180 (app/normalization/bugsigdb_vocabulary.py)
    assert t.label == "Parkinson's disease"
    assert t.ontology_id == "MONDO:0005180"
    assert t.status == "PRESENT"

    t = normalize_condition("type 2 diabetes cohort")
    assert t.label == "Type II diabetes mellitus"
    assert t.ontology_id == "MONDO:0005148"

    t = normalize_condition("Type II diabetes mellitus")
    assert t.label == "Type II diabetes mellitus"
    assert t.ontology_id == "MONDO:0005148"
    assert t.mapping_confidence == 1.0

    t = normalize_condition("Type I diabetes mellitus")
    assert t.label == "Type I diabetes mellitus"
    assert t.ontology_id == "MONDO:0005147"

    t = normalize_condition("obese adults")
    assert t.label == "Obesity"
    assert t.ontology_id == "MONDO:0011122"

    t = normalize_condition("healthy controls")
    assert t.label == "healthy"
    assert t.status == "PRESENT"
    # "healthy" isn't a disease - no fabricated ontology ID (see
    # condition.py's CONDITION_LOOKUP docstring).
    assert t.ontology_id == ""

    t = normalize_condition("COVID-19 cases")
    assert t.label == "COVID-19"
    assert t.ontology_id == "MONDO:0100096"


@requires_real_ontology_store
def test_condition_disease_subtype_specificity_against_real_mondo_data():
    """2026-08-09 semantic-hardening pass, disease-specificity section: a
    generic key ("diabetes"/"allergy") must not silently swallow a more
    specific subtype when a real, non-obsolete MONDO term for that subtype
    exists - each case below was individually verified against the live
    local MONDO store before being added as a fix, not assumed.

    Also documents two real, deliberately *not* "fixed" cases from the same
    investigation: MONDO has no disease-level split between HIV-1 and HIV-2
    infection (only NCBITaxon distinguishes viral strains, a different
    ontology/field) and no "metastatic colorectal cancer" term at all - in
    both, the generic term this dict already returns is the correct,
    honest answer, and forcing a more specific one would mean fabricating
    an ID, exactly what this pass was told not to do."""
    t = normalize_condition("gestational diabetes")
    assert t.label == "Gestational diabetes"
    assert t.ontology_id == "MONDO:0005406"
    assert t.mapping_confidence == 1.0

    t = normalize_condition("gestational diabetes mellitus")
    assert t.ontology_id == "MONDO:0005406"

    # Must not regress the plain/type-specific keys sharing the word
    # "diabetes".
    assert normalize_condition("diabetes").ontology_id == "MONDO:0005015"
    assert normalize_condition("type 2 diabetes").ontology_id == "MONDO:0005148"

    t = normalize_condition("food allergy")
    assert t.label == "Food allergy"
    assert t.ontology_id == "MONDO:0700226"

    # "egg allergy" has no real, non-obsolete MONDO term (both real MONDO
    # hits are obsolete with no replacement), but EFO:0007248 "egg allergy"
    # is real and current - caught not by a dict entry but by
    # `_resolve_more_specific_override()` (see test_condition_full_text_
    # override_catches_measurement_and_subtype_terms below), which checks
    # both EFO and MONDO against the complete raw text.
    t = normalize_condition("egg allergy")
    assert t.ontology_id == "EFO:0007248"

    # HIV-1 has no disease-level split from generic HIV in MONDO (only
    # NCBITaxon distinguishes viral strains) - MONDO alone would leave this
    # a residual gap, but EFO:0000180 "HIV-1 infection" is real and exact,
    # so the same full-text override resolves it correctly too.
    assert normalize_condition("HIV-1 infection").ontology_id == "EFO:0000180"
    # Plain "HIV" (no exact EFO/MONDO full-text match beyond the generic
    # term) correctly keeps the generic disease answer.
    assert normalize_condition("HIV").ontology_id == "MONDO:0005109"

    # No real EFO or MONDO term exists for "metastatic colorectal cancer"
    # as a MONDO id, but EFO:1001480 does - resolved the same way.
    assert (
        normalize_condition("metastatic colorectal cancer").ontology_id == "EFO:1001480"
    )


@requires_real_ontology_store
def test_condition_full_text_override_catches_measurement_and_subtype_terms():
    """2026-08-09 semantic-hardening pass, EFO semantic-type validation
    section: a static-dict key can match only because it's a *substring* of
    a longer, more specific phrase - "alzheimer's" inside "Alzheimer's
    disease biomarker measurement", "hepatitis" inside "Hepatitis
    virus-related hepatocellular carcinoma" (a different disease entirely,
    not a hepatitis subtype) - silently returning the generic disease
    instead of the real, more specific EFO/MONDO term for the complete
    phrase. Every case here is a real false-AUTO this codebase's own
    independent BugSigDB evaluation found (see
    docs/GROUNDING_ARCHITECTURE.md's 2026-08-09 section) - not synthetic
    examples - and every expected ID was independently confirmed to exist,
    be non-obsolete, and exactly label-match the input text against the
    live local EFO/MONDO store before being asserted here."""
    cases = [
        ("Alzheimer's disease biomarker measurement", "EFO:0006514"),
        ("Atopic asthma", "EFO:0010638"),
        ("COVID-19 symptoms measurement", "EFO:0600019"),
        ("HIV-associated neurocognitive disorder", "EFO:0007948"),
        (
            "Hepatitis virus-related hepatocellular carcinoma",
            "EFO:0008505",
        ),
        ("Obese body mass index status", "EFO:0007041"),
        ("Parkinson's disease symptom measurement", "EFO:0600011"),
        ("Postpartum depression", "MONDO:0005929"),
        ("Psoriasis vulgaris", "EFO:1001494"),
    ]
    for text, expected_id in cases:
        t = normalize_condition(text)
        assert t.ontology_id == expected_id, text
        # Never "auto" - a full-text override is still a fallback match,
        # not a pre-audited static-dict entry, so it stays at curator
        # review even though it's now correct instead of confidently wrong.
        assert t.mapping_confidence < 1.0, text

    # Must not regress plain disease mentions that already resolve
    # correctly via the static dict and have no more-specific exact
    # full-text match to override with.
    assert normalize_condition("Type 2 diabetes").ontology_id == "MONDO:0005148"
    assert (
        normalize_condition("Parkinson's disease patients").ontology_id
        == "MONDO:0005180"
    )
    assert normalize_condition("Crohn disease").ontology_id == "MONDO:0005011"
    assert normalize_condition("obesity").ontology_id == "MONDO:0011122"

    t = normalize_condition("")
    assert t.status == "ABSENT"


def test_progressive_queries_tries_trailing_word_drop_before_degrading_too_far():
    """Real bug found in a 2026-08-09 adversarial review: leading-word-
    dropping alone degrades "parkinsons disease cohort" down to just
    "cohort" (a real but completely wrong EFO term - EFO:0004445, literally
    "cohort") because the actual condition name happened to be at the
    front of the phrase. Fixed by also trying trailing-word drops,
    interleaved with the original leading-word drops so neither phrase
    shape (modifier-prefix vs. generic-descriptor-suffix) is penalized
    more attempts than the other. This test only checks the query
    sequence (no network) - see the live end-to-end confirmation in
    scripts/eval/grounding_adversarial_benchmark.py's module docstring."""
    queries = list(_progressive_queries("parkinsons disease cohort"))
    assert "parkinsons disease" in queries
    assert queries.index("parkinsons disease") < queries.index("disease cohort")

    # Original leading-word-drop behavior (the modifier-prefix case) must
    # still work - "diarrhea-predominant" is one hyphenated token, so
    # dropping it in one step must still reach "irritable bowel syndrome".
    queries = list(
        _progressive_queries("diarrhea-predominant irritable bowel syndrome")
    )
    assert "irritable bowel syndrome" in queries


def test_condition_disease_wins_over_comparator_arm_wording():
    """Regression test: "control(s)" describes the comparator arm of a
    case-control study, not a diagnosis - and it's longer than several real
    disease abbreviations (IBD, HIV, ASD, T2D). The disease actually being
    studied must win even when a "vs healthy/matched controls" phrase is
    also present in the same text."""
    t = normalize_condition("IBD patients vs healthy controls")
    assert t.label == "Inflammatory bowel disease"

    t = normalize_condition("HIV patients compared to controls")
    assert t.label == "HIV infection"

    t = normalize_condition("ASD children vs typically developing controls")
    assert t.label == "Autism spectrum disorder"

    t = normalize_condition("patients with T2D and matched controls")
    assert t.label == "Type II diabetes mellitus"

    # No disease mentioned at all - "healthy" must still be reachable.
    t = normalize_condition("healthy volunteers")
    assert t.label == "healthy"


def test_sequencing_type_vocab_is_bugsigdbs():
    # Exactly BugSigDB's "Sequencing type" dropdown values, spelled the
    # same way - no BioAnalyzer-only values like "shotgun" or "other".
    assert BUGSIGDB_SEQ_VOCAB == ["16S", "18S", "WMS", "ITS / ITS2", "PCR"]


def test_sequencing_type_vocab_matches_full_dump():
    dump = Path(__file__).resolve().parents[1] / "full_dump.csv"
    if not dump.exists():
        pytest.skip("full_dump.csv (BugSigDB export) not present")
    with open(dump, encoding="utf-8", newline="") as f:
        # The export starts with a "# BugSigDB <date>, License: ..." line.
        if not f.readline().startswith("#"):
            f.seek(0)
        values = {row["Sequencing type"] for row in csv.DictReader(f)}
    assert values - {"", "NA"} == set(BUGSIGDB_SEQ_VOCAB)


@pytest.mark.parametrize(
    "raw_text, label",
    [
        ("16S rRNA gene sequencing", "16S"),
        ("sequencing of the V3-V4 hypervariable region", "16S"),
        ("V4 region amplicon sequencing", "16S"),
        ("18S rRNA gene sequencing", "18S"),
        ("ITS1 sequencing", "ITS / ITS2"),
        ("internal transcribed spacer 2 amplicons", "ITS / ITS2"),
        ("whole metagenome shotgun sequencing", "WMS"),
        ("shotgun metagenomics study", "WMS"),
        ("metagenomic sequencing", "WMS"),
        ("WMS", "WMS"),
        ("qPCR", "PCR"),
        ("real-time PCR of Bifidobacterium", "PCR"),
        # A specific method beats PCR - nearly every amplicon paper also
        # mentions "PCR amplification"...
        ("PCR amplification of the 16S rRNA gene", "16S"),
        ("16S rRNA gene sequencing and qPCR", "16S"),
        # ...but targeted PCR with no sequencing at all is PCR, even when
        # the primers target a marker gene.
        ("qPCR with 16S rRNA gene primers for Bifidobacterium", "PCR"),
        # "Metagenomics" used loosely for a 16S survey is not WMS.
        ("16S rRNA metagenomics", "16S"),
        # The pronoun "its" is not ITS.
        ("16S rRNA sequencing of its V4 region", "16S"),
    ],
)
def test_sequencing_type_maps_to_bugsigdb_value(raw_text, label):
    t = normalize_sequencing_type(raw_text)
    assert t.label == label
    assert t.status == "PRESENT"
    assert t.ontology_id == ""
    assert t.raw == raw_text


@pytest.mark.parametrize(
    "raw_text, label",
    [
        # 98.8% of BugSigDB's amplicon experiments are 16S.
        ("amplicon sequencing", "16S"),
        # Usually shotgun metagenomics, but can mean isolate genomes.
        ("whole-genome sequencing", "WMS"),
        # Plain "PCR" may just be the amplification step, not targeted PCR.
        ("PCR", "PCR"),
    ],
)
def test_sequencing_type_best_guess_needs_review(raw_text, label):
    t = normalize_sequencing_type(raw_text)
    assert t.label == label
    assert t.status == "PARTIALLY_PRESENT"
    assert t.mapping_confidence < 1.0


@pytest.mark.parametrize(
    "legacy, label, status",
    [
        ("16S", "16S", "PRESENT"),
        ("shotgun", "WMS", "PRESENT"),
        ("metagenomics", "WMS", "PRESENT"),
        ("ITS", "ITS / ITS2", "PRESENT"),
        ("WGS", "WMS", "PARTIALLY_PRESENT"),
        ("amplicon", "16S", "PARTIALLY_PRESENT"),
    ],
)
def test_sequencing_type_legacy_values_remap(legacy, label, status):
    # Values from the old BioAnalyzer-only vocabulary (still in older CSVs
    # and feedback files) map onto BugSigDB's.
    t = normalize_sequencing_type(legacy)
    assert (t.label, t.status) == (label, status)


@pytest.mark.parametrize(
    "raw_text",
    [
        "RNA-seq metatranscriptomics",
        "other",
        "new custom chemistry",
        "sequencing results",
        # "v3" here is the reagent kit version, not a 16S region.
        "Illumina MiSeq with Reagent Kit v3",
    ],
)
def test_sequencing_type_without_bugsigdb_value_is_blank(raw_text):
    # Stated, but not one of BugSigDB's values: never invent one - leave
    # the label blank and keep the paper's own wording on .raw.
    t = normalize_sequencing_type(raw_text)
    assert t.label == ""
    assert t.status == "PARTIALLY_PRESENT"
    assert t.raw == raw_text


def test_sequencing_type_lists_every_method_used():
    t = normalize_sequencing_type("16S rRNA gene and shotgun metagenomic sequencing")
    assert t.label == "16S; WMS"
    assert t.status == "PRESENT"

    t = normalize_sequencing_type("16S and ITS2 amplicon sequencing")
    assert t.label == "16S; ITS / ITS2"

    # One confident method plus one best guess needs review as a whole.
    t = normalize_sequencing_type("16S rRNA and whole genome sequencing")
    assert t.label == "16S; WMS"
    assert t.status == "PARTIALLY_PRESENT"


@pytest.mark.parametrize("raw_text", ["", None, "   ", "not reported", "N/A"])
def test_sequencing_type_absent(raw_text):
    assert normalize_sequencing_type(raw_text).status == "ABSENT"


def test_sample_size_normalization_variants():
    t = normalize_sample_size(98)
    assert t.label == "98"
    assert t.status == "PRESENT"

    t = normalize_sample_size("1,200 participants")
    assert t.label == "1200"

    t = normalize_sample_size("ninety eight")
    assert t.label == "98"

    t = normalize_sample_size("about 65 volunteers")
    assert t.label == "65"

    t = normalize_sample_size(None)
    assert t.status == "ABSENT"

    t = normalize_sample_size("unknown sample count")
    assert t.status == "PARTIALLY_PRESENT"


def test_sample_size_ambiguous_multi_number_resolution():
    # Rule (see _resolve_ambiguous_count docstring): the first number
    # immediately followed by a sample-related noun wins, in reading order.
    t = normalize_sample_size("98 cases and 45 controls")
    assert t.label == "98"
    assert t.status == "PRESENT"

    # An explicit "total of N" overrides the per-cohort numbers.
    t = normalize_sample_size(
        "98 cases and 45 controls were included, for a total of 143 participants"
    )
    assert t.label == "143"

    # A leading year must not be mistaken for the sample size.
    t = normalize_sample_size("In 2019, 65 volunteers were enrolled")
    assert t.label == "65"

    # A percentage mentioned alongside the real count must not be picked up.
    t = normalize_sample_size("A total of 120 participants (60% female) were recruited")
    assert t.label == "120"

    # No anchored noun and no "total of" — falls back to the first number,
    # but a bare year-shaped number is excluded as a likely false positive.
    t = normalize_sample_size("Collected in 2020")
    assert t.status == "PARTIALLY_PRESENT"


# ---------------------------------------------------------------------------
# host_species.py: NCBI Taxonomy API fallback (only reached when the local
# SPECIES_LOOKUP dict misses). Untested before this milestone, and exactly
# the code path whose exception handling was narrowed from a bare
# `except Exception` to (RequestException, ValueError, KeyError).
# ---------------------------------------------------------------------------


def test_host_species_ncbi_fallback_success(monkeypatch):
    # "domestic cat"/"Felis catus" is itself real data in the local
    # ontology store (see app.normalization.local_lookup), which now runs
    # before this NCBI-API fallback - force a local-store miss so this
    # test isolates the live-fallback layer it's actually about.
    monkeypatch.setattr(host_species_module, "local_lookup", lambda *a, **k: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def fake_get(url, params=None, timeout=None):
        if url == host_species_module.NCBI_TAX_SEARCH_URL:
            return _DummyResponse({"esearchresult": {"idlist": ["9685"]}})
        if url == host_species_module.NCBI_TAX_SUMMARY_URL:
            return _DummyResponse(
                {"result": {"9685": {"scientificname": "Felis catus", "taxid": "9685"}}}
            )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(requests, "get", fake_get)
    t = normalize_host_species("domestic cat")
    assert t.label == "Felis catus"
    assert t.ontology_id == "NCBITaxon:9685"
    assert t.status == "PRESENT"
    assert t.mapping_confidence == 0.9


def test_host_species_ncbi_fallback_no_results(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def fake_get(url, params=None, timeout=None):
        return _DummyResponse({"esearchresult": {"idlist": []}})

    monkeypatch.setattr(requests, "get", fake_get)
    t = normalize_host_species("some unrecognized organism")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.ontology_id == ""
    assert t.mapping_confidence == 0.5


@pytest.mark.parametrize(
    "fake_get",
    [
        pytest.param(
            lambda url, params=None, timeout=None: (_ for _ in ()).throw(
                requests.exceptions.ConnectionError("network down")
            ),
            id="connection-error",
        ),
        pytest.param(
            lambda url, params=None, timeout=None: _DummyResponse(
                raise_json_error=True
            ),
            id="malformed-json",
        ),
        pytest.param(
            lambda url, params=None, timeout=None: (
                _DummyResponse({"esearchresult": {"idlist": ["9685"]}})
                if url == host_species_module.NCBI_TAX_SEARCH_URL
                else _DummyResponse({"result": {}})
            ),  # missing the id key -> KeyError
            id="missing-result-key",
        ),
    ],
)
def test_host_species_ncbi_fallback_handles_narrowed_exceptions(monkeypatch, fake_get):
    """The exception narrowing in host_species.py (RequestException, ValueError,
    KeyError) must still gracefully fall back rather than raise."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(requests, "get", fake_get)
    t = normalize_host_species("some unrecognized organism")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.ontology_id == ""
    assert t.mapping_confidence == 0.5


# ---------------------------------------------------------------------------
# ols.py: ols_search() (shared fallback used by condition.py and body_site.py
# when their local lookup dicts miss). Also untested before this milestone,
# and also where exception handling was narrowed to
# (RequestException, ValueError).
# ---------------------------------------------------------------------------


def test_ols_search_success(monkeypatch):
    def fake_get(url, params=None, timeout=None):
        assert url == ols_module.OLS_SEARCH_URL
        # `synonym` mirrors what OLS4 really returns for this term: ols_search
        # accepts a hit on the term's own label or synonyms, so a fixture
        # without them would not match any query but "felis catus" itself.
        return _DummyResponse(
            {
                "response": {
                    "docs": [
                        {
                            "label": "felis catus",
                            "obo_id": "NCBITaxon_9685",
                            "synonym": ["domestic cat", "cat"],
                        }
                    ]
                }
            }
        )

    monkeypatch.setattr(requests, "get", fake_get)
    result = ols_search("domestic cat", "ncbitaxon", "NCBITaxon")
    assert result == ("felis catus", "NCBITaxon:9685", 0.9)


def test_ols_search_no_docs(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse({"response": {"docs": []}})
    )
    assert ols_search("nonexistent term", "efo", "EFO") is None


def test_ols_search_handles_request_exception(monkeypatch):
    def fake_get(*args, **kwargs):
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(requests, "get", fake_get)
    assert ols_search("some term", "efo", "EFO") is None


def test_ols_search_handles_malformed_json(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse(raise_json_error=True)
    )
    assert ols_search("some term", "efo", "EFO") is None


def test_ols_search_rejects_cross_ontology_result(monkeypatch):
    """Final maintainer sign-off pass (2026-08-09): a real, live-observed
    gap - EBI OLS4's `ontology=` search parameter is a hint, not a hard
    filter, for fuzzy (`exact=false`) search. Reproduced live:
    `ols_search("sample", "uberon", "UBERON")` returned a real CHEBI term
    (human urinary metabolite, CHEBI:84087) formatted and cached as if it
    were a UBERON result, purely because the query text fuzzy-matched a
    chemical entity better than any real body-site term.
    `format_ontology_id()` only uses `id_prefix` as a fallback for a bare
    numeric obo_id - it does not validate a *real* embedded prefix against
    what the caller requested, so nothing else in the code path catches
    this. Fixed by rejecting any result whose own CURIE prefix doesn't
    match `id_prefix`, mocked here (not depending on live OLS's actual
    current behavior, which could change) to keep this a real regression
    guard."""

    def fake_get(url, params=None, timeout=None):
        assert params["ontology"] == "uberon"
        return _DummyResponse(
            {
                "response": {
                    "docs": [
                        {"label": "human urinary metabolite", "obo_id": "CHEBI_84087"}
                    ]
                }
            }
        )

    monkeypatch.setattr(requests, "get", fake_get)
    assert ols_search("sample", "uberon", "UBERON") is None


def test_ols_search_accepts_matching_ontology_result(monkeypatch):
    """Sanity check for the fix above: a real, same-ontology result must
    still be accepted - this isn't a blanket rejection of anything, only
    a genuine ontology mismatch."""
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _DummyResponse(
            {"response": {"docs": [{"label": "colon", "obo_id": "UBERON_0001155"}]}}
        ),
    )
    assert ols_search("colon", "uberon", "UBERON") == ("colon", "UBERON:0001155", 0.9)


# ---------------------------------------------------------------------------
# ols.py: fetch_term() / is_in_branch() - the round-trip, obsolete-detection,
# and branch-check steps of the four-step grounding discipline consumed by
# app.normalization.grounding. See that module's docstring for how these
# combine to gate the "auto" mapping tier.
# ---------------------------------------------------------------------------


def test_obo_iri_builds_purl_from_curie():
    # EFO's own terms live under the EBI namespace, not an OBO PURL
    # (OLS returns no term for the PURL form).
    assert ols_module._obo_iri("EFO:0000400") == "http://www.ebi.ac.uk/efo/EFO_0000400"
    assert ols_module._obo_iri("efo:0000400") == "http://www.ebi.ac.uk/efo/EFO_0000400"
    assert ols_module._obo_iri("MONDO:0005180") == (
        "http://purl.obolibrary.org/obo/MONDO_0005180"
    )
    assert ols_module._obo_iri("NCBITaxon:9606") == (
        "http://purl.obolibrary.org/obo/NCBITaxon_9606"
    )


def test_obo_iri_returns_none_for_malformed_id():
    assert ols_module._obo_iri("not-a-curie") is None
    assert ols_module._obo_iri("") is None


def test_fetch_term_round_trip_success(monkeypatch):
    def fake_get(url, params=None, timeout=None):
        assert url == ols_module.OLS_TERMS_URL
        assert params == {"iri": "http://purl.obolibrary.org/obo/MONDO_0005180"}
        return _DummyResponse(
            {
                "_embedded": {
                    "terms": [
                        {
                            "label": "Parkinson disease",
                            "obo_id": "MONDO:0005180",
                            "is_obsolete": False,
                        }
                    ]
                }
            }
        )

    monkeypatch.setattr(requests, "get", fake_get)
    result = ols_module.fetch_term("MONDO:0005180")
    assert result.exists is True
    assert result.label == "Parkinson disease"
    assert result.is_obsolete is False
    assert result.replaced_by == ""


def test_fetch_term_reports_missing_term(monkeypatch):
    """The strongest possible signal of a fabricated/deleted static
    entry - the IRI resolves to nothing at all."""
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse({"_embedded": {"terms": []}})
    )
    result = ols_module.fetch_term("EFO:0003601")
    assert result.exists is False


def test_fetch_term_reports_obsolete_with_replacement(monkeypatch):
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _DummyResponse(
            {
                "_embedded": {
                    "terms": [
                        {
                            "label": "obsolete_Parkinson's disease",
                            "obo_id": "EFO:0002508",
                            "is_obsolete": True,
                            "term_replaced_by": "MONDO_0005180",
                        }
                    ]
                }
            }
        ),
    )
    result = ols_module.fetch_term("EFO:0002508")
    assert result.exists is True
    assert result.is_obsolete is True
    assert result.replaced_by == "MONDO:0005180"


def test_fetch_term_handles_request_exception(monkeypatch):
    def fake_get(*a, **k):
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(requests, "get", fake_get)
    assert ols_module.fetch_term("MONDO:0005180") is None


def test_fetch_term_returns_none_for_malformed_id():
    assert ols_module.fetch_term("not-a-curie") is None


def test_is_in_branch_true_when_root_in_ancestors(monkeypatch):
    def fake_get(url, timeout=None):
        return _DummyResponse(
            {"_embedded": {"terms": [{"label": "disease", "obo_id": "MONDO:0000001"}]}}
        )

    monkeypatch.setattr(requests, "get", fake_get)
    assert ols_module.is_in_branch("MONDO:0005180", "mondo", "MONDO:0000001") is True


def test_is_in_branch_false_when_root_missing(monkeypatch):
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _DummyResponse(
            {"_embedded": {"terms": [{"label": "somite", "obo_id": "UBERON:0002329"}]}}
        ),
    )
    assert ols_module.is_in_branch("EFO:0003601", "efo", "EFO:0000408") is False


def test_is_in_branch_true_when_term_is_the_root():
    # Short-circuits before any network call.
    assert ols_module.is_in_branch("MONDO:0000001", "mondo", "MONDO:0000001") is True


def test_is_in_branch_returns_none_on_request_exception(monkeypatch):
    def fake_get(*a, **k):
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(requests, "get", fake_get)
    assert ols_module.is_in_branch("MONDO:0005180", "mondo", "MONDO:0000001") is None


def test_is_in_branch_returns_false_on_404(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse(status_code=404)
    )
    assert ols_module.is_in_branch("MONDO:0005180", "mondo", "MONDO:0000001") is False


# ---------------------------------------------------------------------------
# body_site.py: multiple-keyword match + OLS fallback (previously untested)
# ---------------------------------------------------------------------------


def test_body_site_multiple_matches_is_partially_present():
    t = normalize_body_site("fecal and salivary samples were both collected")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.mapping_confidence == 0.9
    # first match in dict iteration order wins - just confirm it's one of
    # the two genuinely-matched pairs, not a third unrelated one.
    assert t.label in ("feces", "saliva")
    # the runner-up match is surfaced as a candidate for curator review
    assert len(t.candidates) >= 1
    assert t.label not in (c[0] for c in t.candidates)


def test_condition_two_distinct_conditions_surfaces_candidate():
    t = normalize_condition("comorbid obesity and type 2 diabetes cohort")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.label in ("Obesity", "Type II diabetes mellitus")
    assert len(t.candidates) >= 1
    assert t.label not in (c[0] for c in t.candidates)


def test_condition_overlapping_keys_for_same_disease_stay_unambiguous():
    # "diabetes" is a substring of "type 2 diabetes" - this is one mention
    # at two specificities, not two distinct conditions, so it must not be
    # flagged as ambiguous (this was a real regression risk when adding
    # candidate surfacing).
    t = normalize_condition("type 2 diabetes cohort")
    assert t.status == "PRESENT"
    assert t.label == "Type II diabetes mellitus"
    assert t.candidates == ()


def test_host_species_multiple_matches_surfaces_candidates():
    t = normalize_host_species("mice and rats were studied")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.label in ("Mus musculus", "Rattus norvegicus")
    assert len(t.candidates) >= 1
    assert t.label not in (c[0] for c in t.candidates)


def test_body_site_ols_fallback_success(monkeypatch):
    def fake_get(url, params=None, timeout=None):
        assert url == ols_module.OLS_SEARCH_URL
        return _DummyResponse(
            {"response": {"docs": [{"label": "duodenum", "obo_id": "UBERON_0002114"}]}}
        )

    monkeypatch.setattr(requests, "get", fake_get)
    # Queried by the term's own name: the live OLS4 search returns no UBERON
    # doc at all for "duodenal biopsy", so asserting it resolves to duodenum
    # tested only the mock. This still covers the path under test - an OLS hit
    # becoming a PRESENT NormalizedTerm at 0.9 confidence.
    t = normalize_body_site("duodenum")
    assert t.label == "duodenum"
    assert t.ontology_id == "UBERON:0002114"
    assert t.status == "PRESENT"
    assert t.mapping_confidence == 0.9


def test_body_site_ols_fallback_no_hit_returns_partially_present(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse({"response": {"docs": []}})
    )
    t = normalize_body_site("some unmapped anatomical site")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.ontology_id == ""
    assert t.mapping_confidence == 0.5
    assert t.label == "some unmapped anatomical site"


# ---------------------------------------------------------------------------
# condition.py: _extract_clean_disease_name + OLS fallback (previously
# untested)
# ---------------------------------------------------------------------------


def test_extract_clean_disease_name_strips_known_phrases():
    assert (
        _extract_clean_disease_name("Patients with a rare metabolic disorder")
        == "a rare metabolic disorder"
    )
    assert (
        _extract_clean_disease_name("Subjects with chronic kidney disease")
        == "chronic kidney disease"
    )


def test_extract_clean_disease_name_passes_through_when_no_phrase_matches():
    assert _extract_clean_disease_name("Some Disease") == "some disease"


def test_condition_ols_fallback_success(monkeypatch):
    # Force a local-ontology-store miss so this test isolates the live
    # OLS-fallback layer it's actually about, unaffected by whether the
    # fake "rare metabolic disorder" query happens to resolve locally -
    # see app.normalization.local_lookup, tried before this fallback.
    monkeypatch.setattr(condition_module, "local_lookup", lambda *a, **k: None)

    def fake_get(url, params=None, timeout=None):
        assert url == ols_module.OLS_SEARCH_URL
        return _DummyResponse(
            {
                "response": {
                    "docs": [{"label": "rare metabolic disorder", "obo_id": "EFO_9999"}]
                }
            }
        )

    monkeypatch.setattr(requests, "get", fake_get)
    t = normalize_condition("patients with a rare metabolic disorder")
    assert t.label == "rare metabolic disorder"
    assert t.ontology_id == "EFO:9999"
    assert t.status == "PRESENT"


def test_condition_ols_fallback_no_hit_returns_partially_present(monkeypatch):
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _DummyResponse({"response": {"docs": []}})
    )
    t = normalize_condition("some entirely unmapped condition")
    assert t.status == "PARTIALLY_PRESENT"
    assert t.ontology_id == ""
    assert t.mapping_confidence == 0.5


# ---------------------------------------------------------------------------
# sample_size.py: _simple_word_to_num (the word2number-unavailable fallback,
# previously untested - word2number is installed in this environment, so
# the production code path through it is exercised directly here, and the
# normalize_sample_size() delegation to it is exercised by monkeypatching
# the module's `w2n` global to simulate word2number being absent).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("ninety eight", 98),
        ("thirty", 30),
        ("one hundred", 100),
        ("two thousand", 2000),
        ("two thousand and fifty", 2050),
        ("twelve", 12),
        ("zero", 0),
    ],
)
def test_simple_word_to_num_parses_common_phrasings(text, expected):
    assert _simple_word_to_num(text) == expected


def test_simple_word_to_num_returns_none_for_unparseable_text():
    assert _simple_word_to_num("no numbers here") is None


def test_simple_word_to_num_returns_none_for_empty_text():
    assert _simple_word_to_num("") is None


def test_simple_word_to_num_stops_at_first_non_number_word():
    # "fifty dogs were studied" - consumes "fifty", stops at "dogs"
    assert _simple_word_to_num("fifty dogs were studied") == 50


def test_normalize_sample_size_uses_simple_fallback_when_word2number_absent(
    monkeypatch,
):
    monkeypatch.setattr(sample_size_module, "w2n", None)
    t = normalize_sample_size("forty two")
    assert t.label == "42"
    assert t.status == "PRESENT"
    assert t.mapping_confidence == 1.0


def test_normalize_sample_size_simple_fallback_miss_falls_through_to_regex(
    monkeypatch,
):
    monkeypatch.setattr(sample_size_module, "w2n", None)
    t = normalize_sample_size("approximately 42 mice")
    assert t.label == "42"
    assert t.mapping_confidence == 0.9


def test_is_null_like_recognizes_common_data_entry_placeholders():
    """2026-08-09 final safety-closure pass: `is_null_like()` is the single,
    shared fix for a real adversarial finding - "N/A" resolving to
    'nasal artery' (UBERON:2005085) via body_site.py's local-store
    miss-fallback, a data-entry placeholder being fuzzy-matched as real
    anatomical text."""
    for text in [
        "N/A",
        "NA",
        "N.A.",
        "n/a",
        "#N/A",
        "not applicable",
        "Not Available",
        "not reported",
        "NOT SPECIFIED",
        "unknown",
        "Unspecified",
        "missing",
        "none",
        "null",
        "nil",
        "TBD",
        "-",
        "--",
        "?",
        "",
        "   ",
        "(unknown)",
        "N/A.",
        "  n/a  ",
        # Combined edge punctuation (bracket immediately followed by a
        # period, no space) - a real gap found by this pass's own code
        # review: a naive `.strip("()[]{}").strip().rstrip(".")` chain
        # left "unknown)" behind for this exact case, since each strip
        # call only inspects what's currently at the edge and never
        # re-checks after the other one runs.
        "(unknown).",
        "(N/A)",
        "[missing]",
    ]:
        assert is_null_like(text), f"{text!r} should be recognized as null-like"

    # Real, meaningful text must never be misclassified - including text
    # that merely *contains* one of the placeholder words as part of a
    # genuine, specific value (not a substring/fuzzy check).
    for text in [
        "Homo sapiens",
        "Ascending colon",
        "unknown primary carcinoma",  # a real, specific MONDO-mappable disease
        "nonspecific colitis",
        "N/A protein deficiency",
        "not applicable-associated disorder",
    ]:
        assert not is_null_like(text), f"{text!r} should NOT be null-like"


def test_null_like_input_resolves_to_absent_across_all_three_ontology_fields():
    """Applied centrally (types.is_null_like), not as three separate
    field-specific dictionaries - see is_null_like's docstring. Every
    field must independently short-circuit to ABSENT before any static
    dict, local-store, or live-network lookup is attempted."""
    null_like_inputs = ["N/A", "unknown", "not applicable", "", "  ", "none", "null"]
    for text in null_like_inputs:
        for normalize in (
            normalize_body_site,
            normalize_condition,
            normalize_host_species,
        ):
            t = normalize(text)
            assert t.status == "ABSENT", f"{normalize.__name__}({text!r})"
            assert t.ontology_id == ""
            assert t.mapping_confidence == 0.0

    # The exact original adversarial finding must be closed.
    assert normalize_body_site("N/A").label != "nasal artery"

    # Meaningful comparator-arm condition values (which happen to share a
    # word with common NA placeholders in other datasets, e.g. "normal")
    # must remain unaffected - "none"/"null"/"missing" are not the same
    # dict keys as "healthy"/"control"/"normal".
    assert normalize_condition("healthy controls").status == "PRESENT"
    assert normalize_condition("control").ontology_id == ""
    assert normalize_condition("control").label == "healthy"
    assert normalize_condition("normal").label == "healthy"


@requires_real_ontology_store
def test_condition_specific_disease_beats_broad_static_key_real_store():
    """LLM-correct specific diseases must not be broadened by a substring
    static key ("hepatitis", "diabetes"), including MeSH inverted headings."""
    assert normalize_condition("chronic hepatitis B").ontology_id == "MONDO:0005366"
    assert normalize_condition("Hepatitis B, Chronic").ontology_id == "MONDO:0005366"
    assert (
        normalize_condition("Diabetes Mellitus, Type 2").ontology_id == "MONDO:0005148"
    )
    # Unchanged: exact static keys and plain entities. Plain "hepatitis" stays
    # the broad term; its ID follows the BugSigDB vocabulary (which uses
    # HP:0012115 rather than MONDO:0002251), so check the meaning, not one ID.
    hep = normalize_condition("hepatitis")
    assert hep.ontology_id in {"MONDO:0002251", "HP:0012115"}
    assert hep.label.lower() == "hepatitis"
    assert normalize_condition("chronic kidney disease").ontology_id == "MONDO:0005300"
    assert normalize_condition("IBD").ontology_id == "MONDO:0005265"


# Regression: word2number read the first number words in any sentence, and the
# integer path accepted malformed thousands, all at mapping confidence 1.0.
@pytest.mark.parametrize(
    "raw,bad_label",
    [
        ("two groups of 30", "2"),
        ("fifty percent", "50"),
        ("1,2,3", "123"),
    ],
)
def test_sample_size_rejects_misleading_parses(raw, bad_label):
    t = normalize_sample_size(raw)
    assert not (t.label == bad_label and t.mapping_confidence == 1.0)


def test_sample_size_mixed_words_and_digits_use_documented_resolver():
    # The digit-aware rules (first number before a sample noun) decide.
    t = normalize_sample_size("two groups of 30 patients")
    assert t.label == "30"


@pytest.mark.parametrize(
    "raw,label",
    [("1,234", "1234"), ("12", "12"), ("1,200,000", "1200000"), ("forty two", "42")],
)
def test_sample_size_well_formed_numbers_still_exact(raw, label):
    t = normalize_sample_size(raw)
    assert t.label == label
    assert t.mapping_confidence == 1.0


# Real abstract sentences (PubMed) where the total is spelled out at the start
# because a sentence cannot begin with digits. Reading these through the digit
# resolver instead (it skips number words) picked a later subgroup count.
@pytest.mark.parametrize(
    "sentence,expected",
    [
        (
            "Sixty-eight children were included: food-allergic (n = 22), "
            "non-food-allergic siblings (n = 25), and controls (n = 21).",
            "68",
        ),
        (
            "Thirty-six patients with HCC were enrolled, and 20 of them provided "
            "both baseline and 8-week feces.",
            "36",
        ),
        (
            "Two hundred infant fecal samples at 7 days and 1 month of age were "
            "included in the study.",
            "200",
        ),
        ("Twelve infants (7.2%) were sensitized at 1 year.", "12"),
    ],
)
def test_sample_size_leading_spelled_out_count_wins(sentence, expected):
    assert normalize_sample_size(sentence).label == expected


@pytest.mark.parametrize(
    "sentence",
    ["Fifty percent of patients (n = 40) responded.", "Two groups of 30 patients."],
)
def test_sample_size_leading_words_that_are_not_a_count_are_ignored(sentence):
    assert normalize_sample_size(sentence).label not in ("50", "2")
