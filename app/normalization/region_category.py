"""Coarse search levels for tags: body region and condition category.

`body_region(label, ontology_id)` and `condition_category(label, ontology_id)`
place any body-site / condition tag, with or without an ontology ID, in one
of the fixed keys of `app.normalization.coarse_levels`. Order:

  1. ID lookup in the reviewed table (`data/body_region_map.json`,
     `data/condition_category_map.json`; built by
     scripts/eval/build_coarse_maps.py and reviewed by hand).
  2. Exact match of the normalized label against the table's labels.
  3. Keyword rules over the normalized label, for free text without an ID
     ("breast tissue", "gastric mucosal", "antibiotic exposure").

Returns None when nothing matches: unknown free text is never guessed into
"other". Offline; the tables are loaded once.
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Pattern, Tuple

from app.normalization.coarse_levels import CATEGORY_KEYS, REGION_KEYS
from app.normalization.text import normalize_lookup_text
from app.normalization.types import normalize_spelling

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"
BODY_REGION_MAP = DATA_DIR / "body_region_map.json"
CONDITION_CATEGORY_MAP = DATA_DIR / "condition_category_map.json"


def _rules(pairs: List[Tuple[str, str]]) -> List[Tuple[str, Pattern[str]]]:
    return [(key, re.compile(pattern)) for key, pattern in pairs]


# Keyword rules over the normalized (lowercase, singular, American-spelling)
# label. First match wins, so order resolves conflicts: pharynx/throat/tonsil
# are airway before "oral" is seen; lymph nodes are "other" before "cervical"
# could read as the uterine cervix; mouth before gut. Every alternative is a
# whole word or a word prefix anchored at a word boundary ("oral" never
# matches inside "peroral"; "anal" never inside "canal").
BODY_KEYWORDS = _rules(
    [
        ("other", r"\blymph node|\blymphoid|\bliver\b|\bhepatic\b|\bbrain\b"),
        ("eye", r"\b(eye|ocular|conjunctiv\w*|cornea\w*|tear|lacrimal|eyelid)\b"),
        ("breast", r"\b(breast|mammary|milk|colostrum|nipple|areola)\b"),
        (
            "airway",
            r"\b(pharyn\w*|throat|tonsil\w*|nasopharyn\w*|oropharyn\w*|"
            r"hypopharyn\w*|laryn\w*|epiglott\w*|adenoid)\b",
        ),
        (
            "mouth",
            r"\b(oral|mouth|saliva\w*|dental|dentin\w*|teeth|tooth|tongue|"
            r"gingiv\w*|gums?|buccal|periodont\w*|subgingival|supragingival|"
            r"palat\w*|enamel|caries|endodontic|root canal)\b",
        ),
        (
            "airway",
            r"\b(nasal|nose|nare|nares|nostril|lung|airway|bronch\w*|trachea\w*|"
            r"sputum|respiratory|pulmonary|alveolar|lavage|balf?|pleura\w*|sinus)\b",
        ),
        (
            "gut",
            r"\b(feces|stool|fecal|meconium|rectal|rectum|colon|colonic|"
            r"colorectal|colorectum|sigmoid|intestin\w*|gut|ileum|ileal|"
            r"jejun\w*|duoden\w*|cecum|caecum|cecal|gastric|stomach|esophag\w*|"
            r"bowel|anal|anus|digestive|gastrointestinal|enteric|appendix|"
            r"ileocecal|mucosa-associated)\b",
        ),
        (
            "skin",
            r"\b(skin|cutaneous|dermal|derm\w*|epiderm\w*|stratum corneum|"
            r"scalp|axilla\w*|wound|forehead|antecubital|popliteal|forearm|"
            r"palm|toe web|umbilic\w*|hair|nail)\b",
        ),
        (
            "urogenital",
            r"\b(vagina\w*|cervix|cervico\w*|cervical|"
            r"uter\w*|endometri\w*|placenta\w*|amniotic|bladder|urin\w*|"
            r"urethra\w*|penile|penis|semen|seminal|sperm|ovar\w*|"
            r"genital|vulva\w*|prostat\w*|testi\w*|kidney|renal|"
            r"fallopian|follicular fluid|coronal sulcus)\b",
        ),
        ("blood", r"\b(blood|serum|plasma|whole blood)\b"),
    ]
)

# Condition keyword rules. "disease activity/severity/outcome..." first (a
# study-design contrast, not a disease), then disease groups (a disease named in a
# treatment phrase - "HIV" in "antiretroviral therapy in HIV" - is what a
# search should find), then the non-disease comparisons, diet before drugs
# ("response to diet" is a diet contrast). "anti-" drug words
# are written so "antiviral"/"antiretroviral" never read as "viral".
CONDITION_KEYWORDS = _rules(
    [
        (
            "study design or method",
            r"\bdisease (activity|severity|outcome|progression|stage|status|"
            r"duration|subtype|phenotype)\b",
        ),
        (
            "cancer",
            r"(cancer|carcinoma|\btumor(?! necrosis)|neoplas|adenoma|lymphoma|leukemia|"
            r"melanoma|sarcoma|myeloma|glioma|malignan|metasta)",
        ),
        (
            "infection",
            r"(infect|\bhiv\b|\baids\b|covid|sars-cov|tubercul|sepsis|\bseptic\b|"
            r"malaria|vaginosis|pylori|\bvirus|\bviral\b|helminth|parasit|"
            r"candid|hepatitis [bc]\b|\bhpv\b|herpes|\bhsv\b|influenza|\bflu\b|"
            r"pneumonia|ascari|syphilis|chlamydia|gonorr|cholera|shigell|"
            r"salmonell|difficile|mycos|fungal)",
        ),
        (
            "metabolic disease",
            r"(obes|overweight|diabet|metabolic syndrome|fatty liver|\bnafld\b|"
            r"\bmafld\b|\bmasld\b|dyslipid|hyperlip|hypercholesterol|\bgout\b|"
            r"insulin resistan|hyperuric|hyperglyc|hypoglyc|ketoacidosis)",
        ),
        (
            "digestive disease",
            r"(bowel|colitis|crohn|celiac|cirrho|constipat|diarrhea|"
            r"pancreatit|enterocolitis|gastritis|reflux|\bgerd\b|dyspeps|"
            r"\bibs\b|\bibd\b|liver disease|cholangit|gastroenter|"
            r"steatohepat|pouchitis|diverticul)",
        ),
        (
            "immune or allergic disease",
            r"(allerg|autoimmun|rheumatoid|arthritis|lupus|psoria|"
            r"multiple sclerosis|asthma|eczema|atopic|spondyl|graft.versus.host|"
            r"\bgvhd\b|sjogren|vitiligo|immunodeficien|hidradenitis)",
        ),
        (
            "neurological or psychiatric",
            r"(parkinson|alzheimer|autis|\basd\b|depress|schizo|bipolar|anxiety|"
            r"dementia|epilep|attention deficit|\badhd\b|stroke|cognitive|"
            r"migraine|\bneuro(log|path|degen|develop|psych)\w*|psychiatr|\bmental\b)",
        ),
        (
            "other disease",
            r"(disease|disorder|syndrome|\bfever|lesion|ulcer|failure|"
            r"insufficiency|injury|\bpolyp|hypertension|periodont|gingivitis|"
            r"caries|glaucoma|uveitis|\bacne\b|rosacea|fracture|osteopor|anemia|"
            r"inflammat|atheroscl|cardiovascular|infertil|endometriosis|"
            r"preeclampsia|cyst\b)",
        ),
        (
            "diet",
            r"(diet|food|nutri|nourish|intake|consum|supplement|fasting|fiber|"
            r"prebiot|vegetarian|vegan|eating|\bmeal|beverage|coffee|\btea\b|"
            r"inulin|oligosacchar|weight loss|calori)",
        ),
        (
            "drug or treatment",
            r"(antibiot|antimicrob|antiviral|antiretrovir|antifung|\bdrug|"
            r"therap|treatment|response to|probiot|synbiot|surg|transplant|"
            r"vaccin|medicat|inhibitor|regimen|dialysis|\bart\b|\bcart\b|"
            r"administration|appendectomy|ectomy\b|chemoradiat|radiation)",
        ),
        (
            "pregnancy, birth or early life",
            r"(pregnan|gestation|\bbirth|deliver|cesarean|c-section|"
            r"breast ?feed|breastfe|\binfant|neonat|preterm|premature|\bwean|"
            r"formula|newborn|postpartum|perinatal|maternal|lactation|"
            r"\bchild)",
        ),
        (
            "environment or lifestyle",
            r"(smok|tobacco|alcohol|exercise|physical activity|pollut|"
            r"particulate|\bpm ?2\.?5\b|urban|rural|geograph|country|occupation|"
            r"housing|residen|season|altitude|lifestyle|sleep|exposure|"
            r"socioeconomic|travel|living|environment|nanoparticle)",
        ),
        (
            "host characteristic",
            r"(\bage\b|aging|elderly|older adult|centenarian|\bsex\b|gender|"
            r"body mass|\bbmi\b|ethnic|\brace\b|genotype|\bweight|height|"
            r"ancestry|menopaus|polymorphism|stool consistency|bristol|"
            r"blood group|secretor)",
        ),
        (
            "study design or method",
            r"(sampl|method|protocol|storage|sequenc|time ?point|severity|"
            r"\bstage|progression|extraction|\bsite\b|location|\bgrade|duration|"
            r"subgroup|classification|subtype|tissue type|outcome|activity|"
            r"compartment|batch|preservation)",
        ),
    ]
)


def _norm_label(text: str) -> str:
    return normalize_spelling(normalize_lookup_text(text or ""))


def _norm_id(curie: str) -> str:
    return (curie or "").strip().upper()


@lru_cache(maxsize=None)
def _table(path: str, kind: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """({CURIE: value}, {normalized label: value}) from one JSON table.
    A label that maps to two different values is left out of the label
    index (ambiguous)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning("Coarse-level table %s not loaded: %s", path, type(e).__name__)
        return {}, {}
    by_id: Dict[str, str] = {}
    by_label: Dict[str, str] = {}
    ambiguous = set()
    for curie, entry in data.items():
        value = (entry or {}).get(kind)
        if not value:
            continue
        by_id[_norm_id(curie)] = value
        label = _norm_label((entry or {}).get("label", ""))
        if not label or label in ambiguous:
            continue
        if by_label.get(label, value) != value:
            ambiguous.add(label)
            by_label.pop(label, None)
            continue
        by_label[label] = value
    return by_id, by_label


