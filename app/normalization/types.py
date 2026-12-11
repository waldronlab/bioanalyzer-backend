"""Shared types and lookup-matching helpers for ontology-aligned field
normalization."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Tuple


@dataclass(frozen=True)
class NormalizedTerm:
    """Label, ontology ID, extraction status, and mapping confidence."""

    label: str
    ontology_id: str
    status: str
    mapping_confidence: float
    raw: str = ""
    candidates: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)

    @classmethod
    def absent(cls) -> NormalizedTerm:
        return cls(label="", ontology_id="", status="ABSENT", mapping_confidence=0.0)


class LookupMatcher:
    """One shared implementation of "match free text against a
    keyword -> (label, ontology_id) dict" - the pattern host_species.py,
    body_site.py, and condition.py each independently reimplemented (three
    separate longest-match loops, one with its own bespoke deferred-key and
    candidate-filtering logic) before a 2026-08 production-readiness audit
    found the duplication and consolidated it here.

    Two matching modes, because the three call sites didn't actually agree
    on one: `match_longest()` (host_species.py's and condition.py's rule -
    the single longest matching key wins) and `match_all()` (body_site.py's
    rule - every distinct matching value, since body_site.py treats *any*
    plural match as reportable ambiguity rather than picking one). Both are
    kept as explicit, named methods rather than collapsed into one "mode"
    flag - the two rules produce genuinely different results and a caller
    should have to say which one it means.

    `deferred_keys` generalizes condition.py's `_HEALTHY_KEYS`: keys in this
    set only win if nothing else matches at all. Empty by default, which
    makes `match_longest()` identical to host_species.py's original
    `_lookup_species()` with no behavior change.

    Matching against the input text is word-boundary-aware (`\\bkey\\b`),
    not raw substring (`key in text`). **Real, severe false-positive bug
    found in a 2026-08-09 adversarial review**: raw substring matching made
    "rat" (-> Rattus norvegicus, confidence 1.0, "auto" tier - no curator
    review) match inside the word "laboratory" ("labo-RAT-ory"), and
    "colon" (-> UBERON:0001155, confidence 1.0) match inside "semicolon".
    Confirmed reproducible: `normalize_host_species("samples were
    processed in the laboratory")` returned Rattus norvegicus at "auto"
    tier before this fix. "laboratory" is one of the most common words in
    scientific writing - this was not a contrived edge case. Fixed by
    requiring the key to appear as a whole word (or whole phrase, for
    multi-word keys like "mus musculus") in the input, not merely as a
    character sequence anywhere in it. Key-to-key relationships (e.g.
    "diabetes" being a substring of the phrase "type 2 diabetes" in
    `candidates()` below) are a different, legitimate concept - phrase
    nesting between dictionary entries, not text matching - and are
    deliberately left as plain substring checks.
    """

    def __init__(
        self,
        lookup: Dict[str, Tuple[str, str]],
        *,
        deferred_keys: frozenset[str] = frozenset(),
    ):
        self._lookup = lookup
        self._deferred_keys = deferred_keys
        self._patterns = {
            key: re.compile(r"\b" + re.escape(key) + r"\b") for key in lookup
        }

    def _matches(self, key: str, lowered: str) -> bool:
        return self._patterns[key].search(lowered) is not None

    def match_longest(self, lowered: str) -> Tuple[str, Tuple[str, str]] | None:
        """The single longest non-deferred matching key, or - only if
        nothing else matched - the first matching deferred key. Returns
        `(matched_key, value)` or None."""
        best_key = ""
        best_value: Tuple[str, str] | None = None
        deferred_match: Tuple[str, Tuple[str, str]] | None = None
        for key, value in self._lookup.items():
            if not self._matches(key, lowered):
                continue
            if key in self._deferred_keys:
                if deferred_match is None:
                    deferred_match = (key, value)
                continue
            if len(key) > len(best_key):
                best_key, best_value = key, value
        if best_value is not None:
            return best_key, best_value
        return deferred_match

    def match_all(self, lowered: str) -> list[Tuple[str, Tuple[str, str]]]:
        """Every distinct matching `(key, value)` pair, deduplicated by
        value, in dict-iteration order (body_site.py's "collect everything"
        rule - it treats multiple distinct matches as ambiguity to report,
        not something to pick a single winner from by length)."""
        found: list[Tuple[str, Tuple[str, str]]] = []
        seen_values: set = set()
        for key, value in self._lookup.items():
            if self._matches(key, lowered) and value not in seen_values:
                found.append((key, value))
                seen_values.add(value)
        return found

    def candidates(
        self,
        lowered: str,
        winning_key: str,
        winning_value: Tuple[str, str],
        *,
        limit: int = 2,
    ) -> Tuple[Tuple[str, str], ...]:
        """Other distinct matches to surface as curator-facing alternatives
        when a match isn't clean enough for "auto" tier - generalizes
        condition.py's `_other_condition_candidates` and host_species.py's
        `_lookup_species_candidates`. Excludes the winning value itself and
        any key that's a substring or superstring of `winning_key` (the
        same mention at a different specificity - "diabetes" is not a
        distinct candidate from a winning "type 2 diabetes" match - not a
        second condition). This substring/superstring exclusion was
        previously only in condition.py; body_site.py's inline candidate
        logic didn't have it (an inconsistency the 2026-08 audit found and
        fixed here) - verified against BODY_SITE_LOOKUP's actual content
        that no existing multi-match test case depended on the old,
        unfiltered behavior (every same-concept key pair in that dict
        already collapses to one shared value, deduplicated above `value not
        in found`, before this filter would ever apply)."""
        found: list[Tuple[str, str]] = []
        for key, value in self._lookup.items():
            if not self._matches(key, lowered) or key in self._deferred_keys:
                continue
            if value == winning_value:
                continue
            if key in winning_key or winning_key in key:
                continue
            if value not in found:
                found.append(value)
            if len(found) >= limit:
                break
        return tuple(found)


# (British, American) pairs. A whole word is listed before the stem it
# starts with: the matched text is replaced in lower case, so "LEUKAEMIA"
# -> "leukemia" needs the whole-word entry, not just the stem.
_BRITISH_TO_AMERICAN = (
    ("faeces", "feces"),
    ("faecal", "fecal"),
    # Converted at a word start, after "o" ("gastrooesophageal") or after a
    # prepositional prefix ("transoesophageal"). After an organ combining form
    # the "o" is that form's own vowel: American "gastroesophageal" must not
    # become "gastresophageal".
    (
        "(?:(?<![a-z])|(?<=o)|(?<=trans)|(?<=intra)|(?<=inter)|(?<=peri)"
        "|(?<=para)|(?<=extra)|(?<=supra)|(?<=infra)|(?<=sub)|(?<=pre)"
        "|(?<=post))oesophag",
        "esophag",
    ),
    ("leukaemia", "leukemia"),
    ("tumour", "tumor"),
    ("haemato", "hemato"),
    ("haemoglobin", "hemoglobin"),
    ("haemorrhag", "hemorrhag"),
    ("anaemia", "anemia"),
    # "angioedema" is the American (and common British) spelling.
    ("(?<!angi)oedema", "edema"),
    ("paediatric", "pediatric"),
    ("foetal", "fetal"),
    ("foetus", "fetus"),
    ("gynaecolog", "gynecolog"),
    ("diarrhoea", "diarrhea"),
    ("colour", "color"),
    # Stems (no word-boundary) so inflected forms follow: ischaemic,
    # anaemic, oedematous, diarrhoeal, leukaemic, paediatrics, haemolytic...
    ("ischaem", "ischem"),
    ("anaem", "anem"),
    ("(?<!angi)oedem", "edem"),
    ("diarrhoe", "diarrhe"),
    ("leukaem", "leukem"),
    ("oestr(?=ogen|adiol|one|ous|us)", "estr"),
    ("paediatr", "pediatr"),
    ("caesarean", "cesarean"),
    ("haemo", "hemo"),
    ("haemat", "hemat"),
)
# Latin taxon names built on the faecal/haem stems (Faecalibacterium,
# Enterococcus faecalis, Haemophilus, Staphylococcus haemolyticus, Mannheimia
# haemolytica, Gemella haemolysans, Haematobacter) are official names and keep
# their spelling. They are recognised by Latin morphology, not by
# capitalisation: "faecal" + e/i (but not "faecalith"), or a haem- word ending
# in a Latin taxon suffix ("-us" but not English "-ous", -tica, -ticum, -phila,
# -ans, -bacter, -aceae, -ida). English haem- words don't end that way.
#
# A species epithet can also be an ordinary word ("Tritrichomonas foetus"), so
# it is kept when it follows a genus: a capitalised word with a genus-only
# ending (-monas, -bacter, -coccus, -plasma, ...; never an English word) or an
# abbreviated genus ("T. foetus"). "Foetal haemoglobin" is still converted.
_TAXON_NAME = (
    r"(?<![a-z])[a-z]*?faecal(?:e|i(?!th))[a-z]*"
    # Anchored at the word's first "haem": "[a-z]*?haem" retried every
    # occurrence and went quadratic on long letter runs.
    r"|(?<![a-z])(?:(?!haem)[a-z])*haem[a-z]*?"
    r"(?:[a-np-z]us|tica|ticum|phila|ans|bacter|aceae|ida)(?![a-z])"
    r"|(?-i:(?<![A-Za-z.])"
    r"(?:[A-Z][a-z]+(?:monas|bacter|coccus|bacillus|bacterium|plasma|spira|myces)"
    r"|[A-Z]\.)\s+[a-z]+(?![a-z]))"
)
# One case-insensitive pass. The taxon group comes first so a whole taxon
# name is consumed (and kept) before any stem inside it can match; each pair
# is its own group so the replacement is looked up by which group matched.
_BRITISH_SPELLING_RE = re.compile(
    f"(?P<taxon>{_TAXON_NAME})|"
    + "|".join(f"({british})" for british, _ in _BRITISH_TO_AMERICAN),
    re.IGNORECASE,
)


def normalize_spelling(text: str) -> str:
    """Rewrite British spelling variants to American, case-insensitively.

    Called by body_site.py and condition.py before dict/keyword matching and
    before building a live OLS/MONDO search query, so a British-spelled term
    in the source paper matches the same lookup entries and search results an
    American-spelled one would. Not currently called by host_species.py or
    sequencing_type.py. Latin taxon names such as Faecalibacterium,
    Haemophilus influenzae and Tritrichomonas foetus are left as written (see
    _TAXON_NAME).
    """
    return _BRITISH_SPELLING_RE.sub(
        lambda m: (
            m.group(0)
            if m.group("taxon") is not None
            else _BRITISH_TO_AMERICAN[m.lastindex - 2][1]
        ),
        text,
    )


def fold_accents(text: str) -> str:
    """Strip diacritics so accented and plain spellings compare equal
    ("Sjögren" -> "Sjogren", "Behçet" -> "Behcet", "Ménière" -> "Meniere").

    Canonical decomposition only: letters with no decomposition ("ø", "æ",
    "ß") and compatibility forms ("²", "ﬁ") are left as they are.
    """
    if text.isascii():
        return text
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", stripped)


_NULL_LIKE_VALUES = frozenset(
    {
        "n/a",
        "na",
        "n.a.",
        "n.a",
        "#n/a",
        "not applicable",
        "not available",
        "not reported",
        "not specified",
        "not stated",
        "not provided",
        "not given",
        "not recorded",
        "unknown",
        "unspecified",
        "unavailable",
        "missing",
        "none",
        "none reported",
        "none specified",
        "null",
        "nil",
        "n/d",
        "tbd",
        "to be determined",
        "-",
        "--",
        "?",
        "??",
    }
)

# Strips any mix of Unicode whitespace and brackets (plus trailing periods),
# which str.strip() can't do in one call.
_NULL_LIKE_EDGE_RE = re.compile(r"^[\s()\[\]{}]+|[\s()\[\]{}.]+$")


def is_null_like(text: str) -> bool:
    """True if `text` is empty/whitespace-only or a recognized data-entry
    placeholder for "no value" (see `_NULL_LIKE_VALUES`'s docstring for the
    real bug this closes and why the list is scoped the way it is).

    Matching is case-insensitive and tolerant of surrounding whitespace and
    trailing punctuation (`"N/A."`, `"(unknown)."` -> stripped before
    comparison) but otherwise exact - this deliberately does not do fuzzy/
    substring matching against the placeholder list, so a real, meaningful
    value that merely *contains* one of these words (e.g. a condition
    genuinely called "unknown primary carcinoma" - a real, specific
    disease, not a missing-value marker) is never misclassified as null."""
    if not text:
        return True
    normalized = _NULL_LIKE_EDGE_RE.sub("", text).casefold()
    if not normalized:
        return True
    return normalized in _NULL_LIKE_VALUES
