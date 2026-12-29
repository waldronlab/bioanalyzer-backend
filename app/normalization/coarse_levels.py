"""Coarse search levels: body region and condition category.

Researchers filter on these, not on fine ontology terms ("mouth", not
"mucosa of oropharynx"). Every curated or predicted body site maps to exactly
one region, and every condition to exactly one category, including sample
types (saliva, feces) and free-text tags that have no ontology ID.

These two lists are the fixed vocabulary shared by the per-term mapping
tables (`data/body_region_map.json`, `data/condition_category_map.json`), the
search-recall scorer, and the fast screening prompt. Changing a key here is a
breaking change for all three.

Decisions (made without waiting for review; listed in the PR):
- Regions follow the examples in the review (mouth, gut, skin, airway,
  urogenital, breast, eye, blood) plus "other" for everything else (liver,
  brain, lymph node, bone, tumour tissue of unlisted organs, environment).
- Sample types belong to the region they come from: saliva and dental plaque
  -> mouth; feces, meconium and rectal swabs -> gut; sputum and BAL -> airway;
  urine, semen and vaginal fluid -> urogenital; milk -> breast; tears -> eye.
- Pharynx, throat, tonsils and nasopharynx -> airway (sampled as upper
  respiratory tract); oral cavity, teeth, gingiva and tongue -> mouth.
  Stomach and esophagus -> gut (digestive tract). Uterus, endometrium, ovary,
  placenta and amniotic fluid -> urogenital (reproductive tract), because they
  are too few in BugSigDB for a region of their own.
- Categories group BugSigDB's condition vocabulary into 13 groups: 7 disease
  groups by organ system or mechanism, and 6 for the non-disease comparisons
  BugSigDB curates (diet, drugs, exposures, host traits, early life, methods),
  which are about a fifth of its condition terms.
"""

from __future__ import annotations

from typing import Dict, Tuple

# key -> short description (used in prompts and docs). Order is display order.
BODY_REGIONS: Dict[str, str] = {
    "gut": "digestive tract and its samples: feces, meconium, rectal swab, "
    "colon, small intestine, stomach, esophagus",
    "mouth": "oral cavity and its samples: saliva, dental plaque, teeth, "
    "gingiva, tongue, oral mucosa",
    "airway": "nose, pharynx, throat, tonsils, trachea, bronchi, lungs, "
    "sputum, bronchoalveolar lavage",
    "skin": "skin at any body location, skin swabs, wounds",
    "urogenital": "kidney, vagina, cervix, uterus, endometrium, placenta, amniotic "
    "fluid, bladder, urine, urethra, penis, semen",
    "breast": "breast tissue and human milk",
    "eye": "conjunctiva, ocular surface, tears",
    "blood": "blood, serum, plasma",
    "other": "any other site: liver, brain, lymph node, bone, joint, "
    "tumour tissue of an unlisted organ, environmental samples",
}

CONDITION_CATEGORIES: Dict[str, str] = {
    "infection": "infectious disease or pathogen carriage by a virus, "
    "bacterium, fungus or parasite (e.g. malaria, sepsis, cholera, "
    "bacterial vaginosis)",
    "cancer": "any cancer or neoplasm, including precancerous lesions",
    "digestive disease": "non-cancer, non-infectious disease of the digestive "
    "tract or liver (e.g. diverticulitis, pancreatitis, liver cirrhosis, "
    "functional constipation)",
    "metabolic disease": "overweight, diabetes, insulin resistance, metabolic "
    "syndrome, excess liver fat, dyslipidemia, gout",
    "immune or allergic disease": "autoimmune and allergic disease of any "
    "organ, including skin, joint, airway and nervous-system diseases with an "
    "autoimmune or allergic cause (e.g. lupus, vasculitis, allergic rhinitis, "
    "hay fever); inflammatory bowel and celiac disease go under digestive "
    "disease",
    "neurological or psychiatric": "brain, nerve and mental disorders (e.g. "
    "epilepsy, migraine, dementia, anxiety)",
    "other disease": "any disease not covered above (e.g. cardiovascular, "
    "kidney, non-allergic respiratory, oral such as gum disease, non-autoimmune "
    "skin, reproductive, bone)",
    "pregnancy, birth or early life": "gestation, how the baby was born, "
    "preterm birth, infant feeding, infant development",
    "diet": "food, nutrient or supplement intake, eating patterns, meal "
    "timing, prebiotics",
    "drug or treatment": "antibiotics and other drugs, probiotics, surgery, "
    "transplant, fecal microbiota transplantation, response to treatment",
    "environment or lifestyle": "smoking, alcohol, exercise, pollution, "
    "geography, urban vs rural, occupation, housing, animal contact",
    "host characteristic": "years of life, sex, body size, ethnicity, "
    "genotype, other physiological measurement of healthy hosts",
    "study design or method": "where or how samples were taken, follow-up "
    "visit, sequencing or storage method, disease stage or severity",
}

REGION_KEYS: Tuple[str, ...] = tuple(BODY_REGIONS)
CATEGORY_KEYS: Tuple[str, ...] = tuple(CONDITION_CATEGORIES)
OTHER_REGION = "other"
