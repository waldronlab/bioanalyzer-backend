"""
PMC XML section parsing and text-preparation helpers for the BugSigDB
analyzer.
"""

import re
from typing import Dict, List, Optional, Sequence, Tuple

from defusedxml import ElementTree
from xml.etree.ElementTree import Element as ETElement

# ---------------------------------------------------------------------------
# PMC XML section parser
# ---------------------------------------------------------------------------

# Checked in order; the first pattern that matches a section title wins.
#
# SUPPLEMENTARY is tested before METHODS on purpose: "Supplementary
# Material" contains "material" and used to be filed under METHODS, where it
# ate Methods budget with figure/media stubs. The pattern is anchored to
# "supplementary"/"supplemental" so a real Methods subsection such as
# "Probiotic supplementation" is not swept up.
#
# METHODS covers the headings microbiome papers actually use for the study
# population and design ("Participants", "Subjects", "Study population",
# "Study design", "Cohort", "Enrolment/Recruitment", "Sample collection",
# "Ethics statement"). Before this, those sections fell into OTHER and its
# 400-char budget, so the model usually never saw who was studied.
_SECTION_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("ABSTRACT", re.compile(r"abstract", re.I)),
    ("INTRODUCTION", re.compile(r"intro(?:duction)?|background", re.I)),
    ("SUPPLEMENTARY", re.compile(r"supplementa(?:ry|l)\b|appendix", re.I)),
    (
        "METHODS",
        re.compile(
            r"method|material|patient|protocol|statistical|participant|subject"
            r"|population|cohort|study\s+design|enrol|recruit|sample\s+collection"
            r"|ethic",
            re.I,
        ),
    ),
    ("RESULTS", re.compile(r"result|finding", re.I)),
    ("DISCUSSION", re.compile(r"discussion|conclusion|summary", re.I)),
]


_LABELLED_BLOCK = re.compile(r"^([A-Za-z][^:\n]{0,80}):[ \t]*", re.M)


