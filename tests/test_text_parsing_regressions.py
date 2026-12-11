"""Behavior pins for the regex-reduction refactor of the text-parsing helpers.

Each case was recorded against the pre-refactor implementation; the refactor
must not change any of them.
"""

import pytest

from app.normalization.body_site import normalize_body_site
from app.normalization.bugsigdb_vocabulary import _key
from app.normalization.host_species import normalize_host_species
from app.normalization.ols import format_ontology_id
from app.normalization.sample_size import normalize_sample_size
from app.normalization.sequencing_type import normalize_sequencing_type
from app.normalization.types import LookupMatcher, normalize_spelling
from app.services.bugsigdb_analyzer.field_extraction import (
    _find_disease_phrase,
    _heuristic_payload_from_text,
    _only_adds_qualifiers,
    _parse_json_object,
    _postprocess_field_results,
)
from app.services.bugsigdb_analyzer.parsing import _classify_section_title
from app.services.chunk_reranking import ChunkReRanker
from app.utils.credential_masking import mask_string

# --- word and phrase matching ----------------------------------------------


def test_lookup_matcher_requires_whole_words_and_phrases():
    matcher = LookupMatcher({"rat": ("Rat", "R"), "mus musculus": ("Mouse", "M")})
    assert matcher.match_longest("in the laboratory") is None
    assert matcher.match_longest("a rat.") == ("rat", ("Rat", "R"))
    assert matcher.match_longest("mus musculusx strain") is None
    assert matcher.match_longest("(mus musculus)") == ("mus musculus", ("Mouse", "M"))


def test_substring_words_do_not_match_lookup_keys():
    assert normalize_host_species("processed in the laboratory").ontology_id == ""
    assert normalize_body_site("semicolon separated").ontology_id == ""


def test_host_species_ambiguity_rules():
    ambiguous = normalize_host_species("mice and rats")
    assert ambiguous.status == "PARTIALLY_PRESENT"
    assert ambiguous.candidates == (("Rattus norvegicus", "NCBITaxon:10116"),)
    strain = normalize_host_species("C57BL/6 with mice")
    assert (strain.label, strain.status, strain.mapping_confidence) == (
        "Mus musculus",
        "PRESENT",
        1.0,
    )


# --- British spelling -------------------------------------------------------


@pytest.mark.parametrize(
    "british, american",
    [
        ("Faecal samples", "fecal samples"),
        ("Oestrogen and OESOPHAGEAL", "estrogen and esophagEAL"),
        ("LEUKAEMIA", "leukemia"),
        ("leukaemic", "leukemic"),
        ("ischaemic haemorrhagic paediatric", "ischemic hemorrhagic pediatric"),
        ("Caesarean colour tumour", "cesarean color tumor"),
        (
            "haematoma haemolytic anaemic oedematous",
            "hematoma hemolytic anemic edematous",
        ),
        ("oestrus oestradiol", "estrus estradiol"),
        ("Estonia", "Estonia"),
        ("oesophagus", "esophagus"),
        # Current behavior: the "faecal" stem also rewrites the genus name.
        ("Faecalibacterium", "fecalibacterium"),
    ],
)
def test_normalize_spelling(british, american):
    assert normalize_spelling(british) == american


# --- sequencing type ---------------------------------------------------------


@pytest.mark.parametrize(
    "text, label, confidence",
    [
        ("16S rRNA gene", "16S", 1.0),
        ("V3-V4 region", "16S", 1.0),
        ("V4 hypervariable region", "16S", 1.0),
        ("V4 variable region", "16S", 1.0),
        ("V4 region", "16S", 1.0),
        ("18S rRNA", "18S", 1.0),
        ("ITS2", "ITS / ITS2", 1.0),
        ("its1 region", "ITS / ITS2", 1.0),
        ("shotgun metagenomics", "WMS", 1.0),
        ("WMS", "WMS", 1.0),
        ("qPCR of Bacteroides", "PCR", 1.0),
        ("PCR amplification", "PCR", 0.7),
        # Misleading occurrences in unrelated words.
        ("results and limits of its use", "", 0.5),
        ("PCRs were run", "", 0.5),
        ("MiSeq Reagent Kit v3", "", 0.5),
        ("v4 variable regions", "16S", 1.0),
        ("v4 variableregion", "", 0.5),
    ],
)
def test_sequencing_type_detection(text, label, confidence):
    term = normalize_sequencing_type(text)
    assert (term.label, term.mapping_confidence) == (label, confidence)


# --- sample size -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, label, confidence",
    [
        ("published in 2019 with 37 of them", "37", 0.7),
        ("In 2018, 45% responded", "In 2018, 45% responded", 0.5),
        ("In 1999, 2100 percent", "In 1999, 2100 percent", 0.5),
        ("from 20190 records", "20190", 0.7),
        ("between 199 and 300", "199", 0.7),
        ("sixty-eight children", "68", 1.0),
        ("98 cases and 45 controls, for a total of 143 participants", "143", 0.9),
        ("In 2019, 65 volunteers were enrolled", "65", 0.9),
        ("fifty percent", "fifty percent", 0.5),
        ("1,234", "1234", 1.0),
    ],
)
def test_sample_size_resolution(raw, label, confidence):
    term = normalize_sample_size(raw)
    assert (term.label, term.mapping_confidence) == (label, confidence)


