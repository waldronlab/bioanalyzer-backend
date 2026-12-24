"""Fast abstract screening for large PubMed result sets.

The per-paper pipelines (v1/v2 in app/services/bugsigdb_analyzer) take a
median of 8-20 s per paper: one PubMed fetch, one long extraction prompt,
live OLS/NCBI ontology lookups and sometimes a second (condition
disambiguation) LLM call. That is too slow for tens of thousands of PubMed
records. This module answers the screening questions only, from PubMed data
alone, at the coarse level researchers search on:

1. PubMed search (``esearch``): every hit of a query, or a reproducible
   random sample of them (see :func:`search_pmids`).
2. Batched ``efetch`` (up to 200 PMIDs per request): title, the full
   abstract with its section labels, year, journal, MeSH headings, author
   keywords and publication types.
3. One LLM call per abstract (bounded concurrency), through the same LiteLLM
   provider abstraction as the main pipelines, returning strict JSON: a
   differential-abundance signature flag with a confidence, host species,
   body sites with their body region, conditions with their condition
   category and whether taxa differed by each, and where the samples came
   from (:data:`SAMPLE_SOURCES`). Regions and categories are the fixed keys
   of ``app.normalization.coarse_levels``; anything else becomes null.
   Conditions and a graded confidence are asked for on unflagged papers too,
   so they stay searchable by topic and a "maybe" band can be read off.

There are no ontology lookups and no second LLM call: ontology mapping can be
run later, offline, on the tags this produces.

Output: one CSV row per paper for the searchable table (:data:`CSV_COLUMNS`)
and one JSONL record per paper with everything, including the raw LLM
payload, latency and token usage. A failure on one paper is recorded on that
paper's row (status + masked error) and the run continues.

``likely_signature`` (CSV "Likely signature") is the high-recall flag: not a
review, and either flagged by the model or possible (signature confidence at
least :data:`MAYBE_SIGNATURE_CONFIDENCE`). The stricter flag, flagged by the
model and not a review, is the CSV's last column, "Signature in abstract";
the model's own flag stays in ``signature_present`` in the JSONL.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import json
import logging
import os
import random
import re
import statistics
import time
from datetime import date, timedelta
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
)

import requests
from defusedxml import ElementTree

from app.normalization.region_category import (
    body_region,
    condition_category,
    table_category,
    table_region,
)
from app.normalization.coarse_levels import (
    BODY_REGIONS,
    CATEGORY_KEYS,
    CONDITION_CATEGORIES,
    REGION_KEYS,
)
from app.services.data_retrieval import (
    _abstract_text,
    _all_text,
    _keywords,
    _mesh_terms,
    _publication_types,
    is_review_publication,
)
from app.utils.credential_masking import mask_exception_message, mask_string
from app.utils.ncbi_rate_limiter import wait_for_ncbi_slot

logger = logging.getLogger(__name__)

EUTILS_BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
# ESearch returns at most 9,999 PMIDs per call, and only from the first
# 10,000 records of a result set at all (retstart beyond that is refused).
ESEARCH_MAX_RETMAX = 9999
EFETCH_BATCH_SIZE = 200
DEFAULT_CONCURRENCY = 8
DEFAULT_SEED = 20261129
# Earliest publication date used when a large result set is split by date.
_EARLIEST_DATE = date(1781, 1, 1)

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_NOT_FOUND = "not_found"

# Unflagged papers at or above this signature confidence still count as
# likely signatures: 0.4 means groups' microbiota were compared but the
# abstract reports no taxa, so a signature may be in the full text. In
# same-day benchmarks (PR #159) this raised recall from 93-94% to 98-99% of
# 245 hand-labelled positives, passing 12-13 of 100 negatives (8-9 for the
# strict flag; the earlier prompt's flag passed 12).
MAYBE_SIGNATURE_CONFIDENCE = 0.4

CSV_COLUMNS: Tuple[str, ...] = (
    "PMID",
    "Title",
    "Year",
    "Journal",
    "Publication types",
    "Is review",
    "Likely signature",
    "Signature confidence",
    "Host species",
    "Body regions",
    "Condition categories",
    "Body site tags",
    "Condition tags",
    "Host species tags",
    "Sample sources",
    "Condition tags (taxa differ)",
    "Signature in abstract",
)
MULTI_VALUE_SEPARATOR = "; "

# Where the profiled samples come from. Lets the table separate host
# microbiome studies from soil, water, food or lab-culture ones without
# changing the signature flag (whether BugSigDB wants the latter is open).
SAMPLE_SOURCES: Dict[str, str] = {
    "human": "samples from people",
    "animal": "samples from any non-human animal, including laboratory animals",
    "plant": "samples from plants, their roots, leaves, seeds or rhizosphere",
    "environment": (
        "soil, water, sediment, air, built surfaces, wastewater, sludge "
        "or bioreactors"
    ),
    "food": "food, feed, beverages or fermented products",
    "in_vitro": (
        "cultures, fermentations or gut simulators run in the laboratory, "
        "including ones inoculated with host samples"
    ),
}
SOURCE_KEYS: Tuple[str, ...] = tuple(SAMPLE_SOURCES)


class EUtilsError(Exception):
    """An NCBI E-utilities request failed after retries (message masked)."""


# ---------------------------------------------------------------------------
# NCBI E-utilities client
# ---------------------------------------------------------------------------


class EUtilsClient:
    """Minimal E-utilities client: shared rate limit, retries, masked errors.

    Uses the process-wide NCBI limiter (app.utils.ncbi_rate_limiter): 10
    requests/s with an API key, NCBI_RATE_LIMIT_DELAY (default 3/s) without.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        email: Optional[str] = None,
        *,
        session: Optional[requests.Session] = None,
        max_retries: int = 4,
        timeout: Tuple[float, float] = (10.0, 60.0),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api_key = (api_key or "").strip() or None
        self.email = (email or "").strip() or None
        self.session = session or requests.Session()
        self.max_retries = max(1, max_retries)
        self.timeout = timeout
        self._sleep = sleep

    @classmethod
    def from_env(cls, **kwargs: Any) -> "EUtilsClient":
        return cls(
            api_key=os.getenv("NCBI_API_KEY"), email=os.getenv("EMAIL"), **kwargs
        )

    def _interval(self) -> float:
        if self.api_key:
            return 0.11
        try:
            return float(os.getenv("NCBI_RATE_LIMIT_DELAY", "0.34"))
        except ValueError:
            return 0.34

    def request(
        self, endpoint: str, params: Dict[str, Any], *, post: bool = False
    ) -> str:
        """GET (or POST, for long ID lists) an E-utilities endpoint and
        return the body. Retries 429/5xx and network errors with backoff."""
        url = f"{EUTILS_BASE_URL}/{endpoint}"
        data = {**params, "tool": "BioAnalyzer"}
        if self.email:
            data["email"] = self.email
        if self.api_key:
            data["api_key"] = self.api_key

        last_error = ""
        for attempt in range(self.max_retries):
            wait_for_ncbi_slot(self._interval())
            try:
                if post:
                    resp = self.session.post(url, data=data, timeout=self.timeout)
                else:
                    resp = self.session.get(url, params=data, timeout=self.timeout)
                status = getattr(resp, "status_code", 200)
                if status == 429 or status >= 500:
                    last_error = f"HTTP {status} from {endpoint}"
                else:
                    resp.raise_for_status()
                    return resp.text
            except requests.exceptions.RequestException as e:
                last_error = mask_exception_message(e)
            if attempt < self.max_retries - 1:
                delay = min(30.0, 2.0**attempt)
                logger.warning(
                    "NCBI %s failed (attempt %d/%d): %s; retrying in %.0fs",
                    endpoint,
                    attempt + 1,
                    self.max_retries,
                    last_error,
                    delay,
                )
                self._sleep(delay)
        raise EUtilsError(f"NCBI {endpoint} failed: {mask_string(last_error)}")


