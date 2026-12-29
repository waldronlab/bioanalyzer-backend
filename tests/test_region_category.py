"""app.normalization.region_category and its reviewed mapping tables."""

import json
import re

import pytest

from app.normalization import region_category as rc
from app.normalization.coarse_levels import CATEGORY_KEYS, REGION_KEYS

_CURIE_RE = re.compile(r"^[A-Z][A-Z0-9]*:[A-Za-z0-9_]+$")


def _load(path):
    pairs = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=lambda kv: kv
    )
    return pairs


# ---------------------------------------------------------------------------
# Table validity (no dependency on full_dump.csv, which is not committed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, kind, keys, min_size",
    [
        (rc.BODY_REGION_MAP, "region", REGION_KEYS, 230),
        (rc.CONDITION_CATEGORY_MAP, "category", CATEGORY_KEYS, 950),
    ],
)
def test_table_is_valid(path, kind, keys, min_size):
    pairs = _load(path)
    curies = [k for k, _ in pairs]
    assert len(curies) == len(set(curies)), "duplicate CURIE"
    assert len({c.upper() for c in curies}) == len(curies), "case duplicates"
    assert curies == sorted(curies), "table must stay sorted"
    assert len(curies) >= min_size
    for curie, entry in pairs:
        entry = dict(entry)
        assert _CURIE_RE.match(curie), curie
        assert curie == curie.upper(), curie
        assert set(entry) == {"label", kind}, curie
        assert entry["label"].strip(), curie
        assert entry[kind] in keys, (curie, entry[kind])


def test_body_table_is_uberon_only():
    assert all(c.startswith("UBERON:") for c, _ in _load(rc.BODY_REGION_MAP))


def test_tables_use_every_key():
    regions = {dict(e)["region"] for _, e in _load(rc.BODY_REGION_MAP)}
    categories = {dict(e)["category"] for _, e in _load(rc.CONDITION_CATEGORY_MAP)}
    assert regions == set(REGION_KEYS)
    assert categories == set(CATEGORY_KEYS)


@pytest.mark.parametrize(
    "curie, region",
    [
        ("UBERON:0001988", "gut"),  # feces
        ("UBERON:0007109", "gut"),  # meconium
        ("UBERON:0001836", "mouth"),  # saliva
        ("UBERON:0016484", "mouth"),  # subgingival dental plaque
        ("UBERON:0000167", "mouth"),  # oral cavity
        ("UBERON:0000341", "airway"),  # throat
        ("UBERON:0001728", "airway"),  # nasopharynx
        ("UBERON:0001729", "airway"),  # oropharynx
        ("UBERON:0007311", "airway"),  # sputum
        ("UBERON:0000945", "gut"),  # stomach
        ("UBERON:0001043", "gut"),  # esophagus
        ("UBERON:0000996", "urogenital"),  # vagina
        ("UBERON:0000995", "urogenital"),  # uterus
        ("UBERON:0001088", "urogenital"),  # urine
        ("UBERON:0001913", "breast"),  # milk
        ("UBERON:0000310", "breast"),  # breast
        ("UBERON:0001811", "eye"),  # conjunctiva
        ("UBERON:0002097", "skin"),  # skin of body
        ("UBERON:0000178", "blood"),  # blood
        ("UBERON:0002107", "other"),  # liver
    ],
)
def test_known_body_site_ids(curie, region):
    assert rc.body_region("", curie) == region


@pytest.mark.parametrize(
    "curie, category",
    [
        ("MONDO:0005575", "cancer"),  # colorectal cancer
        ("MONDO:0005011", "digestive disease"),  # Crohn's disease
        ("MONDO:0005109", "infection"),  # HIV infectious disease
        ("MONDO:0011122", "metabolic disease"),  # obesity
        ("MONDO:0013209", "metabolic disease"),  # NAFLD (not digestive)
        ("CHEBI:33281", "drug or treatment"),  # antimicrobial agent
        ("EFO:0000395", "pregnancy, birth or early life"),  # delivery method
        ("EFO:0004340", "host characteristic"),  # body mass index
        ("MONDO:0005180", "neurological or psychiatric"),  # Parkinson disease
        ("MONDO:0004979", "immune or allergic disease"),  # asthma
    ],
)
def test_known_condition_ids(curie, category):
    assert rc.condition_category("", curie) == category


# ---------------------------------------------------------------------------
# Lookup order: ID, then exact label, then keywords; None when unknown
# ---------------------------------------------------------------------------


@pytest.fixture
def tiny_tables(tmp_path, monkeypatch):
    body = tmp_path / "body.json"
    body.write_text(
        json.dumps(
            {
                "UBERON:1": {"label": "Weird site", "region": "eye"},
                "UBERON:2": {"label": "Ambiguous", "region": "gut"},
                "UBERON:3": {"label": "Ambiguous", "region": "skin"},
            }
        )
    )
    cond = tmp_path / "cond.json"
    cond.write_text(json.dumps({"EFO:1": {"label": "Odd label", "category": "diet"}}))
    monkeypatch.setattr(rc, "BODY_REGION_MAP", body)
    monkeypatch.setattr(rc, "CONDITION_CATEGORY_MAP", cond)
    yield
    rc._table.cache_clear()


def test_id_wins_over_label_and_keywords(tiny_tables):
    assert rc.body_region("saliva", "uberon:1") == "eye"