def _first_keyword(
    rules: List[Tuple[str, Pattern[str]]], normalized: str
) -> Optional[str]:
    for key, pattern in rules:
        if pattern.search(normalized):
            return key
    return None


def keyword_region(label: str) -> Optional[str]:
    """Region from keyword rules alone (no table), or None."""
    return _first_keyword(BODY_KEYWORDS, _norm_label(label))


def keyword_category(label: str) -> Optional[str]:
    """Category from keyword rules alone (no table), or None."""
    return _first_keyword(CONDITION_KEYWORDS, _norm_label(label))


def _exact(path: Path, kind: str, label: str) -> Optional[str]:
    _, by_label = _table(str(path), kind)
    normalized = _norm_label(label)
    return by_label.get(normalized) if normalized else None


def table_region(label: str) -> Optional[str]:
    """Region only when the label is a term in the reviewed table (exact
    normalized match; no keyword rules), else None."""
    return _exact(BODY_REGION_MAP, "region", label)


def table_category(label: str) -> Optional[str]:
    """Category only when the label is a term in the reviewed table (exact
    normalized match; no keyword rules), else None."""
    return _exact(CONDITION_CATEGORY_MAP, "category", label)


def _lookup(
    path: Path,
    kind: str,
    rules: List[Tuple[str, Pattern[str]]],
    label: str,
    ontology_id: str,
) -> Optional[str]:
    by_id, by_label = _table(str(path), kind)
    oid = _norm_id(ontology_id)
    if oid and oid in by_id:
        return by_id[oid]
    normalized = _norm_label(label)
    if not normalized:
        return None
    if normalized in by_label:
        return by_label[normalized]
    return _first_keyword(rules, normalized)


def body_region(label: str, ontology_id: str = "") -> Optional[str]:
    """One of `coarse_levels.REGION_KEYS` for a body-site tag, or None."""
    region = _lookup(BODY_REGION_MAP, "region", BODY_KEYWORDS, label, ontology_id)
    return region if region in REGION_KEYS else None


def condition_category(label: str, ontology_id: str = "") -> Optional[str]:
    """One of `coarse_levels.CATEGORY_KEYS` for a condition tag, or None."""
    category = _lookup(
        CONDITION_CATEGORY_MAP, "category", CONDITION_KEYWORDS, label, ontology_id
    )
    return category if category in CATEGORY_KEYS else None
