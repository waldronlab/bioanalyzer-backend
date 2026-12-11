"""Regressions for British-spelling normalization and sample-size parsing."""

import pytest

from app.normalization.sample_size import normalize_sample_size
from app.normalization.types import normalize_spelling
from app.services.bugsigdb_analyzer.field_extraction import (
    _heuristic_payload_from_text,
)

# --- British spelling: taxon names are not rewritten -------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Faecalibacterium",
        "faecalibacterium",
        "FAECALIBACTERIUM",
        "Faecalibacterium prausnitzii",
        "Faecalibaculum rodentium",
        "Faecalicatena",
        "Enterococcus faecalis",
        "Haemophilus",
        "haemophilus parainfluenzae",
        "Staphylococcus haemolyticus",
        "Vibrio parahaemolyticus",
        "Mannheimia haemolytica",
        "Arcanobacterium haemolyticum",
        "Gemella haemolysans",
        "Haematobacter",
        "Haemoproteus",
    ],
)
def test_spelling_keeps_taxon_names(text):
    assert normalize_spelling(text) == text


@pytest.mark.parametrize(
    "british, american",
    [
        ("Haemophilus influenzae infection", "Haemophilus influenzae infection"),
        ("Faecalibacterium in faecal samples", "Faecalibacterium in fecal samples"),
        ("Faecal samples", "fecal samples"),
        ("faeces", "feces"),
        ("faecally", "fecally"),
        ("faecaliths", "fecaliths"),
        ("LEUKAEMIA", "leukemia"),
        ("Oestrogen and OESOPHAGEAL", "estrogen and esophagEAL"),
        ("haemoglobin haemorrhage haemolytic", "hemoglobin hemorrhage hemolytic"),
        ("haemolysis haemolysin haemostasis", "hemolysis hemolysin hemostasis"),
        ("haemophilia haemophiliac", "hemophilia hemophiliac"),
        ("haematogenous haematoma haematuria", "hematogenous hematoma hematuria"),
        ("haemoperitoneum haemodialysis", "hemoperitoneum hemodialysis"),
        ("Haematologica", "hematologica"),
        ("paediatric anaemia", "pediatric anemia"),
        ("myxoedema papilloedema", "myxedema papilledema"),
        ("gastro-oesophageal reflux", "gastro-esophageal reflux"),
        ("angio-oedema", "angio-edema"),
    ],
)
def test_spelling_still_converts_ordinary_words(british, american):
    assert normalize_spelling(british) == american


@pytest.mark.parametrize(
    "american",
    [
        "gastroesophageal reflux disease",
        "Tracheoesophageal fistula",
        "hereditary angioedema",
        "pharyngoesophageal",
        "retroesophageal",
        "bronchoesophageal",
    ],
)
def test_spelling_leaves_american_compounds_alone(american):
    assert normalize_spelling(american) == american


@pytest.mark.parametrize(
    "british, american",
    [
        ("transoesophageal echocardiography", "transesophageal echocardiography"),
        ("perioesophageal", "periesophageal"),
        ("intraoesophageal", "intraesophageal"),
        ("suboesophageal", "subesophageal"),
        ("gastrooesophageal", "gastroesophageal"),
        ("Oesophageal cancer", "esophageal cancer"),
        ("angiooedema", "angioedema"),
        ("lymphoedema", "lymphedema"),
    ],
)
def test_spelling_converts_british_oesophageal_and_oedema_compounds(british, american):
    assert normalize_spelling(british) == american


@pytest.mark.parametrize(
    "text",
    [
        "Tritrichomonas foetus",
        "Tritrichomonas foetus infection",
        "s__Tritrichomonas foetus",
        "T. foetus",
        "Mycoplasma haemofelis",
        "Candidatus Mycoplasma haemominutum",
    ],
)
def test_spelling_keeps_species_epithets(text):
    assert normalize_spelling(text) == text


@pytest.mark.parametrize(
    "british, american",
    [
        ("Foetal haemoglobin", "fetal hemoglobin"),
        ("Human foetus", "Human fetus"),
        ("The foetus", "The fetus"),
        ("Maintenance haemodialysis", "Maintenance hemodialysis"),
        ("Baseline faecal calprotectin", "Baseline fecal calprotectin"),
        ("Plasma haemoglobin", "Plasma hemoglobin"),
        ("Pernicious anaemia", "Pernicious anemia"),
        ("U.K. faecal samples", "U.K. fecal samples"),
        ("Non anaemic", "Non anemic"),
    ],
)
def test_spelling_converts_capitalised_ordinary_words(british, american):
    assert normalize_spelling(british) == american