def test_exact_label_match_after_normalization(tiny_tables):
    assert rc.body_region("  WEIRD sites. ") == "eye"
    assert rc.condition_category("odd labels") == "diet"


def test_ambiguous_label_not_used(tiny_tables):
    assert rc.body_region("Ambiguous") is None


def test_unknown_id_falls_back_to_label_keywords(tiny_tables):
    assert rc.body_region("stool", "UBERON:999") == "gut"


def test_unknown_free_text_is_none_not_other(tiny_tables):
    assert rc.body_region("tumor biopsy") is None
    assert rc.body_region("mucosal") is None
    assert rc.body_region("") is None
    assert rc.condition_category("persistence") is None
    assert rc.condition_category("", "") is None


def test_missing_table_degrades_to_keywords(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "BODY_REGION_MAP", tmp_path / "nope.json")
    try:
        assert rc.body_region("feces", "UBERON:0001988") == "gut"
        assert rc.body_region("", "UBERON:0001988") is None
    finally:
        rc._table.cache_clear()


# ---------------------------------------------------------------------------
# Free-text keyword rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label, region",
    [
        # sample types go to their source region
        ("saliva", "mouth"),
        ("dental plaque", "mouth"),
        ("gingival crevicular fluid", "mouth"),
        ("feces", "gut"),
        ("faecal samples", "gut"),
        ("stool", "gut"),
        ("meconium", "gut"),
        ("rectal swabs", "gut"),
        ("sputum", "airway"),
        ("bronchoalveolar lavage fluid", "airway"),
        ("BALF", "airway"),
        ("urine", "urogenital"),
        ("semen", "urogenital"),
        ("cervicovaginal", "urogenital"),
        ("endometrial swabs", "urogenital"),
        ("breast milk", "breast"),
        ("breast tissue", "breast"),
        ("tears", "eye"),
        ("conjunctival swabs", "eye"),
        ("serum", "blood"),
        # free-text tags without an ID from the benchmark runs
        ("gastric mucosal", "gut"),
        ("sigmoid mucosal biopsies", "gut"),
        ("ileal biopsies", "gut"),
        ("colorectal carcinoma tissue", "gut"),
        ("upper throat near the epiglottis", "airway"),
        ("lower airway", "airway"),
        ("antecubital", "skin"),
        ("popliteal fossae", "skin"),
        ("penile (coronal sulcus)", "urogenital"),
        ("mesenteric lymph nodes", "other"),
        # boundary decisions from coarse_levels
        ("tonsils", "airway"),
        ("oropharyngeal swab", "airway"),
        ("tongue dorsum", "mouth"),
        ("oesophageal biopsy", "gut"),
    ],
)
def test_free_text_regions(label, region):
    assert rc.keyword_region(label) == region


@pytest.mark.parametrize(
    "label",
    [
        "peroral",  # "oral" inside a word
        "canal",  # "anal" inside a word
        "semicolon",  # "colon" inside a word
        "submucosal plaques",  # plaque without dental context
        "tumor",
        "right cheek",  # skin or buccal: ambiguous
    ],
)
def test_word_boundary_traps_give_none(label):
    assert rc.keyword_region(label) is None


def test_lymph_node_beats_cervical():
    assert rc.keyword_region("cervical lymph nodes") == "other"
    assert rc.keyword_region("cervical swab") == "urogenital"


@pytest.mark.parametrize(
    "label, category",
    [
        ("antibiotic exposure", "drug or treatment"),
        ("perinatal antibiotics", "drug or treatment"),
        ("antiretroviral therapy regimen", "drug or treatment"),
        ("antiviral treatment", "drug or treatment"),
        ("probiotic", "drug or treatment"),
        ("prebiotic", "diet"),
        ("walnut-enriched diet", "diet"),
        ("iron supplementation", "diet"),
        ("exclusive breastfeeding", "pregnancy, birth or early life"),
        ("cesarean section", "pregnancy, birth or early life"),
        ("PM 2.5 exposure", "environment or lifestyle"),
        ("geographic location", "environment or lifestyle"),
        ("stool consistency", "host characteristic"),
        ("disease activity", "study design or method"),
        ("severity", "study design or method"),
        ("HIV infection", "infection"),
        ("seasonal flu", "infection"),
        ("HSV-2 PCR status", "infection"),
        ("colorectal adenoma", "cancer"),
        ("tumour tissue", "cancer"),
        ("diabetic hypoglycemia", "metabolic disease"),
        ("superficial gastritis", "digestive disease"),
        ("atopic dermatitis", "immune or allergic disease"),
        ("autism", "neurological or psychiatric"),
        ("vocal cord polyps", "other disease"),
        ("FGT inflammation", "other disease"),
    ],
)
def test_free_text_categories(label, category):
    assert rc.keyword_category(label) == category


def test_viral_inside_antiviral_is_not_infection():
    assert rc.keyword_category("antiviral drug response") == "drug or treatment"


def test_table_lookups_match_only_exact_table_terms():
    """table_region/table_category answer only for terms in the reviewed
    tables (normalized: case and plural), never through keyword rules."""
    from app.normalization.region_category import table_category, table_region

    assert table_region("Saliva") == "mouth"
    assert table_region("rectal swab of piglets") is None
    assert table_category("asthma") == "immune or allergic disease"
    assert table_category("years since diagnosis") is None
    assert table_category("") is None