# ---------------------------------------------------------------------------
# Search and sampling
# ---------------------------------------------------------------------------


def _fmt_date(d: date) -> str:
    return d.strftime("%Y/%m/%d")


def esearch(
    client: EUtilsClient,
    term: str,
    *,
    retmax: int = 0,
    mindate: Optional[date] = None,
    maxdate: Optional[date] = None,
) -> Tuple[int, List[str]]:
    """One ESearch call: (total hit count, up to ``retmax`` PMIDs)."""
    params: Dict[str, Any] = {
        "db": "pubmed",
        "term": term,
        "retmode": "json",
        "retmax": max(0, min(int(retmax), ESEARCH_MAX_RETMAX)),
    }
    if mindate is not None and maxdate is not None:
        params.update(
            datetype="pdat", mindate=_fmt_date(mindate), maxdate=_fmt_date(maxdate)
        )
    body = client.request("esearch.fcgi", params, post=True)
    try:
        result = json.loads(body).get("esearchresult") or {}
    except (ValueError, AttributeError) as e:
        raise EUtilsError(f"Unreadable ESearch response: {mask_exception_message(e)}")
    if "ERROR" in result:
        raise EUtilsError(f"ESearch error: {mask_string(str(result['ERROR']))}")
    count = int(result.get("count", 0) or 0)
    ids = [str(i) for i in result.get("idlist") or []]
    return count, ids


def search_all_pmids(
    client: EUtilsClient, term: str, *, today: Optional[date] = None
) -> List[str]:
    """Every PMID matching ``term``, sorted ascending.

    Up to 9,999 hits this is one ESearch call. ESearch cannot page past the
    first 10,000 records of a result set, so a larger one is split by
    publication date (``datetype=pdat``) into ranges with at most 9,999 hits
    each, halving a range until it fits - the approach NCBI's EDirect uses.
    A single day with more than 9,999 hits (never seen in practice) keeps
    only its first 9,999 and logs a warning; so does a total that doesn't
    add up (e.g. records without a usable publication date).
    """
    total, ids = esearch(client, term, retmax=ESEARCH_MAX_RETMAX)
    if total <= ESEARCH_MAX_RETMAX:
        return sorted(set(ids), key=int)

    end = (today or date.today()) + timedelta(days=366)
    collected: List[str] = []

    def collect(lo: date, hi: date) -> None:
        count, _ = esearch(client, term, retmax=0, mindate=lo, maxdate=hi)
        if count == 0:
            return
        if count <= ESEARCH_MAX_RETMAX or lo >= hi:
            if count > ESEARCH_MAX_RETMAX:
                logger.warning(
                    "%d hits on %s alone; keeping the first %d",
                    count,
                    _fmt_date(lo),
                    ESEARCH_MAX_RETMAX,
                )
            _, part = esearch(
                client, term, retmax=ESEARCH_MAX_RETMAX, mindate=lo, maxdate=hi
            )
            collected.extend(part)
            return
        mid = lo + (hi - lo) // 2
        collect(lo, mid)
        collect(mid + timedelta(days=1), hi)

    collect(_EARLIEST_DATE, end)
    out = sorted(set(collected), key=int)
    if len(out) != total:
        logger.warning(
            "Date-split search found %d of %d PMIDs for the query "
            "(records outside the date ranges, or the index changed mid-run)",
            len(out),
            total,
        )
    return out


