"""Conservative text normalization applied before term lookups.

"mesenteric lymph nodes" must find the same term as "mesenteric lymph node".
`normalize_lookup_text` lowercases, collapses whitespace, strips surrounding
punctuation and turns simple English plurals into singulars, word by word.

It is deliberately conservative: a word is only singularized when it is at
least five letters long, is not an all-caps acronym in the input ("AIDS",
"PCOS"), is not in `_NEVER_SINGULARIZE`, and does not end in a Latin/Greek
singular ending ("-ss", "-us", "-is", "-as", "-os", so "bronchus", "pancreas",
"colitis", "psoriasis" stay as they are). Words such as "feces", "nares",
"diabetes" and "species" are listed explicitly.
"""

from __future__ import annotations

import re

# Words that end in "s" but are singular, mass nouns or Latin plurals with no
# simple singular. Lowercase.
_NEVER_SINGULARIZE = frozenset(
    {
        "feces",
        "faeces",
        "nares",
        "diabetes",
        "herpes",
        "rabies",
        "scabies",
        "measles",
        "mumps",
        "caries",
        "species",
        "series",
        "meninges",
        "phalanges",
        "testes",
        "menses",
        "rickets",
        "shingles",
        "hives",
        "varices",
        "biceps",
        "triceps",
        "forceps",
        "glans",
        "pubes",
        "lens",
        "news",
        "always",
        "perhaps",
        "whereas",
        # eponyms ("Graves' disease", "Williams syndrome")
        "graves",
        "williams",
    }
)
# Irregular or short plurals worth folding (the length rule skips 4-letter
# words such as "eyes").
_IRREGULAR = {
    "eyes": "eye",
    "ears": "ear",
    "lips": "lip",
    "teeth": "tooth",
    "feet": "foot",
}
_SINGULAR_ENDINGS = ("ss", "us", "is", "as", "os")
_WORD_RE = re.compile(r"[A-Za-z]+")
_WS_RE = re.compile(r"\s+")
_EDGE_PUNCT = " \t\n\r.,;:!?\"'()[]{}*-_/|"


def singularize(word: str) -> str:
    """Singular of one lowercase word, or the word unchanged."""
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) < 5 or not word.endswith("s") or word in _NEVER_SINGULARIZE:
        return word
    if word.endswith(_SINGULAR_ENDINGS):
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"  # biopsies -> biopsy, ovaries -> ovary
    if word.endswith("sses"):
        return word[:-2]  # abscesses -> abscess
    if word.endswith("uses") and word[-5] not in "aeiou":
        return word[:-2]  # viruses -> virus, sinuses -> sinus (not causes)
    if word.endswith(("ches", "shes", "xes")) and not word.endswith("aches"):
        return word[:-2]  # patches -> patch, rashes -> rash (not headaches)
    return word[:-1]  # nodes -> node, tissues -> tissue, tonsils -> tonsil


def _fold_word(match: re.Match) -> str:
    word = match.group(0)
    if len(word) > 1 and word.isupper():
        return word.lower()  # acronym: "AIDS" -> "aids", never "aid"
    return singularize(word.lower())


def normalize_lookup_text(text: str) -> str:
    """Lowercased, whitespace-collapsed, edge-punctuation-stripped text with
    simple plurals made singular. Inner punctuation is kept ("crohn's",
    "covid-19", "type 2")."""
    if not text:
        return ""
    collapsed = _WS_RE.sub(" ", str(text)).strip().strip(_EDGE_PUNCT).strip()
    return _WORD_RE.sub(_fold_word, collapsed)