# --- disease phrases ----------------------------------------------------------


@pytest.mark.parametrize(
    "text, phrase",
    [
        ("gut microbiota in colorectal cancer patients", "colorectal cancer"),
        ("patients with type 2 diabetes were recruited", "type 2 diabetes"),
        ("we studied healthy volunteers", None),
    ],
)
def test_find_disease_phrase(text, phrase):
    assert _find_disease_phrase(text) == phrase


@pytest.mark.parametrize(
    "current, new, expected",
    [
        ("periodontitis", "severe periodontitis", True),
        ("tuberculosis", "multidrug-resistant tuberculosis", True),
        ("colorectal cancer", "stage iii colorectal cancer", True),
        ("colorectal cancer", "stage 2b colorectal  cancer", True),
        ("colorectal cancer", "early-onset colorectal cancer", True),
        ("colorectal cancer", "iii colorectal cancer", False),
        ("colitis", "ulcerative colitis", False),
        ("Crohn disease", "crohn--disease", True),
    ],
)
def test_only_adds_qualifiers(current, new, expected):
    assert _only_adds_qualifiers(current, new) is expected


def test_human_cue_shared_by_heuristic_and_postprocess():
    text = "Fecal samples from 40 participants with ulcerative colitis"
    assert _heuristic_payload_from_text(text)["host_species_raw"] == "human"
    absent = {"host_species": {"status": "ABSENT"}}
    patched = _postprocess_field_results(absent, text)["host_species"]
    assert patched["value"] == "Homo sapiens"
    mouse = _postprocess_field_results(absent, "participants and mice")
    assert mouse["host_species"]["status"] == "ABSENT"


# --- section classification ---------------------------------------------------


@pytest.mark.parametrize(
    "title, section",
    [
        ("Materials and Methods", "METHODS"),
        ("Supplementary Material", "SUPPLEMENTARY"),
        ("Probiotic supplementation", "OTHER"),
        ("Study\n design", "METHODS"),
        ("Background", "INTRODUCTION"),
        ("Results and Discussion", "RESULTS"),
        ("Patients and results", "METHODS"),
        ("FULL TEXT", "FULL_TEXT"),
        ("Conclusions", "DISCUSSION"),
        ("Appendix A", "SUPPLEMENTARY"),
    ],
)
def test_section_classification(title, section):
    assert _classify_section_title(title) == section


# --- credential masking -------------------------------------------------------


def test_masking_redacts_credentials_and_keeps_surrounding_text():
    google = "AIza" + "B" * 35
    openai = "sk-proj-" + "a1b2c3d4" * 3
    text = (
        f"key {google} and {openai}; header Bearer abc.def-ghi_jkl123; "
        'password=hunter2hunter2 {"api_key": "s3cr3tvalue/xyz=="} PMID 31234567'
    )
    masked = mask_string(text)
    for secret in (
        google,
        openai,
        "abc.def-ghi_jkl123",
        "hunter2hunter2",
        "s3cr3tvalue",
    ):
        assert secret not in masked
    assert "PMID 31234567" in masked
    assert masked.startswith("key ") and "Bearer " in masked
    assert "risk-adjusted-regression-model" in mask_string(
        "a risk-adjusted-regression-model"
    )


# --- LLM response parsing -----------------------------------------------------


@pytest.mark.parametrize(
    "raw, parsed",
    [
        ('{"a": 1}', {"a": 1}),
        ("", {}),
        ("not json", {}),
        ('{"a": 1', {}),
        ('[{"a": 1}]', {"a": 1}),
        ('note {x} ```json\n{"a": 1}\n``` }', {"a": 1}),
    ],
)
def test_parse_json_object(raw, parsed):
    assert _parse_json_object(raw) == parsed


def test_rerank_response_parsing_is_safe():
    reranker = ChunkReRanker(rerank_method="keyword")
    assert reranker._parse_score_from_response_10_scale("") == 5.0
    assert reranker._parse_score_from_response_10_scale("SCORE: 12") == 10.0
    assert reranker._extract_reasoning("") is None
    assert reranker._extract_reasoning("SCORE: 7") is None
    assert reranker._extract_reasoning("SCORE: 7\nReasoning: on topic") == "on topic"


@pytest.mark.asyncio
async def test_keyword_score_tokenizes_query_words():
    reranker = ChunkReRanker(rerank_method="keyword")
    score = await reranker._calculate_keyword_score(
        "Gut microbiome", "gut, microbiome!"
    )
    assert score == 1.0
    assert await reranker._calculate_keyword_score("anything", "?!") == 0.0


# --- small normalization helpers ---------------------------------------------


@pytest.mark.parametrize(
    "obo_id, expected",
    [
        ("http://purl.obolibrary.org/obo/EFO_0002508", "EFO:0002508"),
        ("http://x/EFO_1/", "http://x/EFO:1/"),
        ("httpEFO_5", "httpEFO:5"),
        ("MONDO:0005148", "MONDO:0005148"),
    ],
)
def test_format_ontology_id(obo_id, expected):
    assert format_ontology_id(obo_id, "EFO") == expected


@pytest.mark.parametrize(
    "label",
    ["Parkinson's disease", "PARKINSON’S  DISEASE", " parkinson`s -- disease "],
)
def test_vocabulary_key_folds_case_apostrophes_and_punctuation(label):
    assert _key(label) == "parkinsons disease"