def select_pmids(
    pmids: Iterable[str],
    *,
    sample: Optional[int] = None,
    seed: int = DEFAULT_SEED,
    max_n: Optional[int] = None,
) -> List[str]:
    """Deduplicate and choose the PMIDs to screen.

    - ``sample=N``: a random sample of N, drawn with ``random.Random(seed)``
      from the PMIDs sorted numerically, so the same input set and seed always
      give the same sample (returned in ascending PMID order). PubMed keeps
      adding records, so re-running a query later can change its input set.
    - ``max_n``: keep at most this many (after sampling). Without a sample
      these are the most recent records (highest PMIDs).
    - Neither: all of them, in their given order.
    """
    ordered: List[str] = []
    seen = set()
    for p in pmids:
        p = str(p).strip()
        if p.isdigit() and p not in seen:
            seen.add(p)
            ordered.append(p)

    if sample is not None:
        pool = sorted(ordered, key=int)
        k = max(0, min(int(sample), len(pool)))
        chosen = sorted(random.Random(seed).sample(pool, k), key=int)
        return chosen[:max_n] if max_n is not None else chosen
    if max_n is not None:
        return sorted(ordered, key=int, reverse=True)[: max(0, int(max_n))]
    return ordered


# ---------------------------------------------------------------------------
# Batched efetch
# ---------------------------------------------------------------------------


def _year(article) -> str:
    for path in (
        "Journal/JournalIssue/PubDate/Year",
        "ArticleDate/Year",
        "Journal/JournalIssue/PubDate/MedlineDate",
    ):
        text = article.findtext(path) or ""
        m = re.search(r"\b(1[6-9]\d\d|2\d\d\d)\b", text)
        if m:
            return m.group(1)
    return ""


def parse_pubmed_records(xml_text: str) -> Dict[str, Dict[str, Any]]:
    """Parse an efetch (db=pubmed, retmode=xml) response into
    ``{pmid: record}``. Book records (PubmedBookArticle) are skipped."""
    root = ElementTree.fromstring(xml_text)
    records: Dict[str, Dict[str, Any]] = {}
    for art in root.findall("PubmedArticle"):
        pmid = (art.findtext("MedlineCitation/PMID") or "").strip()
        article = art.find("MedlineCitation/Article")
        if not pmid or article is None:
            continue
        title_node = article.find("ArticleTitle")
        records[pmid] = {
            "pmid": pmid,
            "title": _all_text(title_node) if title_node is not None else "",
            "abstract": _abstract_text(article),
            "year": _year(article),
            "journal": (
                _all_text(article.find("Journal/Title"))
                if article.find("Journal/Title") is not None
                else ""
            ),
            "mesh_terms": _mesh_terms(art),
            "keywords": _keywords(art),
            "publication_types": _publication_types(article),
        }
    return records


