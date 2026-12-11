"""Sample size normalization utilities."""

from __future__ import annotations

import re
from typing import Any

from app.normalization.types import NormalizedTerm

try:
    from word2number import w2n
except ImportError:  # pragma: no cover - optional dependency at runtime
    w2n = None


def _simple_word_to_num(text: str) -> int | None:
    ones = {
        "zero": 0,
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
        "eleven": 11,
        "twelve": 12,
        "thirteen": 13,
        "fourteen": 14,
        "fifteen": 15,
        "sixteen": 16,
        "seventeen": 17,
        "eighteen": 18,
        "nineteen": 19,
    }
    tens = {
        "twenty": 20,
        "thirty": 30,
        "forty": 40,
        "fifty": 50,
        "sixty": 60,
        "seventy": 70,
        "eighty": 80,
        "ninety": 90,
    }
    scales = {"hundred": 100, "thousand": 1000}

    tokens = re.findall(r"[a-z]+", text.lower())
    if not tokens:
        return None
    total = 0
    current = 0
    consumed = False
    for token in tokens:
        if token in ones:
            current += ones[token]
            consumed = True
        elif token in tens:
            current += tens[token]
            consumed = True
        elif token == "and":
            continue
        elif token in scales:
            consumed = True
            if current == 0:
                current = 1
            current *= scales[token]
            if token == "thousand":
                total += current
                current = 0
        else:
            if consumed:
                break
    if not consumed:
        return None
    return total + current


# Nouns that indicate a nearby number is a participant/sample count rather
# than a year, percentage, p-value, or other incidental figure.
_SAMPLE_NOUN = (
    r"participants?|subjects?|patients?|volunteers?|controls?|cases?|"
    r"individuals?|samples?|specimens?|donors?|women|men|infants?|neonates?|"
    r"children|mice|rats|enrolled|recruited"
)

_TOTAL_OF_RE = re.compile(
    r"\btotal(?:\s+(?:sample\s+size|number))?\s+of\s+(\d[\d,]*)\b", re.IGNORECASE
)
_ANCHORED_NUMBER_RE = re.compile(
    r"\b(\d[\d,]*)\s+(?:" + _SAMPLE_NOUN + r")\b", re.IGNORECASE
)
_PLAIN_INTEGER_RE = re.compile(r"\d{1,3}(?:,\d{3})+|\d+")
# Any digit/comma run, so a malformed one ("1,2,3") is seen and rejected
# whole instead of being read as its first group or with commas dropped.
_NUMBER_TOKEN_RE = re.compile(r"\b(\d[\d,]*)\b")
_PERCENT_RE = re.compile(r"%|\bper\s*cent\b|\bpercent", re.IGNORECASE)

_NUMBER_WORD = (
    r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty"
    r"|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)"
)
# A phrase that opens with a spelled-out count of a sample noun: "Sixty-eight
# children were included: ... (n = 22)". Sentences can't start with digits,
# so authors spell the total out there even when later numbers are digits.
_LEADING_WORD_COUNT_RE = re.compile(
    r"^\s*(?:a\s+total\s+of\s+|approximately\s+|about\s+)?"
    rf"({_NUMBER_WORD}(?:[\s-]+(?:and[\s-]+)?{_NUMBER_WORD})*)"
    r"\s+(?:[A-Za-z-]+\s+){0,2}?"
    rf"(?:{_SAMPLE_NOUN})\b",
    re.IGNORECASE,
)


def _is_well_formed(number: str) -> bool:
    """True for plain digits or well-formed thousands groups ("1,234").

    "1,2,3", "12,34" and "1,2345" are not counts. A trailing comma comes from
    the surrounding text ("45, patients"), not the number.
    """
    return _PLAIN_INTEGER_RE.fullmatch(number.rstrip(",")) is not None


