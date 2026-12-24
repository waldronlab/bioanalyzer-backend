"""app.normalization.text: conservative lookup-text normalization."""

import pytest

from app.normalization.text import normalize_lookup_text, singularize


@pytest.mark.parametrize(
    "text, expected",
    [
        ("mesenteric lymph nodes", "mesenteric lymph node"),
        ("Mesenteric  Lymph\tNodes.", "mesenteric lymph node"),
        ("breast tissues", "breast tissue"),
        ("Tonsils", "tonsil"),
        ("intestinal biopsies", "intestinal biopsy"),
        ("ovaries", "ovary"),
        ("lungs", "lung"),
        ("abscesses", "abscess"),
        ("viruses", "virus"),
        ("sinuses", "sinus"),
        ("rashes", "rash"),
        ("patches", "patch"),
        ("eyes", "eye"),
        ("teeth", "tooth"),
        ("colorectal polyps", "colorectal polyp"),
        ("  (conjunctival swabs);  ", "conjunctival swab"),
    ],
)
def test_plurals_become_singular(text, expected):
    assert normalize_lookup_text(text) == expected


@pytest.mark.parametrize(
    "word",
    [
        # explicit exceptions
        "feces",
        "faeces",
        "nares",
        "diabetes",
        "herpes",
        "species",
        "series",
        "caries",
        "measles",
        "meninges",
        "testes",
        "graves",
        "williams",
        # Latin/Greek singular endings
        "bronchus",
        "pancreas",
        "colitis",
        "psoriasis",
        "sepsis",
        "lupus",
        "pelvis",
        "status",
        "abscess",
        "mucous",
        # no trailing s at all
        "mucosa",
        "saliva",
        "bacteria",
        "vagina",
        # too short to touch
        "gums",
        "aids",
        "ibds",
    ],
)
def test_words_never_mangled(word):
    assert normalize_lookup_text(word) == word


def test_acronyms_are_lowercased_but_never_singularized():
    assert normalize_lookup_text("AIDS") == "aids"
    assert normalize_lookup_text("PCOS patients") == "pcos patient"
    assert normalize_lookup_text("ARDS") == "ards"


def test_inner_punctuation_kept_and_edges_stripped():
    assert normalize_lookup_text("Crohn's disease") == "crohn's disease"
    assert normalize_lookup_text("COVID-19") == "covid-19"
    assert normalize_lookup_text("type 2 diabetes.") == "type 2 diabetes"
    assert normalize_lookup_text('"stool samples"') == "stool sample"
    assert normalize_lookup_text("causes") == "cause"
    assert normalize_lookup_text("headaches") == "headache"


def test_empty_and_none():
    assert normalize_lookup_text("") == ""
    assert normalize_lookup_text(None) == ""
    assert normalize_lookup_text("  ...  ") == ""


def test_singularize_word_level():
    assert singularize("nodes") == "node"
    assert singularize("feces") == "feces"
    assert singularize("node") == "node"