def efetch_records(
    client: EUtilsClient, pmids: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    """Fetch up to EFETCH_BATCH_SIZE records in one POST request."""
    if not pmids:
        return {}
    if len(pmids) > EFETCH_BATCH_SIZE:
        raise ValueError(f"at most {EFETCH_BATCH_SIZE} PMIDs per efetch")
    body = client.request(
        "efetch.fcgi",
        {"db": "pubmed", "id": ",".join(pmids), "retmode": "xml"},
        post=True,
    )
    return parse_pubmed_records(body)


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

# The fixed instructions come first and the record last, so providers with
# prompt caching (Gemini implicit caching, OpenAI) can reuse the prefix.
FAST_SCREEN_PROMPT_TEMPLATE = """\
You screen PubMed records for BugSigDB, a database of published microbiome
studies that report microbial taxa differing in abundance between groups of
samples. Read the record at the end (title, abstract, and the MeSH terms and
keywords PubMed lists for it) and return ONLY a JSON object, with no markdown
fences and no other text:

{{
  "signature": {{"present": <true or false>, "confidence": <number 0.0-1.0>}},
  "sample_sources": ["<SOURCE key>"],
  "host_species": [{{"term": "<sampled host, as written>", "species": "<scientific name or null>"}}],
  "body_sites": [{{"term": "<sampled site or sample type, as written>", "region": "<REGION key or null>"}}],
  "conditions": [{{"term": "<factor the compared groups differ by>", "category": "<CATEGORY key or null>", "taxa_differ": <true, false or null>}}]
}}

Rules:
- signature.present: true ONLY when the record states that specific microbial
  taxa (bacteria, archaea, fungi, viruses) are more or less abundant in one
  group of samples than in another (with statistics, or stated plainly as
  enriched, depleted, increased or decreased). The taxa must come from
  profiling the microbial community of the samples (sequencing, qPCR of
  several taxa, or culture of the samples). Do not infer it from the study
  design alone: a study that reports only diversity, only describes one
  group, or does not profile a microbial community is false. So is a study
  of one organism or strain (its genes, proteins, growth, metabolism,
  virulence, or the host's response to it) and a study of resistance or
  other genes that names no taxa.
- signature.confidence: how likely the paper reports such taxa, on one scale
  whether present is true or false. 1.0 = named taxa with statistics; 0.8 =
  clearly stated with statistical language; 0.6 = strongly implied (e.g.
  "the microbiota differed significantly between groups"); 0.4 = possible:
  the microbiota of groups were compared but the record reports only
  diversity, overall composition or no results; 0.2 = unlikely: microbiota
  were profiled but no groups were compared, or no difference was found;
  0.0 = no microbial community was profiled. When present is false,
  confidence is 0.4, 0.2 or 0.0.
- sample_sources: where the profiled samples come from, one or more SOURCE
  keys. [] if no samples were profiled.
- host_species: each host whose microbiome was sampled, in the record's words,
  with its scientific species name when the record makes the species clear
  (adults, children, infants and patients are all "Homo sapiens"), else
  null. [] if no host is named; never assume humans.
- body_sites: each sampled body site or sample type, in the record's words.
  [] if none is stated; never guess a typical site.
- conditions: the factors that define the groups whose microbiota are
  compared, most important first. If any compared group has a disease, the
  disease that defines the study population comes first, then the other
  factors that split the groups (treatment, exposure, measurement, response,
  time point). Do not list covariates, matching or adjustment variables,
  comorbidities, or outcomes that were only measured. List the compared
  factors whether or not signature.present is true: a study that reports no
  taxa, or finds no difference, still lists the factors it compared. Use the
  record's own words in natural
  word order, never a MeSH heading's inverted form ("chronic pancreatitis",
  not "Pancreatitis, Chronic"). For a disease give the most specific name the
  record uses: keep its type, subtype, cause or course (e.g. "alcoholic
  cirrhosis", not "cirrhosis"); drop severity, stage and activity qualifiers.
  Never give "healthy", "control" or "patients" as a condition. [] if the
  record compares no groups.
- taxa_differ (per condition): true when the record says specific taxa
  differ in abundance between the groups this factor defines; false when it
  says they do not (e.g. "did not differ", "had no effect") or reports only a
  diversity or overall-composition difference for it; null when the record
  does not say.
- region and category: exactly one key from the lists below, or null when none
  fits. Every body site gets a region and every condition a category.
- Use MESH TERMS and KEYWORDS only to confirm or complete what the title and
  abstract say; they also list background topics the study is not about.

REGIONS (key: what it covers):
{regions}

CATEGORIES (key: what it covers):
{categories}

SOURCES (key: what it covers):
{sources}

--- RECORD BEGIN ---
{record}
--- RECORD END ---
"""


def _vocabulary_block(vocab: Dict[str, str]) -> str:
    return "\n".join(f"- {key}: {desc}" for key, desc in vocab.items())


def build_record_text(record: Dict[str, Any]) -> str:
    lines = [
        f"Title: {record.get('title') or ''}",
        f"Journal: {record.get('journal') or ''}",
        f"Year: {record.get('year') or ''}",
        "",
        "ABSTRACT:",
        record.get("abstract") or "(no abstract in PubMed)",
    ]
    if record.get("mesh_terms"):
        lines += ["", "MESH TERMS:", "; ".join(record["mesh_terms"])]
    if record.get("keywords"):
        lines += ["", "KEYWORDS:", "; ".join(record["keywords"])]
    return "\n".join(lines)


def build_prompt(record: Dict[str, Any]) -> str:
    return FAST_SCREEN_PROMPT_TEMPLATE.format(
        regions=_vocabulary_block(BODY_REGIONS),
        categories=_vocabulary_block(CONDITION_CATEGORIES),
        sources=_vocabulary_block(SAMPLE_SOURCES),
        record=build_record_text(record),
    )


# ---------------------------------------------------------------------------
# LLM payload parsing and validation
# ---------------------------------------------------------------------------

_TRUE_STRINGS = {"true", "yes", "y", "1", "present"}
_FALSE_STRINGS = {"false", "no", "n", "0", "absent"}
_NULL_STRINGS = {"", "null", "none", "n/a", "na", "unknown"}


_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)


def parse_llm_json(text: str) -> Optional[Dict[str, Any]]:
    """The JSON object in an LLM answer (bare, fenced or with trailing text),
    or None when there is none.

    Same rules as bugsigdb_analyzer.field_extraction._parse_json_object, which
    is not imported here: importing that package builds the ontology
    grounding backend (and opens its database), which this path never uses.
    """
    text = (text or "").strip()
    candidates = [text]
    start, end = text.find("{"), text.rfind("}") + 1
    if start != -1 and end > start:
        candidates.append(text[start:end])
    fenced = _FENCED_JSON.search(text)
    if fenced:
        candidates.append(fenced.group(1))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed:
            return parsed
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in _TRUE_STRINGS


