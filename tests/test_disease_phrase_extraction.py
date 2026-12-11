"""Regression tests for _find_disease_phrase on possessive disease names.

The filler-word slot had no apostrophe, so "crohn's disease patients" could
only match from the "s" after the apostrophe and returned "s disease".
"""

import pytest

pytest.importorskip("defusedxml")

from app.services.bugsigdb_analyzer import (
    _find_disease_phrase,
    _heuristic_payload_from_text,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("crohn's disease patients", "crohn's disease"),
        ("the study of crohn's disease patients", "crohn's disease"),
        ("patients with crohn's disease", "crohn's disease"),
        ("patients with parkinson’s disease", "parkinson’s disease"),
        ("parkinson’s disease patients were enrolled", "parkinson’s disease"),
        ("subjects diagnosed with alzheimer's disease.", "alzheimer's disease"),
        ("stool from (alzheimer’s disease patients)", "alzheimer’s disease"),
        ("we enrolled crohn's disease patients, and 20 controls", "crohn's disease"),
        (
            "patients with early-onset parkinson's disease",
            "early-onset parkinson's disease",
        ),
        ("gut microbiota in crohn's disease patients", "crohn's disease"),
        ("individuals with down's syndrome; controls", "down's syndrome"),
    ],
)
def test_possessive_disease_names(text, expected):
    assert _find_disease_phrase(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("crohn's-like disease patients", "crohn's-like disease"),
        ("that's disease patients", "disease"),
    ],
)
def test_never_returns_apostrophe_fragment(text, expected):
    assert _find_disease_phrase(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("the patients' disease was mild", None),
        ("patients' samples were sequenced", None),
        ("the patients' crohn's disease patients", "crohn's disease"),
        ("'crohn disease patients'", "crohn disease"),
        ("‘crohn's disease patients’", "crohn's disease"),
        ("patients with 'crohn disease'", None),
    ],
)
def test_plural_possessives_and_quotes_stay_out_of_phrase(text, expected):
    assert _find_disease_phrase(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("patients with type 2 diabetes were recruited", "type 2 diabetes"),
        ("gut microbiota in colorectal cancer patients", "colorectal cancer"),
        ("we recruited rheumatoid arthritis patients", "rheumatoid arthritis"),
        ("parkinson disease patients and controls", "parkinson disease"),
        ("healthy volunteers were recruited", None),
    ],
)
def test_non_possessive_behaviour_unchanged(text, expected):
    assert _find_disease_phrase(text) == expected


def test_heuristic_payload_keeps_possessive_disease_name():
    payload = _heuristic_payload_from_text(
        "We studied Crohn's disease patients and healthy controls."
    )
    assert payload["condition_raw"] == "crohn's disease"


@pytest.mark.parametrize(
    "text, expected",
    [
        # Plural possessive: the apostrophe ends the word.
        ("graves' disease patients", "graves' disease"),
        ("patients with graves’ disease", "graves’ disease"),
        ("patients with early-onset graves' disease", "early-onset graves' disease"),
        ("graves' disease and hashimoto's disease patients", "hashimoto's disease"),
        # Accented names are matched whole, not from the accented letter on.
        ("sjögren's syndrome patients", "sjögren's syndrome"),
        ("patients with primary sjögren’s syndrome", "primary sjögren’s syndrome"),
        ("behçet's disease patients", "behçet's disease"),
        ("patients with ménière disease", "ménière disease"),
        # A sample noun's plural possessive never becomes part of a phrase.
        ("the patients' disease patients", "disease"),
        ("the controls' disease was mild", None),
        ("subjects' syndrome patients", "syndrome"),
        ("patients with the subjects' disease", None),
    ],
)
def test_plural_possessive_and_accented_names(text, expected):
    assert _find_disease_phrase(text) == expected