# --- sample size: only well-formed numbers become counts ---------------------


@pytest.mark.parametrize(
    "raw, label, status, confidence",
    [
        # valid plain and thousands-separated numbers
        ("123 participants", "123", "PRESENT", 0.9),
        ("1,234 participants", "1234", "PRESENT", 0.9),
        ("12,345 samples", "12345", "PRESENT", 0.9),
        ("1,234,567", "1234567", "PRESENT", 1.0),
        ("a total of 1,234 participants", "1234", "PRESENT", 0.9),
        ("n=250", "250", "PRESENT", 0.7),
        ("approximately 500 subjects", "500", "PRESENT", 0.9),
        # publication years and percentages
        ("2024 participants", "2024", "PRESENT", 0.9),
        ("2,019 samples", "2019", "PRESENT", 0.9),
        ("50% of participants", "50% of participants", "PARTIALLY_PRESENT", 0.5),
        ("1,2,3%", "1,2,3%", "PARTIALLY_PRESENT", 0.5),
        # malformed comma groups are not counts on any path
        ("1,2,3", "1,2,3", "PARTIALLY_PRESENT", 0.5),
        ("12,34", "12,34", "PARTIALLY_PRESENT", 0.5),
        ("1,2,3 participants", "1,2,3 participants", "PARTIALLY_PRESENT", 0.5),
        ("1,2345 patients", "1,2345 patients", "PARTIALLY_PRESENT", 0.5),
        ("total of 1,2,3", "total of 1,2,3", "PARTIALLY_PRESENT", 0.5),
        (
            "In 2019, 1,2,3 volunteers",
            "In 2019, 1,2,3 volunteers",
            "PARTIALLY_PRESENT",
            0.5,
        ),
        # ...and are skipped, so a later valid number still resolves
        ("1,2,3 participants and 40 controls", "40", "PRESENT", 0.9),
        ("a total of 1,2,3 and 40 cases", "40", "PRESENT", 0.9),
        ("1,2,3 and 45", "45", "PRESENT", 0.7),
        ("published in 2019 with 1,2,3 of 45", "45", "PRESENT", 0.7),
        ("0,5 mg in 30", "30", "PRESENT", 0.7),
        # comma-space lists and trailing commas are not malformed numbers
        ("45, 60 and 70", "45", "PRESENT", 0.7),
        ("45, 60 and 70 patients", "70", "PRESENT", 0.9),
        ("1,000, 2,000 samples", "2000", "PRESENT", 0.9),
        ("45, patients", "45", "PRESENT", 0.9),
    ],
)
def test_sample_size_number_formats(raw, label, status, confidence):
    term = normalize_sample_size(raw)
    assert (term.label, term.status, term.mapping_confidence) == (
        label,
        status,
        confidence,
    )


# --- heuristic fallback: same number rules as normalize_sample_size ---------


@pytest.mark.parametrize(
    "text, count",
    [
        ("1,2,3 participants", None),
        ("12,34 patients", None),
        ("n = 1,2,3", None),
        ("n=12,34", None),
        ("12,34,567 patients", None),
        ("1,2345 patients", None),
        ("45,60 patients", None),
        ("1,234 participants", 1234),
        ("12,345 participants", 12345),
        ("n = 129,155", 129155),
        ("Population-based cohort (n = 129,155) and 40 patients.", 129155),
        ("1,234,567 participants", 1234567),
        ("n = 250", 250),
        ("n = 123456", None),
        ("50% of participants", None),
        ("2024 participants", 2024),
        ("1,2,3 participants and 40 controls", 40),
        ("n = 45, 60 controls", 45),
        ("45, 60 and 70 patients", 70),
        ("1,000, 2,000 samples", 2000),
    ],
)
def test_heuristic_sample_size(text, count):
    assert _heuristic_payload_from_text(text)["sample_size_raw"] == count


@pytest.mark.parametrize(
    "text",
    ["1,2,3 participants", "12,34 patients", "1,234 participants", "n = 129,155"],
)
def test_heuristic_and_normalizer_agree_on_single_counts(text):
    heuristic = _heuristic_payload_from_text(text)["sample_size_raw"]
    term = normalize_sample_size(text)
    normalized = int(term.label) if term.label.isdecimal() else None
    assert heuristic == normalized