def _as_tristate(value: Any) -> Optional[bool]:
    """True / False when the model said so, None for null or anything else."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return True if value == 1 else False if value == 0 else None
    text = str(value).strip().lower() if value is not None else ""
    if text in _TRUE_STRINGS:
        return True
    if text in _FALSE_STRINGS:
        return False
    return None


def _as_confidence(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return round(min(1.0, max(0.0, f)), 3)


def _clean_term(value: Any) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    text = " ".join(str(value).split())
    return "" if text.lower() in _NULL_STRINGS else text


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _labelled_terms(
    items: Any,
    label_key: str,
    allowed: Sequence[str],
    invalid: List[str],
    fallback: Optional[Callable[[str], Optional[str]]] = None,
    table: Optional[Callable[[str], Optional[str]]] = None,
    flag_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """[{term, <label_key>}] with the label coerced to an allowed key or None.

    A near-miss spelling of one key (e.g. "ugenital", seen live) is corrected
    to it; anything else becomes None. Both are listed in ``invalid`` (as
    "region:ugenital->urogenital" or "region:hepatic") for diagnostics.

    Precedence: a term that is in the reviewed region/category table takes
    the table's value (``table(term)``), so predictions are classified the
    same way as BugSigDB's curated terms; otherwise the model's label; and
    when the model gives none, ``fallback(term)`` (table + keyword rules).

    With ``flag_key``, each item also carries that key as True / False / None
    (``_as_tristate``); a repeated term keeps True if any copy says True."""
    out: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, Optional[str]], Dict[str, Any]] = {}
    allowed_set = set(allowed)
    for item in _as_list(items):
        if isinstance(item, dict):
            term = _clean_term(item.get("term"))
            raw_label = item.get(label_key)
            flag = _as_tristate(item.get(flag_key)) if flag_key else None
        else:
            term, raw_label, flag = _clean_term(item), None, None
        if not term:
            continue
        label: Optional[str] = None
        if raw_label is not None:
            norm = " ".join(str(raw_label).split()).lower()
            if norm in allowed_set:
                label = norm
            elif norm not in _NULL_STRINGS:
                close = difflib.get_close_matches(norm, allowed, n=1, cutoff=0.85)
                label = close[0] if close else None
                invalid.append(
                    f"{label_key}:{raw_label}" + (f"->{label}" if label else "")
                )
        known = table(term) if table is not None else None
        if known is not None:
            label = known
        elif label is None and fallback is not None:
            label = fallback(term)
        key = (term.lower(), label)
        if key in seen:
            if flag_key:
                kept = seen[key]
                if flag is True or (kept[flag_key] is None and flag is False):
                    kept[flag_key] = flag
            continue
        entry: Dict[str, Any] = {"term": term, label_key: label}
        if flag_key:
            entry[flag_key] = flag
        seen[key] = entry
        out.append(entry)
    return out


# Spellings the model may give for a SOURCE key. No fuzzy matching: with six
# short keys it maps opposites ("in vivo" -> in_vitro) and noise ("planet").
_SOURCE_SYNONYMS: Dict[str, str] = {
    "people": "human",
    "patient": "human",
    "patients": "human",
    "mouse": "animal",
    "mice": "animal",
    "rat": "animal",
    "rats": "animal",
    "environmental": "environment",
    "soil": "environment",
    "water": "environment",
    "sediment": "environment",
    "wastewater": "environment",
    "vitro": "in_vitro",
    "invitro": "in_vitro",
    "culture": "in_vitro",
}


def _sample_sources(items: Any, invalid: List[str]) -> List[str]:
    """SOURCE keys in the model's order. A key's plural ("humans") or a known
    synonym ("mice", "in vitro", "soil") is mapped to it; anything else
    ("in vivo") is dropped. Mapped and dropped values are listed in
    ``invalid`` as "source:<value>->key" / "source:<value>"."""
    out: List[str] = []
    for item in _as_list(items):
        raw = _clean_term(item)
        if not raw:
            continue
        norm = re.sub(r"[\s-]+", "_", raw.lower())
        key = norm if norm in SOURCE_KEYS else None
        if key is None:
            single = norm[:-1] if norm.endswith("s") else norm
            key = (
                single
                if single in SOURCE_KEYS
                else _SOURCE_SYNONYMS.get(norm)
                or _SOURCE_SYNONYMS.get(norm.replace("_", ""))
            )
            invalid.append(f"source:{raw}" + (f"->{key}" if key else ""))
        if key and key not in out:
            out.append(key)
    return out


def coerce_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the LLM's JSON into the screening fields.

    Region/category values outside coarse_levels become None (the term is
    kept); the rejected labels are listed under ``invalid_labels``."""
    signature = payload.get("signature")
    if not isinstance(signature, dict):
        signature = {"present": signature}
    invalid: List[str] = []
    return {
        "signature_present": _as_bool(signature.get("present")),
        "signature_confidence": _as_confidence(signature.get("confidence")),
        "hosts": _host_terms(payload.get("host_species")),
        "body_sites": _labelled_terms(
            payload.get("body_sites"),
            "region",
            REGION_KEYS,
            invalid,
            body_region,
            table_region,
        ),
        "conditions": _labelled_terms(
            payload.get("conditions"),
            "category",
            CATEGORY_KEYS,
            invalid,
            condition_category,
            table_category,
            flag_key="taxa_differ",
        ),
        "sample_sources": _sample_sources(payload.get("sample_sources"), invalid),
        "invalid_labels": invalid,
    }