def _parse_labelled_text(text: str) -> Dict[str, str]:
    """Parse the `Header: text` blocks data_retrieval emits for PMC articles.

    Falls back to {"FULL_TEXT": text} when no headers are present, so callers
    still receive the whole body rather than nothing.
    """
    matches = list(_LABELLED_BLOCK.finditer(text))
    if not matches:
        return {"FULL_TEXT": text}

    sections: Dict[str, List[str]] = {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[match.end() : end].strip()
        if body:
            sections.setdefault(_classify_section_title(match.group(1)), []).append(
                body
            )

    return {key: "\n".join(vals) for key, vals in sections.items()} or {
        "FULL_TEXT": text
    }


# The label data_retrieval._body_section_blocks() gives untitled <sec> blocks
# and <body> paragraphs outside any <sec>. That text is unsectioned body text,
# so it belongs in FULL_TEXT (20k budget), not OTHER (1k). It used to match no
# pattern and fall into OTHER, so for letters, short reports and other papers
# without titled sections everything past the first ~1,000 characters of the
# body (usually the methods and results) was cut before the model saw it.
_UNSECTIONED_BODY_LABEL = "FULL TEXT"


def _classify_section_title(title: str) -> str:
    if not title:
        return "OTHER"
    title_upper = title.strip().upper()
    if title_upper == _UNSECTIONED_BODY_LABEL:
        return "FULL_TEXT"
    for canonical, pattern in _SECTION_PATTERNS:
        if pattern.search(title_upper):
            return canonical
    return "OTHER"


def _local_tag(tag: str) -> str:
    """Strip the XML namespace prefix from an ElementTree tag (e.g. '{ns}sec' -> 'sec')."""
    return tag.split("}")[-1] if "}" in tag else tag


def _parse_pmc_sections(xml_text: str) -> Dict[str, str]:
    if not xml_text or not xml_text.strip():
        return {}
    if not xml_text.lstrip().startswith("<"):
        return _parse_labelled_text(xml_text)
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        start = xml_text.find("<")
        if start > 0:
            try:
                root = ElementTree.fromstring(xml_text[start:])
            except ElementTree.ParseError:
                return {"FULL_TEXT": xml_text}
        else:
            return {"FULL_TEXT": xml_text}

    sections: Dict[str, List[str]] = {}

    def _walk(node: ETElement, inherited_label: str = "OTHER") -> None:
        tag = _local_tag(node.tag)
        if tag == "sec":
            ns_prefix = (node.tag.split("}")[0] + "}") if "}" in node.tag else ""
            title_el = node.find(f".//{ns_prefix}title")
            if title_el is None:
                title_el = node.find(f"{ns_prefix}title")
            raw_title = ""
            if title_el is not None:
                raw_title = (title_el.text or "").strip() or "".join(
                    title_el.itertext()
                ).strip()
            label = _classify_section_title(raw_title) if raw_title else inherited_label

            para_texts: List[str] = []
            for child in node:
                child_tag = _local_tag(child.tag)
                if child_tag == "p":
                    text = "".join(child.itertext()).strip()
                    if text:
                        para_texts.append(text)
                elif child_tag not in ("sec", "title"):
                    inline = "".join(child.itertext()).strip()
                    if inline:
                        para_texts.append(inline)
            if para_texts:
                sections.setdefault(label, []).extend(para_texts)
            for child in node:
                child_tag = _local_tag(child.tag)
                if child_tag == "sec":
                    _walk(child, label)
        else:
            for child in node:
                _walk(child, inherited_label)

    _walk(root)
    return {k: "\n\n".join(v) for k, v in sections.items() if v}


# ---------------------------------------------------------------------------
# Text preparation
# ---------------------------------------------------------------------------

# ~24k chars is roughly 6k tokens: comfortably inside every supported
# model's context and still cheap, versus the previous 8k cap that cut most
# Methods sections (where host, body site, cohort and sample size live)
# after 3k chars.
_CONTEXT_CHAR_LIMIT = 24_000

_SECTION_BUDGETS: Dict[str, int] = {
    "ABSTRACT": 2_500,
    "METHODS": 9_000,
    "RESULTS": 6_000,
    "INTRODUCTION": 1_500,
    "DISCUSSION": 1_500,
    "OTHER": 1_000,
    # An unsectioned body is the entire paper; the old 400-char OTHER default
    # meant Methods/Results never reached the model at all.
    "FULL_TEXT": 20_000,
}


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = " [truncated]"
    if max_chars <= len(suffix):
        return text[:max_chars]
    limit = max_chars - len(suffix)
    cut = text[:limit]
    last_period = cut.rfind(".")
    if last_period > limit * 0.7:
        cut = cut[: last_period + 1]
    return cut + suffix


def prepare_analysis_context(
    abstract: str,
    full_text: str,
    *,
    char_limit: int = _CONTEXT_CHAR_LIMIT,
) -> str:
    abstract = (abstract or "").strip()
    full_text = (full_text or "").strip()
    if not full_text:
        if not abstract:
            return ""
        return f"ABSTRACT:\n{_truncate(abstract, char_limit)}"

    sections = _parse_pmc_sections(full_text)
    if not sections:
        sections = {"FULL_TEXT": full_text}
    if abstract:
        sections["ABSTRACT"] = abstract

    ordered_keys = [
        "ABSTRACT",
        "METHODS",
        "RESULTS",
        "INTRODUCTION",
        "DISCUSSION",
        "FULL_TEXT",
    ]
    remaining_keys = [k for k in sections if k not in ordered_keys]
    key_order = ordered_keys + remaining_keys

    parts: List[str] = []
    total_chars = 0

    for key in key_order:
        if key not in sections or not sections[key].strip():
            continue
        budget = _SECTION_BUDGETS.get(key, _SECTION_BUDGETS["OTHER"])
        remaining_budget = char_limit - total_chars
        if remaining_budget <= 15:
            break
        separator = "\n\n" if parts else ""
        header = f"{key}:\n"
        overhead = len(separator) + len(header)
        effective_budget = max(0, min(budget, remaining_budget - overhead))
        if effective_budget <= 0:
            break
        section_text = _truncate(sections[key], effective_budget)
        parts.append(f"{separator}{header}{section_text}")
        total_chars += overhead + len(section_text)

    return "".join(parts)


# MeSH headings plus author keywords rarely exceed ~600 chars; the cap only
# guards against a pathological record.
_INDEX_TERMS_CHAR_LIMIT = 1_500


def format_index_terms(
    mesh_terms: Optional[Sequence[str]] = None,
    keywords: Optional[Sequence[str]] = None,
) -> str:
    """Labelled MeSH/keyword blocks for the extraction prompt ('' if none)."""
    blocks = []
    mesh = [t.strip() for t in (mesh_terms or []) if t and t.strip()]
    kws = [k.strip() for k in (keywords or []) if k and k.strip()]
    if mesh:
        blocks.append(
            "MESH TERMS:\n" + _truncate("; ".join(mesh), _INDEX_TERMS_CHAR_LIMIT)
        )
    if kws:
        blocks.append(
            "KEYWORDS:\n" + _truncate("; ".join(kws), _INDEX_TERMS_CHAR_LIMIT)
        )
    return "\n\n".join(blocks)


def build_analysis_text(
    title: str,
    abstract: str,
    full_text: str,
    *,
    mesh_terms: Optional[Sequence[str]] = None,
    keywords: Optional[Sequence[str]] = None,
    include_index_terms: bool = True,
) -> str:
    """The paper text the extraction prompt sees.

    Abstract/full text as from prepare_analysis_context, then the PubMed
    index terms. A paper with no abstract in PubMed (letters, short reports)
    falls back to its title, so it still gets an analysis instead of none.
    """
    text = prepare_analysis_context(abstract, full_text)
    if not text.strip() and (title or "").strip() and title.strip() != "N/A":
        text = f"TITLE ONLY (no abstract in PubMed):\n{title.strip()}"
    if not text.strip():
        return ""
    if include_index_terms:
        terms = format_index_terms(mesh_terms, keywords)
        if terms:
            text = f"{text}\n\n{terms}"
    return text
