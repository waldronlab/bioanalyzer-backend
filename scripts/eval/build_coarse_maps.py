#!/usr/bin/env python3
"""Draft the coarse body-region and condition-category tables.

Writes drafts of `app/normalization/data/body_region_map.json` and
`app/normalization/data/condition_category_map.json` ({CURIE: {"label",
"region"|"category"}}) for every body-site / condition ID BugSigDB uses
(from full_dump.csv), every ID the static body-site / condition lookups can
emit, a few extra sample types (EXTRA_BODY_IDS), and any IDs seen in
analysis results (--results).

The committed tables were drafted by this script and then reviewed by hand,
entry by entry. Hand corrections live in BODY_OVERRIDES / CONDITION_OVERRIDES
below, so a rerun reproduces the reviewed tables. By default an existing
table's entries are kept as they are (reviewed); only new IDs are drafted, so
the output must be reviewed again before committing. Use --redraft to ignore
the existing tables.

Draft rules, in order (first match wins):
  1. Hand override.
  2. Ontology ancestry (is_a and part_of; from the local ontology store when
     --ontology-db is given, else OLS4 hierarchicalAncestors): the term or
     one of its ancestors is an anchor term of a region / disease category
     (ANCHORS below).
  3. Label keywords (own label): the runtime free-text rules in
     app/normalization/region_category.py, so table and free text agree.
  4. Prefix default (CHEBI -> drug or treatment, ENVO/EXO -> environment...).
  5. Body site: "other"; condition: printed as UNASSIGNED for manual review.

Needs network (OLS4) for terms the local store lacks; OLS responses are
cached in --ols-cache. Never used at runtime.

Usage:
  python scripts/eval/build_coarse_maps.py --dump full_dump.csv \
      [--results run1/results.json ...] [--ols-cache /tmp/ols_terms.json] \
      [--ontology-db ontology_store/ontology_store.db] [--redraft] [--dry-run]
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.normalization.coarse_levels import CATEGORY_KEYS, REGION_KEYS  # noqa: E402
from app.normalization.ols import ancestor_ontologies  # noqa: E402
from app.normalization.region_category import (  # noqa: E402
    keyword_category,
    keyword_region,
)

DATA_DIR = ROOT / "app" / "normalization" / "data"
BODY_MAP = DATA_DIR / "body_region_map.json"
CONDITION_MAP = DATA_DIR / "condition_category_map.json"
OLS = "https://www.ebi.ac.uk/ols4/api/ontologies/{ont}/terms/{iri}"

# ---------------------------------------------------------------------------
# Body region rules
# ---------------------------------------------------------------------------

# (region, anchor IDs). Order matters: pharynx/tonsil are airway before the
# mouth and gut anchors see them; mouth before gut (UBERON puts the mouth in
# the digestive tract); breast before urogenital.
BODY_ANCHORS: List[Tuple[str, frozenset]] = [
    (
        "eye",
        frozenset(
            {
                "UBERON:0000970",  # eye
                "UBERON:0000019",  # camera-type eye
                "UBERON:0001811",  # conjunctiva
                "UBERON:0001827",  # secretion of lacrimal gland (tears)
            }
        ),
    ),
    (
        "breast",
        frozenset(
            {
                "UBERON:0000310",  # breast
                "UBERON:0001911",  # mammary gland
                "UBERON:0001913",  # milk
            }
        ),
    ),
    (
        "airway",
        frozenset(
            {
                "UBERON:0001042",  # chordate pharynx
                "UBERON:0006562",  # pharynx
                "UBERON:0002372",  # tonsil
                "UBERON:0001728",  # nasopharynx
            }
        ),
    ),
    (
        "mouth",
        frozenset(
            {
                "UBERON:0000165",  # mouth
                "UBERON:0000167",  # oral cavity
                "UBERON:0001836",  # saliva
                "UBERON:0016482",  # dental plaque
                "UBERON:0001091",  # calcareous tooth
                "UBERON:0003672",  # dentition
                "UBERON:0001723",  # tongue
                "UBERON:0001828",  # gingiva
                "UBERON:0003729",  # mouth mucosa
                "UBERON:0001044",  # saliva-secreting gland
            }
        ),
    ),
    (
        "airway",
        frozenset(
            {
                "UBERON:0001004",  # respiratory system
                "UBERON:0000065",  # respiratory tract
                "UBERON:0000004",  # nose
                "UBERON:0001707",  # nasal cavity
                "UBERON:0007311",  # sputum
            }
        ),
    ),
    (
        "gut",
        frozenset(
            {
                "UBERON:0001555",  # digestive tract
                "UBERON:0001988",  # feces
                "UBERON:0007109",  # meconium
                "UBERON:0000160",  # intestine
                "UBERON:0000945",  # stomach
                "UBERON:0001043",  # esophagus
            }
        ),
    ),
    (
        "skin",
        frozenset(
            {
                "UBERON:0002097",  # skin of body
                "UBERON:0000014",  # zone of skin
                "UBERON:0001003",  # skin epidermis
            }
        ),
    ),
    (
        "urogenital",
        frozenset(
            {
                "UBERON:0004122",  # genitourinary system
                "UBERON:0000990",  # reproductive system
                "UBERON:0001008",  # renal system
                "UBERON:0001088",  # urine
                "UBERON:0001968",  # semen
                "UBERON:0001987",  # placenta
                "UBERON:0000173",  # amniotic fluid
            }
        ),
    ),
    (
        "blood",
        frozenset(
            {
                "UBERON:0000178",  # blood
                "UBERON:0001977",  # blood serum
                "UBERON:0001969",  # blood plasma
            }
        ),
    ),
]

# Sample types and sites the extractor can produce that BugSigDB has not
# curated (yet); covered so their tags get a region by ID.
EXTRA_BODY_IDS: Dict[str, str] = {
    "UBERON:0000029": "lymph node",
    "UBERON:0000038": "follicular fluid",
    "UBERON:0000065": "respiratory tract",
    "UBERON:0000177": "pus",
    "UBERON:0000990": "reproductive system",
    "UBERON:0001004": "respiratory system",
    "UBERON:0001007": "digestive system",
    "UBERON:0001008": "renal system",
    "UBERON:0001089": "sweat",
    "UBERON:0001090": "synovial fluid",
    "UBERON:0001359": "cerebrospinal fluid",
    "UBERON:0001827": "secretion of lacrimal gland",
    "UBERON:0001866": "sebum",
    "UBERON:0002110": "gallbladder",
    "UBERON:0002297": "cerumen",
    "UBERON:0002371": "bone marrow",
    "UBERON:0002372": "tonsil",
    "UBERON:0004122": "genitourinary system",
    "UBERON:0007795": "ascitic fluid",
}

# Hand corrections after review (CURIE -> region). BugSigDB uses each of
# these only for skin swabs in skin-microbiome studies (canine atopic
# dermatitis, Yanomami/forensic/acne skin studies), so by usage they are
# skin, whatever the structure underneath (carpal bone, brachialis muscle).
_SKIN_BY_USAGE = (
    "UBERON:0000180",  # lateral lumbar region of abdomen
    "UBERON:0000916",  # abdomen
    "UBERON:0001435",  # carpal bone
    "UBERON:0001456",  # face
    "UBERON:0001506",  # brachialis muscle
    "UBERON:0001567",  # cheek (also the target of the "buccal" body-site key)
    "UBERON:0001691",  # external ear
    "UBERON:0001757",  # pinna
    "UBERON:0002102",  # forelimb
    "UBERON:0002356",  # perineum
    "UBERON:0003229",  # epithelium of elbow
    "UBERON:0006012",  # interdigital region
    "UBERON:0008199",  # chin (UBERON puts it in the mouth region)
    "UBERON:0008337",  # inguinal part of abdomen
    "UBERON:0018691",  # ventral side of post-anal tail ("anal" keyword)
    "UBERON:0036252",  # interdigital space
    "UBERON:3000977",  # body external integument structure (sea urchin)
)
BODY_OVERRIDES: Dict[str, str] = {
    **{c: "skin" for c in _SKIN_BY_USAGE},
    # external skin of the nose: skin, not airway (UBERON: part of nose)
    "UBERON:0015476": "skin",  # nose skin
    "UBERON:0012128": "skin",  # nose tip
    # penile skin is sampled in HIV/HPV urogenital studies
    "UBERON:0001331": "urogenital",  # skin of penis
    # vessel wall, not a blood sample
    "UBERON:0001981": "other",  # blood vessel
    "UBERON:0001007": "gut",  # digestive system (searched as "gut")
    "UBERON:0002297": "skin",  # cerumen (ear-canal skin secretion)
    "UBERON:0001089": "skin",  # sweat
    "UBERON:0001866": "skin",  # sebum
}

# ---------------------------------------------------------------------------
# Condition category rules
# ---------------------------------------------------------------------------

DISEASE_ANCHORS: List[Tuple[str, frozenset]] = [
    (
        "cancer",
        frozenset(
            {
                "EFO:0000616",  # neoplasm
                "MONDO:0005070",  # neoplasm
                "MONDO:0004992",  # cancer
                "EFO:0000311",  # cancer
                "HP:0002664",  # neoplasm (HP)
            }
        ),
    ),
    (
        "infection",
        frozenset(
            {
                "EFO:0005741",  # infectious disease
                "MONDO:0005550",  # infectious disease
                "HP:0032101",  # unusual infection
            }
        ),
    ),
    (
        "metabolic disease",
        frozenset(
            {
                "EFO:0000589",  # metabolic disease
                "MONDO:0005066",  # metabolic disease
                "EFO:0001073",  # obesity
                "MONDO:0011122",  # obesity disorder
                "EFO:0000400",  # diabetes mellitus
                "MONDO:0005015",  # diabetes mellitus
                "HP:0001939",  # abnormality of metabolism/homeostasis
            }
        ),
    ),
    (
        "digestive disease",
        frozenset(
            {
                "EFO:0000405",  # digestive system disease
                "MONDO:0004335",  # digestive system disorder
                "EFO:0001421",  # liver disease
                "MONDO:0005154",  # liver disorder
                "HP:0025031",  # abnormality of the digestive system
            }
        ),
    ),
    (
        "immune or allergic disease",
        frozenset(
            {
                "EFO:0000540",  # immune system disease
                "MONDO:0005046",  # immune system disorder
                "EFO:0005140",  # autoimmune disease
                "MONDO:0007179",  # autoimmune disease
                "EFO:0003785",  # allergy
                "MONDO:0005271",  # allergic disease
                "HP:0002715",  # abnormality of the immune system
            }
        ),
    ),
    (
        "neurological or psychiatric",
        frozenset(
            {
                "EFO:0000618",  # nervous system disease
                "MONDO:0005071",  # nervous system disorder
                "EFO:0000677",  # mental or behavioural disorder
                "MONDO:0002025",  # psychiatric disorder
                "MONDO:0005084",  # mental disorder
                "HP:0000707",  # abnormality of the nervous system
            }
        ),
    ),
]

# Non-disease anchors, applied after the keyword rules: EFO measurements,
# GO processes, cell types and proteins describe the host; EFO study designs
# describe the comparison.
NON_DISEASE_ANCHORS: List[Tuple[str, frozenset]] = [
    ("study design or method", frozenset({"EFO:0001426"})),  # study design
    (
        "host characteristic",
        frozenset(
            {
                "EFO:0001444",  # measurement
                "GO:0008150",  # biological_process
                "CL:0000000",  # cell
                "PR:000000001",  # protein
            }
        ),
    ),
]

OTHER_DISEASE_ANCHORS = frozenset(
    {
        "EFO:0000408",  # disease
        "MONDO:0000001",  # disease
        "MONDO:0700096",  # human disease
        "HP:0000118",  # phenotypic abnormality
    }
)

PREFIX_DEFAULTS: Dict[str, str] = {
    "CHEBI": "drug or treatment",
    "ENVO": "environment or lifestyle",
    "EXO": "environment or lifestyle",
    "PATO": "host characteristic",
    "GSSO": "host characteristic",
    "OBA": "host characteristic",
    "NCBITAXON": "infection",
}

# Hand corrections after review (CURIE -> category), grouped by reason.
_HOST = "host characteristic"
_DESIGN = "study design or method"
_ENV = "environment or lifestyle"
_DRUG = "drug or treatment"
_EARLY = "pregnancy, birth or early life"
_OTHER = "other disease"
CONDITION_OVERRIDES: Dict[str, str] = {
    # CHEBI defaults to "drug or treatment"; BugSigDB mostly uses these
    # chemicals for high-vs-low levels measured in the host
    **{
        c: _HOST
        for c in (
            "CHEBI:15343",  # acetaldehyde
            "CHEBI:15366",  # acetic acid
            "CHEBI:153671",  # endothelin-1
            "CHEBI:16113",  # cholesterol
            "CHEBI:16737",  # creatinine
            "CHEBI:16990",  # bilirubin
            "CHEBI:17234",  # glucose
            "CHEBI:17855",  # triglyceride
            "CHEBI:18154",  # polysaccharide
            "CHEBI:24621",  # hormone (TSH, T3 levels)
            "CHEBI:25212",  # metabolite
            "CHEBI:27226",  # uric acid
            "CHEBI:27300",  # vitamin D (sufficient vs deficient)
            "CHEBI:28790",  # serotonin
            "CHEBI:34741",  # equol (producer status)
            "CHEBI:35703",  # xenobiotic
            "CHEBI:47775",  # HDL cholesterol
            "CHEBI:5931",  # insulin
        )
    },
    **{
        c: "diet"
        for c in (
            "CHEBI:18248",  # iron (supplementation trial)
            "CHEBI:26708",  # sodium (intake)
            "CHEBI:27732",  # caffeine
            "CHEBI:28260",  # galactose (galacto-oligosaccharides)
            "CHEBI:50733",  # nutraceutical
            "EFO:0009372",  # response to ketogenic diet
            "EFO:0010731",  # response to low calorie diet
            "EFO:0010757",  # response to diet
            "EFO:0007684",  # response to high fat food intake
            "GO:0033273",  # response to vitamin
        )
    },
    "CHEBI:15377": _ENV,  # water (household water / wealth)
    "CHEBI:24852": _ENV,  # insecticide
    "CHEBI:48218": _DRUG,  # antiseptic drug ("septic" keyword)
    # host measurements the keyword rules sent elsewhere
    **{
        c: _HOST
        for c in (
            "OBA:VT0000188",  # fasting blood glucose measurement ("fasting")
            "OBA:VT0001560",  # fasting blood insulin measurement
            "EFO:0008231",  # metalloproteinase inhibitor 3 measurement
            "EFO:0004872",  # inflammatory biomarker measurement
            "OBA:2045333",  # macrophage inflammatory protein 1a measurement
            "OBA:2045334",  # macrophage inflammatory protein 1b measurement
            "HP:0003565",  # elevated erythrocyte sedimentation rate
            "EFO:0000399",  # developmental stage
            "CL:2000032",  # peripheral neuron
            "GO:0044419",  # interspecies interaction (bear species compared)
            "MONDO:0013598",  # myostatin-related muscle hypertrophy (breed trait)
            "EFO:0000264",  # antibody
            "EFO:0000651",  # phenotype
            "EFO:0001382",  # puberty
            "EFO:0003015",  # aggressive behavior
            "EFO:0003919",  # risk factor
            "EFO:0003924",  # hair color
            "EFO:0004316",  # exploratory behavior
            "EFO:0005135",  # strain
            "EFO:0005238",  # breed
            "EFO:0006918",  # female fertility
            "EFO:0007637",  # traditional Chinese medicine type (constitution)
            "EFO:0007652",  # health trait
            "EFO:0007658",  # carrier status
            "EFO:0007698",  # GBA carrier status
            "EFO:0008380",  # perceived unattractiveness to mosquitos
            "EFO:0008386",  # body odor measurement
            "EFO:0008460",  # colorectal health
            "EFO:0011014",  # health-related quality of life measurement
            "EFO:1001905",  # oxidative stress
            "OBI:0000427",  # enzyme
            "EFO:0003786",  # cytokine
            "EFO:0003791",  # interleukin
            "EFO:0004195",  # LDL cholesterol
            "GO:0012506",  # vesicle membrane
        )
    },
    # how the comparison was set up, not a property of the host
    **{
        c: _DESIGN
        for c in (
            "EFO:0003809",  # sample treatment protocol ("treatment")
            "EFO:0000410",  # disease staging
            "EFO:0004952",  # disease recurrence
            "EFO:0006820",  # complicated disease course
            "EFO:0007936",  # disease prognosis measurement
            "EFO:0000523",  # growth condition
            "EFO:0000714",  # survival time
            "EFO:0000721",  # time
            "EFO:0004445",  # cohort
            "EFO:0004982",  # microbiome
            "EFO:0005121",  # freeze dried specimen
            "EFO:0007560",  # gene deletion library
            "EFO:0007874",  # gut microbiome measurement
            "EFO:0007882",  # microbiome measurement
            "EFO:0008696",  # COPRO-seq
            "EFO:0009785",  # remission
            "EFO:0010130",  # health study participation
            "OBI:0000711",  # library preparation
            "OBI:0100051",  # specimen
            "PO:0009001",  # fruit (plant compartment sampled)
            "PO:0009005",  # root (plant compartment sampled)
        )
    },
    # environment / lifestyle
    **{
        c: _ENV
        for c in (
            "OBA:1000840",  # alcohol consumption measurement ("consum")
            "EFO:0007768",  # response to exercise ("response to")
            "GO:0006950",  # response to stress
            "GO:0009408",  # response to heat
            "EFO:0000469",  # environmental factor
            "EFO:0000470",  # environmental stress treatment
            "EFO:0004444",  # environmental history
            "EFO:0008360",  # environmental exposure measurement
            "NCBITAXON:33858",  # environmental samples
            "EFO:0000568",  # light
            "EFO:0001702",  # temperature
            "EFO:0004784",  # self reported educational attainment
            "EFO:0007585",  # cannabis use
            "EFO:0007813",  # cotinine measurement (smoking exposure)
            "EFO:0009695",  # household income
            "EFO:0009696",  # social deprivation
            "EFO:0009713",  # number of siblings
            "IDOMAL:0001254",  # population
        )
    },
    # drugs and treatments
    **{
        c: _DRUG
        for c in (
            "EFO:0007918",  # response to anti-tuberculosis drug ("tubercul")
            "GSSO:001787",  # HIV/AIDS pre-exposure prophylaxis
            "GO:0036276",  # response to antidepressant ("depress")
            "EFO:0009796",  # response to supplemental oxygen
            "EFO:0009658",  # adverse effect (of a drug)
            "EFO:0009520",  # contraception
            "EFO:0009697",  # pathological complete response
            "EFO:0009937",  # opioid use measurement
            "EFO:0010078",  # dentures
            "XCO:0000671",  # doxycycline
            "NCBITAXON:103818",  # Lactobacillus kimchii (probiotic)
            "NCBITAXON:1492",  # Clostridium butyricum (probiotic)
            "NCBITAXON:568703",  # Lactobacillus rhamnosus GG (probiotic)
        )
    },
    # pregnancy and early life
    **{
        c: _EARLY
        for c in (
            "EFO:0002947",  # parous
            "NCIT:C102763",  # cervical cerclage
            "MONDO:0005081",  # preeclampsia
            "MONDO:0024664",  # hypertension, pregnancy-induced
            "EFO:0009948",  # chorioamnionitis
            "EFO:1001255",  # spontaneous abortion
            "EFO:1001491",  # abortion
            "MONDO:0005030",  # fetal growth restriction
        )
    },
    # disease group corrections
    "EFO:0005512": "cancer",  # estrogen receptor status (breast tumours)
    "MONDO:0006249": "cancer",  # hyperplastic polyp (precancerous lesion)
    "MONDO:0005288": "cancer",  # intestinal polyp
    "MONDO:0031219": "cancer",  # mismatch repair cancer syndrome
    "EFO:1000273": "digestive disease",  # gastric metaplasia (as GIM, Barrett's)
    "EFO:0010282": "digestive disease",  # gastrointestinal disease
    "EFO:0010576": "digestive disease",  # liver fibrosis measurement
    "EFO:1001891": "digestive disease",  # gastrointestinal mucositis
    "HP:0031685": "digestive disease",  # abnormal stool composition
    "MONDO:0100345": "digestive disease",  # lactose intolerance
    # NAFLD family is metabolic (coarse_levels), not digestive
    "MONDO:0004790": "metabolic disease",  # fatty liver disease
    "MONDO:0013209": "metabolic disease",  # NAFLD
    "MONDO:0007027": "metabolic disease",  # non-alcoholic steatohepatitis
    "EFO:0008421": "metabolic disease",  # NAFLD severity measurement
    "MONDO:0014535": "metabolic disease",  # hyperproinsulinemia
    "MONDO:0006626": "metabolic disease",  # diabetic neuropathy (as nephropathy)
    "EFO:0009010": "infection",  # HSV2 virologic severity measurement
    "GO:0051701": "infection",  # interaction with host (parasite vs host)
    "MONDO:0005844": _OTHER,  # meibomian cyst (chalazion), not an infection
    # immune-mediated
    "MONDO:0006702": "immune or allergic disease",  # CIDP (as MONDO:0007691)
    "MONDO:0019100": "immune or allergic disease",  # neuromyelitis optica
    "MONDO:0016367": "immune or allergic disease",  # dermatomyositis
    "MONDO:0600023": "immune or allergic disease",  # inflammatory myopathy
    "MONDO:0005492": "immune or allergic disease",  # urticaria
    "MONDO:0018229": "immune or allergic disease",  # Stevens-Johnson syndrome
    "MONDO:0007191": "immune or allergic disease",  # Behcet's syndrome
    "EFO:0005844": "immune or allergic disease",  # response to dietary antigen
    # not immune: degenerative or other organ disease
    "MONDO:0005178": _OTHER,  # osteoarthritis ("arthritis" keyword)
    "MONDO:0005416": _OTHER,  # osteoarthritis, knee
    "EFO:0005757": _OTHER,  # vaginal inflammation
    "EFO:0007382": _OTHER,  # multiple chemical sensitivity
    "EFO:1001898": _OTHER,  # mucositis
    "EFO:1001904": _OTHER,  # oral mucositis
    "HP:0001882": _OTHER,  # leukopenia
    "HP:0001974": _OTHER,  # leukocytosis
    "MONDO:0001475": _OTHER,  # neutropenia
    "EFO:0008574": _OTHER,  # gangrene
    "EFO:0008572": _OTHER,  # malnutrition
    "EFO:0002460": _OTHER,  # hypertrophy
    "EFO:0005756": _OTHER,  # skin wound
    "MONDO:0007147": _OTHER,  # obstructive sleep apnea ("sleep" keyword)
    # eye, vascular and endocrine disease filed under the nervous system
    "MONDO:0005150": _OTHER,  # age-related macular degeneration
    "MONDO:0005283": _OTHER,  # retinopathy
    "MONDO:0006952": _OTHER,  # retinopathy of prematurity
    "MONDO:0005269": _OTHER,  # carotid artery disease
    "MONDO:0006793": _OTHER,  # hyperpituitarism
    # neurological or psychiatric
    "MONDO:0007488": "neurological or psychiatric",  # Lewy body dementia
    "MONDO:0005404": "neurological or psychiatric",  # chronic fatigue syndrome
    "MONDO:0005937": "neurological or psychiatric",  # REM sleep behavior disorder
    "MONDO:0100081": "neurological or psychiatric",  # sleep disorder
    "EFO:0009458": "neurological or psychiatric",  # alcohol use disorder
    "EFO:0009095": "neurological or psychiatric",  # psychological measurement
    "EFO:0009857": "neurological or psychiatric",  # ruminative stress response
    "OBA:VT0010442": "neurological or psychiatric",  # behavioral disorder meas.
}

# ---------------------------------------------------------------------------
# OLS
# ---------------------------------------------------------------------------


def _iri(curie: str) -> str:
    prefix, local = curie.split(":", 1)
    if prefix.upper() == "EFO":
        return f"http://www.ebi.ac.uk/efo/EFO_{local}"
    if prefix.upper() == "ORPHANET":
        return f"http://www.orpha.net/ORDO/Orphanet_{local}"
    canonical = {"NCBITAXON": "NCBITaxon"}.get(prefix.upper(), prefix.upper())
    return f"http://purl.obolibrary.org/obo/{canonical}_{local}"


def _curie(obo_id: str) -> str:
    return (obo_id or "").replace("_", ":", 1).upper()


def fetch_term(curie: str) -> Optional[dict]:
    """{"ancestors": {CURIE: label}} via OLS4 hierarchicalAncestors (is_a
    and part_of), unioned over the ontologies `ancestor_ontologies` names
    for the prefix; None when a request failed (not cached, retried on the
    next run)."""
    iri = quote(quote(_iri(curie), safe=""), safe="")
    ancestors: Dict[str, str] = {}
    for ont in ancestor_ontologies(curie):
        url = OLS.format(ont=ont, iri=iri) + "/hierarchicalAncestors"
        try:
            r = requests.get(url, params={"size": 1000}, timeout=60)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            for t in r.json().get("_embedded", {}).get("terms", []):
                if t.get("obo_id"):
                    ancestors[_curie(t["obo_id"])] = t.get("label", "")
        except (requests.RequestException, ValueError) as e:
            print(f"OLS failed for {curie} in {ont}: {type(e).__name__}")
            return None
    return {"ancestors": ancestors}


# Ontologies whose hierarchy is complete in the local store
# (scripts/ontology_sync.py). EFO is not: its local copy lacks the imported
# MONDO/HP hierarchy, so EFO terms always go to OLS.
_LOCAL_ONTOLOGIES = ("uberon", "mondo", "hp", "chebi", "ncbitaxon", "envo")
_LOCAL_PREDICATES = ("rdfs:subClassOf", "BFO:0000050")  # is_a, part_of


def local_ancestors(db_path: Path, curies: Iterable[str]) -> Dict[str, dict]:
    """{"ancestors": {CURIE: label}} from the local ontology store's is_a and
    part_of edges, for CURIEs of `_LOCAL_ONTOLOGIES` the store knows."""
    import sqlite3

    out: Dict[str, dict] = {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for curie in curies:
            ont = curie.split(":", 1)[0].lower()
            if ont not in _LOCAL_ONTOLOGIES:
                continue
            canonical = (
                "NCBITaxon" + curie[len("NCBITAXON") :] if ont == "ncbitaxon" else curie
            )
            known = con.execute(
                "SELECT 1 FROM terms WHERE ontology = ? AND curie = ?",
                (ont, canonical),
            ).fetchone()
            if not known:
                continue
            seen: Dict[str, str] = {}
            frontier = [canonical]
            while frontier:
                node = frontier.pop()
                for (obj,) in con.execute(
                    "SELECT object FROM edges WHERE ontology = ? AND subject = ? "
                    "AND predicate IN (?, ?)",
                    (ont, node, *_LOCAL_PREDICATES),
                ):
                    if obj.upper() in seen or ":" not in obj:
                        continue
                    row = con.execute(
                        "SELECT label FROM terms WHERE ontology = ? AND curie = ?",
                        (obj.split(":", 1)[0].lower(), obj),
                    ).fetchone()
                    seen[obj.upper()] = row[0] if row else ""
                    frontier.append(obj)
            out[curie] = {"ancestors": seen}
    finally:
        con.close()
    return out


def fetch_all(
    curies: Iterable[str], cache_path: Path, ontology_db: Optional[Path] = None
) -> Dict[str, dict]:
    """Ancestors for every CURIE: the local store first (when given), then
    OLS4 for the rest. OLS results are cached in *cache_path* as they come
    in, so an interrupted run resumes."""
    cache: Dict[str, dict] = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    wanted = sorted(set(curies))
    terms: Dict[str, dict] = {}
    if ontology_db is not None:
        terms.update(local_ancestors(ontology_db, wanted))
        print(f"{len(terms)} terms from the local ontology store")
    terms.update({c: cache[c] for c in wanted if c in cache and c not in terms})
    todo = [c for c in wanted if c not in terms]
    if todo:
        print(f"Fetching {len(todo)} terms from OLS4 ...")
        with ThreadPoolExecutor(max_workers=12) as pool:
            for n, (curie, term) in enumerate(zip(todo, pool.map(fetch_term, todo))):
                if term is None:
                    continue
                cache[curie] = terms[curie] = term
                if n % 25 == 0 or n == len(todo) - 1:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    missing = [c for c in wanted if c not in terms]
    if missing:
        print(f"WARNING: no ancestry for {len(missing)} terms: {missing[:20]}")
    return terms


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def read_dump(path: Path) -> Tuple[Dict[str, str], Dict[str, str]]:
    """({UBERON ID: most common BugSigDB label}, {condition ID: label})."""
    body: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    cond: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    with open(path, encoding="utf-8") as f:
        first = f.readline()
        if not first.startswith("#"):
            f.seek(0)
        for row in csv.DictReader(f):
            for lab_col, id_col, store in (
                ("Body site", "UBERON ID", body),
                ("Condition", "EFO ID", cond),
            ):
                ids = [
                    i.strip()
                    for i in (row.get(id_col) or "").split(",")
                    if i.strip() and i.strip() != "NA"
                ]
                labels = [
                    x.strip() for x in (row.get(lab_col) or "").split(",") if x.strip()
                ]
                for n, oid in enumerate(ids):
                    label = labels[n] if len(labels) == len(ids) else ""
                    store[oid.upper()][label] += 1
    pick = {
        k: next((lab for lab, _ in v.most_common() if lab), "") for k, v in body.items()
    }
    pick_c = {
        k: next((lab for lab, _ in v.most_common() if lab), "") for k, v in cond.items()
    }
    return pick, pick_c


def better_labels(ids: Dict[str, str], ontology_db: Optional[Path]) -> Dict[str, str]:
    """Replace the export's labels where a more reliable one exists.

    In full_dump.csv a row with several IDs lists labels in a different
    order now and then (UBERON:0008310 "nasopharyngeal gland" appears as
    "Saliva"), so the label is taken from BugSigDB's Condition vocabulary
    (built from single-value rows only), else from the ontology itself
    (local store), else the export's / tag's own label."""
    vocab_path = DATA_DIR / "bugsigdb_condition_vocabulary.json"
    vocab = {
        k.upper(): v.get("label", "")
        for k, v in json.loads(vocab_path.read_text(encoding="utf-8"))["terms"].items()
    }
    onto: Dict[str, str] = {}
    if ontology_db is not None:
        import sqlite3

        con = sqlite3.connect(f"file:{ontology_db}?mode=ro", uri=True)
        try:
            for curie in ids:
                ont = curie.split(":", 1)[0].lower()
                canonical = (
                    "NCBITaxon" + curie[len("NCBITAXON") :]
                    if ont == "ncbitaxon"
                    else curie
                )
                row = con.execute(
                    "SELECT label FROM terms WHERE ontology = ? AND curie = ?",
                    (ont, canonical),
                ).fetchone()
                if row and row[0]:
                    onto[curie] = row[0]
        finally:
            con.close()
    return {c: vocab.get(c) or onto.get(c) or label for c, label in ids.items()}


def static_lookup_values(module: str, name: str) -> List[Tuple[str, str]]:
    """The (label, CURIE) values of a static lookup dict, read from the
    module source (importing the normalizers opens the ontology store)."""
    import ast

    tree = ast.parse((ROOT / "app" / "normalization" / module).read_text())
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == name:
            return list(ast.literal_eval(node.value).values())
    raise ValueError(f"{name} not found in {module}")


def read_result_tags(paths: List[Path]) -> Tuple[Dict[str, str], Dict[str, str]]:
    body: Dict[str, str] = {}
    cond: Dict[str, str] = {}
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("results", [data])
        for r in data:
            fields = (r or {}).get("fields") or {}
            for key, store in (("body_site", body), ("condition", cond)):
                for t in (fields.get(key) or {}).get("tags") or []:
                    oid = (t.get("ontology_id") or "").strip().upper()
                    if oid:
                        store.setdefault(oid, t.get("label") or "")
    return body, cond


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------


def draft_region(curie: str, label: str, term: dict) -> Tuple[str, str]:
    """(region, rule) for one body-site ID."""
    if curie in BODY_OVERRIDES:
        return BODY_OVERRIDES[curie], "override"
    lineage = {curie} | set(term.get("ancestors") or {})
    for region, anchors in BODY_ANCHORS:
        if lineage & anchors:
            return region, "ancestor"
    found = keyword_region(label) or keyword_region(term.get("label", ""))
    if found:
        return found, "keyword"
    return "other", "default"


def draft_category(curie: str, label: str, term: dict) -> Tuple[str, str]:
    """(category, rule) for one condition ID; "" when nothing matched."""
    if curie in CONDITION_OVERRIDES:
        return CONDITION_OVERRIDES[curie], "override"
    text = label or term.get("label", "")
    lineage = {curie} | set(term.get("ancestors") or {})
    for category, anchors in DISEASE_ANCHORS:
        if lineage & anchors:
            return category, "ancestor"
    found = keyword_category(text)
    if found:
        return found, "keyword"
    for category, anchors in NON_DISEASE_ANCHORS:
        if lineage & anchors:
            return category, "ancestor"
    if lineage & OTHER_DISEASE_ANCHORS:
        return "other disease", "ancestor"
    prefix = curie.split(":", 1)[0].upper()
    if prefix in PREFIX_DEFAULTS:
        return PREFIX_DEFAULTS[prefix], "prefix"
    return "", "unassigned"


def build(
    ids: Dict[str, str],
    terms: Dict[str, dict],
    existing: Dict[str, dict],
    kind: str,
) -> Tuple[Dict[str, dict], List[Tuple[str, str, str, str]]]:
    """(table, review rows [(curie, label, value, rule)])."""
    drafter = draft_region if kind == "region" else draft_category
    table: Dict[str, dict] = {}
    review = []
    for curie in sorted(ids):
        if curie in existing:
            table[curie] = existing[curie]
            continue
        term = terms.get(curie, {})
        label = ids[curie] or term.get("label", "")
        value, rule = drafter(curie, label, term)
        table[curie] = {"label": label, kind: value or None}
        review.append((curie, label, value, rule))
    return table, review


def write_table(path: Path, table: Dict[str, dict]) -> None:
    """One entry per line, sorted by CURIE, so a reviewer can scan it."""
    lines = [
        f"{json.dumps(k)}: {json.dumps(v, ensure_ascii=False, sort_keys=True)}"
        for k, v in sorted(table.items())
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dump", default="full_dump.csv", help="BugSigDB full_dump.csv")
    ap.add_argument(
        "--results",
        nargs="*",
        default=[],
        help="analyze --format json outputs whose tag IDs should also be covered",
    )
    ap.add_argument(
        "--ols-cache",
        default="cache/coarse_maps_ols_terms.json",
        help="JSON cache of OLS labels + ancestors",
    )
    ap.add_argument(
        "--ontology-db",
        default="",
        help="Local ontology store (ontology_store/ontology_store.db) used for "
        "UBERON/MONDO/HP/CHEBI/NCBITaxon/ENVO ancestry; OLS4 for the rest",
    )
    ap.add_argument("--redraft", action="store_true", help="Ignore the existing tables")
    ap.add_argument(
        "--dry-run", action="store_true", help="Print the draft, write nothing"
    )
    args = ap.parse_args()

    body_ids, cond_ids = read_dump(Path(args.dump))
    # Every ID the static lookups can emit, plus extra sample types.
    for label, curie in static_lookup_values("body_site.py", "BODY_SITE_LOOKUP"):
        body_ids.setdefault(curie.upper(), label)
    for curie, label in EXTRA_BODY_IDS.items():
        body_ids.setdefault(curie, label)
    for label, curie in static_lookup_values("condition.py", "CONDITION_LOOKUP"):
        if curie:
            cond_ids.setdefault(curie.upper(), label)
    extra_b, extra_c = read_result_tags([Path(p) for p in args.results])
    for k, v in extra_b.items():
        body_ids.setdefault(k, v)
    for k, v in extra_c.items():
        cond_ids.setdefault(k, v)

    db = Path(args.ontology_db) if args.ontology_db else None
    body_ids = better_labels(body_ids, db)
    cond_ids = better_labels(cond_ids, db)

    def _load(path: Path) -> Dict[str, dict]:
        if args.redraft or not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    existing_b, existing_c = _load(BODY_MAP), _load(CONDITION_MAP)
    todo = [c for c in body_ids if c not in existing_b]
    todo += [c for c in cond_ids if c not in existing_c]
    terms = fetch_all(todo, Path(args.ols_cache), db) if todo else {}

    body, review_b = build(body_ids, terms, existing_b, "region")
    cond, review_c = build(cond_ids, terms, existing_c, "category")
    for name, rows in (("BODY", review_b), ("CONDITION", review_c)):
        print(f"== {name}: {len(rows)} new entries to review")
        for curie, label, value, rule in rows:
            print(f"{curie}\t{label}\t{value or 'UNASSIGNED'}\t{rule}")
    bad = [
        k
        for k, v in body.items()
        if v.get("region") is not None and v["region"] not in REGION_KEYS
    ] + [
        k
        for k, v in cond.items()
        if v.get("category") is not None and v["category"] not in CATEGORY_KEYS
    ]
    if bad:
        print(f"Invalid keys for: {bad}")
        return 1
    if not args.dry_run:
        write_table(BODY_MAP, body)
        write_table(CONDITION_MAP, cond)
        print(f"Wrote {BODY_MAP} ({len(body)}) and {CONDITION_MAP} ({len(cond)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