def _host_terms(items: Any) -> List[Dict[str, Optional[str]]]:
    """[{term, species}]; a bare string is taken as the term."""
    out: List[Dict[str, Optional[str]]] = []
    seen = set()
    for item in _as_list(items):
        if isinstance(item, dict):
            term = _clean_term(item.get("term"))
            species = _clean_term(item.get("species")) or None
        else:
            term, species = _clean_term(item), None
        term = term or species or ""
        if not term or (term.lower(), species) in seen:
            continue
        seen.add((term.lower(), species))
        out.append({"term": term, "species": species})
    return out


def _unique(values: Iterable[Optional[str]]) -> List[str]:
    out: List[str] = []
    for v in values:
        if v and v not in out:
            out.append(v)
    return out


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------

_RATE_LIMIT_MARKERS = ("ratelimit", "rate limit", "429", "quota", "resource_exhausted")
_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "serviceunavailable",
    "internalserver",
    "apiconnection",
    "503",
    "500",
    "502",
    "overloaded",
)


def _classify_error(response: Dict[str, Any]) -> Optional[str]:
    """'rate_limit', 'transient', 'error' or None (no error)."""
    if not response.get("error") and not str(response.get("text", "")).startswith(
        "Error:"
    ):
        return None
    blob = " ".join(
        str(response.get(k, "")) for k in ("error_type", "error", "text")
    ).lower()
    if any(m in blob for m in _RATE_LIMIT_MARKERS):
        return "rate_limit"
    if any(m in blob for m in _TRANSIENT_MARKERS):
        return "transient"
    return "error"