def _resolve_ambiguous_count(value: str) -> NormalizedTerm | None:
    """Resolve a free-text sentence that may mention more than one number.

    Resolution order (documented contract — see test_normalization.py):
      1. An explicit "total of N" / "total sample size of N" wins outright
         (e.g. "98 cases and 45 controls, for a total of 143 participants"
         -> 143), since the abstract is telling us which number is the
         overall size.
      2. Otherwise, take the FIRST number immediately followed by a
         sample-related noun, in reading order (e.g. "98 cases and 45
         controls" -> 98; "In 2019, 65 volunteers were enrolled" -> 65,
         correctly skipping the year).
      3. Otherwise, fall back to the first number in the text at all,
         unless it looks like a bare year (1900-2099) or a percentage —
         those are excluded as likely false positives.
    On every path a malformed comma-grouped number ("1,2,3", "12,34") is
    skipped like a year, so a later well-formed one can still resolve.
    """
    total_match = next(
        (m for m in _TOTAL_OF_RE.finditer(value) if _is_well_formed(m.group(1))),
        None,
    )
    if total_match:
        return NormalizedTerm(
            str(int(total_match.group(1).replace(",", ""))), "", "PRESENT", 0.9
        )

    anchored_match = next(
        (m for m in _ANCHORED_NUMBER_RE.finditer(value) if _is_well_formed(m.group(1))),
        None,
    )
    if anchored_match:
        return NormalizedTerm(
            str(int(anchored_match.group(1).replace(",", ""))), "", "PRESENT", 0.9
        )

    for match in _NUMBER_TOKEN_RE.finditer(value):
        if not _is_well_formed(match.group(1)):
            continue
        digits = match.group(1).replace(",", "")
        # A bare 1900-2099 is more likely a publication year than a sample
        # size when nothing anchors it to a sample-related noun.
        if len(digits) == 4 and digits.startswith(("19", "20")):
            continue
        tail = value[match.end() : match.end() + 12].lstrip()
        if tail.startswith("%") or tail.lower().startswith("percent"):
            continue
        return NormalizedTerm(str(int(digits)), "", "PRESENT", 0.7)

    return None


def normalize_sample_size(raw_value: Any) -> NormalizedTerm:
    """Return sample size as integer string (no ontology ID).

    See _resolve_ambiguous_count() for the rule used when free text
    mentions more than one number (multiple cohorts, a year, a percentage).
    """
    if raw_value is None or str(raw_value).strip() in ("", "null", "None"):
        return NormalizedTerm.absent()

    value = str(raw_value).strip()
    # A bare integer, optionally with well-formed thousands separators.
    # int(value.replace(",", "")) alone also accepted "1,2,3" as 123.
    if _PLAIN_INTEGER_RE.fullmatch(value):
        return NormalizedTerm(str(int(value.replace(",", ""))), "", "PRESENT", 1.0)

    # Word numbers ("ninety eight", "fifty dogs were studied"). Only for text
    # with no digits and no percentage: word2number reads the first number
    # words it finds and ignores everything else, so "two groups of 30"
    # came out as 2 and "fifty percent" as 50, both at confidence 1.0. Text
    # that does contain digits goes to _resolve_ambiguous_count's
    # documented rules instead.
    leading = _LEADING_WORD_COUNT_RE.match(value)
    if leading and not _PERCENT_RE.search(leading.group(0)):
        parsed = _simple_word_to_num(leading.group(1))
        if parsed is not None:
            return NormalizedTerm(str(parsed), "", "PRESENT", 1.0)

    if not any(ch.isdigit() for ch in value) and not _PERCENT_RE.search(value):
        if w2n is not None:
            try:
                parsed = w2n.word_to_num(value)
                return NormalizedTerm(str(int(parsed)), "", "PRESENT", 1.0)
            except ValueError:
                pass
        else:
            parsed = _simple_word_to_num(value)
            if parsed is not None:
                return NormalizedTerm(str(parsed), "", "PRESENT", 1.0)

    resolved = _resolve_ambiguous_count(value)
    if resolved is not None:
        return resolved

    return NormalizedTerm(value, "", "PARTIALLY_PRESENT", 0.5)