def _add_usage(total: Dict[str, int], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key, value in usage.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + int(value)


class LLMScreenError(Exception):
    """The LLM gave no usable answer for a paper (message masked)."""


async def call_llm(
    llm: Any,
    prompt: str,
    *,
    timeout: float = 120.0,
    parse_retries: int = 1,
    rate_limit_retries: int = 5,
    backoff_base: float = 2.0,
    reasoning_effort: Optional[str] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Tuple[Dict[str, Any], Dict[str, int], int]:
    """One screening call: (parsed JSON, summed token usage, attempts).

    ``llm`` is an LLMProviderManager (or anything with the same async
    ``chat(messages=..., json_mode=..., timeout=...)`` returning
    ``{"text", "usage", "error", "error_type"}``). Retries once when the
    answer is not a JSON object, and with exponential backoff on rate-limit
    or transient provider errors. Raises LLMScreenError otherwise.
    """
    usage: Dict[str, int] = {}
    attempts = 0
    parse_failures = 0
    retryable_failures = 0
    while True:
        attempts += 1
        extra = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
        response = await llm.chat(
            messages=[{"role": "user", "content": prompt}],
            json_mode=True,
            timeout=timeout,
            **extra,
        )
        response = response or {}
        _add_usage(usage, response.get("usage"))
        kind = _classify_error(response)
        if kind is None:
            parsed = parse_llm_json(response.get("text") or "")
            if parsed is not None:
                return parsed, usage, attempts
            parse_failures += 1
            if parse_failures > parse_retries:
                raise LLMScreenError("LLM answer was not a JSON object")
            continue
        detail = mask_string(str(response.get("error") or response.get("text")))
        if kind == "error":
            raise LLMScreenError(f"LLM call failed: {detail}")
        retryable_failures += 1
        if retryable_failures > rate_limit_retries:
            raise LLMScreenError(f"LLM call failed after retries: {detail}")
        delay = min(60.0, backoff_base * 2 ** (retryable_failures - 1))
        delay *= 1.0 + random.random() * 0.25
        logger.warning("LLM %s; retrying in %.1fs", kind.replace("_", " "), delay)
        await sleep(delay)


def default_llm() -> Any:
    """The configured provider (LLM_PROVIDER / LLM_MODEL / DEFAULT_MODEL,
    resolved exactly as for the main pipelines)."""
    from app.models.llm_provider import LLMProviderManager, resolve_provider_and_model

    provider, model = resolve_provider_and_model()
    return LLMProviderManager(provider=provider, model=model)


def describe_llm(llm: Any) -> str:
    provider = getattr(getattr(llm, "provider", None), "value", None)
    model = getattr(llm, "model", None)
    if isinstance(model, str) and model:
        if isinstance(provider, str) and not model.startswith(f"{provider}/"):
            return f"{provider}/{model}"
        return model
    return type(llm).__name__


# ---------------------------------------------------------------------------
# Per-paper screening
# ---------------------------------------------------------------------------


def _base_record(pmid: str, record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    record = record or {}
    pub_types = list(record.get("publication_types") or [])
    return {
        "pmid": pmid,
        "status": STATUS_OK,
        "error": None,
        "title": record.get("title", ""),
        "year": record.get("year", ""),
        "journal": record.get("journal", ""),
        "publication_types": pub_types,
        "is_review": is_review_publication(pub_types),
        "has_abstract": bool(record.get("abstract")),
        "mesh_terms": list(record.get("mesh_terms") or []),
        "keywords": list(record.get("keywords") or []),
        "signature_present": None,
        "signature_confidence": None,
        "likely_signature": None,
        "hosts": [],
        "host_species": [],
        "host_species_tags": [],
        "body_sites": [],
        "conditions": [],
        "body_regions": [],
        "condition_categories": [],
        "sample_sources": [],
        "invalid_labels": [],
        "llm_payload": None,
        "llm_attempts": 0,
        "latency_s": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "total_tokens": None,
        "model": None,
    }


def is_likely_signature(
    signature_present: Optional[bool],
    signature_confidence: Optional[float],
    is_review: bool,
) -> bool:
    """High-recall flag: not a review, and flagged by the model or possible
    (confidence >= :data:`MAYBE_SIGNATURE_CONFIDENCE`). Without a confidence
    the model's flag alone decides."""
    if is_review:
        return False
    if signature_present:
        return True
    # _as_confidence rounds to 3 places, so a stored 0.4 (or "0.4") compares
    # as exactly 0.4.
    conf = _as_confidence(signature_confidence)
    return conf is not None and conf >= MAYBE_SIGNATURE_CONFIDENCE


def _signature_in_abstract(result: Dict[str, Any]) -> Optional[bool]:
    """Strict flag: the model flagged a signature and it is not a review.
    None (blank in the CSV) wherever ``likely_signature`` is None."""
    if result.get("likely_signature") is None:
        return None
    return bool(result.get("signature_present") and not result.get("is_review"))


async def screen_record(
    pmid: str,
    record: Optional[Dict[str, Any]],
    llm: Any,
    *,
    timeout: float = 120.0,
    reasoning_effort: Optional[str] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Dict[str, Any]:
    """Screen one fetched PubMed record. Never raises: failures are recorded
    in ``status``/``error`` (masked)."""
    out = _base_record(pmid, record)
    if record is None:
        out.update(status=STATUS_NOT_FOUND, error="PMID not returned by PubMed efetch")
        return out
    out["model"] = describe_llm(llm)
    started = time.perf_counter()
    try:
        payload, usage, attempts = await call_llm(
            llm,
            build_prompt(record),
            timeout=timeout,
            reasoning_effort=reasoning_effort,
            sleep=sleep,
        )
        fields = coerce_payload(payload)
        out.update(fields)
        # Host species: the scientific name, or the paper's term when the
        # model gave none; the tags are always the paper's terms.
        out["host_species"] = _unique(
            h["species"] or h["term"] for h in fields["hosts"]
        )
        out["host_species_tags"] = _unique(h["term"] for h in fields["hosts"])
        out["body_regions"] = _unique(s["region"] for s in fields["body_sites"])
        out["condition_categories"] = _unique(
            c["category"] for c in fields["conditions"]
        )
        out["likely_signature"] = is_likely_signature(
            fields["signature_present"],
            fields["signature_confidence"],
            out["is_review"],
        )
        out["llm_payload"] = payload
        out["llm_attempts"] = attempts
        for key in (
            "prompt_tokens",
            "completion_tokens",
            "reasoning_tokens",
            "cached_tokens",
            "total_tokens",
        ):
            out[key] = usage.get(key)
    except Exception as e:  # one paper must never abort the run
        out.update(status=STATUS_ERROR, error=mask_exception_message(e))
    out["latency_s"] = round(time.perf_counter() - started, 3)
    return out


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _join(values: Iterable[Any]) -> str:
    return MULTI_VALUE_SEPARATOR.join(str(v) for v in values if v)


def _yes_no(value: Optional[bool]) -> str:
    if value is None:
        return ""
    return "yes" if value else "no"


def csv_row(result: Dict[str, Any]) -> Dict[str, str]:
    conf = result.get("signature_confidence")
    return {
        "PMID": result.get("pmid", ""),
        "Title": result.get("title", ""),
        "Year": str(result.get("year") or ""),
        "Journal": result.get("journal", ""),
        "Publication types": _join(result.get("publication_types") or []),
        "Is review": _yes_no(result.get("is_review")),
        "Likely signature": _yes_no(result.get("likely_signature")),
        "Signature confidence": "" if conf is None else f"{conf:g}",
        "Host species": _join(result.get("host_species") or []),
        "Body regions": _join(result.get("body_regions") or []),
        "Condition categories": _join(result.get("condition_categories") or []),
        "Body site tags": _join(s["term"] for s in result.get("body_sites") or []),
        "Condition tags": _join(
            _unique(c["term"] for c in result.get("conditions") or [])
        ),
        "Host species tags": _join(result.get("host_species_tags") or []),
        "Sample sources": _join(result.get("sample_sources") or []),
        "Condition tags (taxa differ)": _join(
            _unique(
                c["term"]
                for c in result.get("conditions") or []
                if c.get("taxa_differ") is True
            )
        ),
        "Signature in abstract": _yes_no(_signature_in_abstract(result)),
    }


def render_csv(results: Iterable[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS))
    writer.writeheader()
    for r in results:
        writer.writerow(csv_row(r))
    return buf.getvalue()


class ResultWriter:
    """Streams results to the CSV and JSONL files as papers finish, so an
    interrupted run keeps everything screened so far."""

    def __init__(self, csv_path: Optional[str], jsonl_path: Optional[str]) -> None:
        self._csv_file = (
            open(csv_path, "w", encoding="utf-8", newline="") if csv_path else None
        )
        self._jsonl_file = (
            open(jsonl_path, "w", encoding="utf-8") if jsonl_path else None
        )
        self._csv = None
        if self._csv_file:
            self._csv = csv.DictWriter(self._csv_file, fieldnames=list(CSV_COLUMNS))
            self._csv.writeheader()

    def write(self, result: Dict[str, Any]) -> None:
        if self._csv:
            self._csv.writerow(csv_row(result))
            self._csv_file.flush()
        if self._jsonl_file:
            self._jsonl_file.write(json.dumps(result, ensure_ascii=False) + "\n")
            self._jsonl_file.flush()

    def close(self) -> None:
        for f in (self._csv_file, self._jsonl_file):
            if f:
                f.close()

    def __enter__(self) -> "ResultWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def summarize(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Run totals: counts by status, median latency and tokens per paper."""
    ok = [r for r in results if r.get("status") == STATUS_OK]

    def _median(key: str) -> Optional[float]:
        vals = [r[key] for r in ok if isinstance(r.get(key), (int, float))]
        return round(statistics.median(vals), 3) if vals else None

    def _total(key: str) -> int:
        return sum(r[key] for r in ok if isinstance(r.get(key), (int, float)))

    return {
        "papers": len(results),
        "ok": len(ok),
        "errors": sum(1 for r in results if r.get("status") == STATUS_ERROR),
        "not_found": sum(1 for r in results if r.get("status") == STATUS_NOT_FOUND),
        "likely_signature": sum(1 for r in ok if r.get("likely_signature")),
        "signature_in_abstract": sum(1 for r in ok if _signature_in_abstract(r)),
        "reviews": sum(1 for r in results if r.get("is_review")),
        "median_latency_s": _median("latency_s"),
        "median_prompt_tokens": _median("prompt_tokens"),
        "median_completion_tokens": _median("completion_tokens"),
        "total_prompt_tokens": _total("prompt_tokens"),
        "total_completion_tokens": _total("completion_tokens"),
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _batches(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


async def screen_pmids(
    pmids: Sequence[str],
    *,
    client: Optional[EUtilsClient] = None,
    llm: Any = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    batch_size: int = EFETCH_BATCH_SIZE,
    timeout: float = 120.0,
    reasoning_effort: Optional[str] = None,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> List[Dict[str, Any]]:
    """Fetch and screen ``pmids``; returns one result per PMID, in input order.

    Records are fetched EFETCH_BATCH_SIZE at a time; the next batch is
    fetched while the current one is screened. At most ``concurrency`` LLM
    calls run at once. ``on_result`` is called as each paper finishes.
    """
    client = client or EUtilsClient.from_env()
    llm = llm if llm is not None else default_llm()
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    batch_size = max(1, min(int(batch_size), EFETCH_BATCH_SIZE))
    results: Dict[str, Dict[str, Any]] = {}

    async def fetch(batch: Sequence[str]) -> Tuple[Dict[str, Dict[str, Any]], str]:
        try:
            return await asyncio.to_thread(efetch_records, client, list(batch)), ""
        except Exception as e:
            return {}, mask_exception_message(e)

    async def screen_one(pmid: str, record: Optional[Dict[str, Any]]) -> None:
        async with semaphore:
            result = await screen_record(
                pmid,
                record,
                llm,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
                sleep=sleep,
            )
        results[pmid] = result
        if on_result is not None:
            on_result(result)

    def failed(pmid: str, error: str) -> None:
        result = _base_record(pmid, None)
        result.update(status=STATUS_ERROR, error=f"PubMed efetch failed: {error}")
        results[pmid] = result
        if on_result is not None:
            on_result(result)

    batches = list(_batches(list(pmids), batch_size))
    next_fetch = asyncio.ensure_future(fetch(batches[0])) if batches else None
    for i, batch in enumerate(batches):
        records, error = await next_fetch
        next_fetch = (
            asyncio.ensure_future(fetch(batches[i + 1]))
            if i + 1 < len(batches)
            else None
        )
        if error:
            for pmid in batch:
                failed(pmid, error)
            continue
        await asyncio.gather(*(screen_one(p, records.get(p)) for p in batch))

    return [results[p] for p in pmids if p in results]


def search_pmids(
    query: str,
    *,
    client: Optional[EUtilsClient] = None,
    sample: Optional[int] = None,
    seed: int = DEFAULT_SEED,
    max_n: Optional[int] = None,
) -> Tuple[List[str], int]:
    """(PMIDs to screen, number of hits) for a PubMed query.

    The whole result set is collected first (one ESearch call up to 9,999
    hits, date-split beyond that; see :func:`search_all_pmids`) and
    :func:`select_pmids` picks from it, so a sample is drawn from all hits,
    not just the first 10,000, and ``max_n`` means the most recent records.
    """
    client = client or EUtilsClient.from_env()
    all_ids = search_all_pmids(client, query)
    return select_pmids(all_ids, sample=sample, seed=seed, max_n=max_n), len(all_ids)
