"""PubMed data retrieval service for metadata and full text extraction."""

import os
import requests
import time
import asyncio
import contextvars
import logging
from typing import List, Dict, Any, Optional
from defusedxml import ElementTree

try:
    from app.utils.config import NCBI_RATE_LIMIT_DELAY, API_TIMEOUT, USE_FULLTEXT
except ImportError:
    NCBI_RATE_LIMIT_DELAY = 0.34
    API_TIMEOUT = 30
    USE_FULLTEXT = True

from app.utils.credential_masking import mask_exception_message
from app.utils.ncbi_rate_limiter import wait_for_ncbi_slot

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Ceilings for the two NCBI fetches behind an analysis. Both previously timed
# out hard (6s / 8s) and returned empty, which was survivable while only ~400
# chars of body text ever reached the prompt; now that parsing.py budgets real
# Methods/Results text, losing the full text loses the extraction, so the
# full-text fetch gets the longer ceiling. Env-overridable for slow networks.
METADATA_FETCH_TIMEOUT = float(os.getenv("NCBI_METADATA_TIMEOUT", "15"))
FULLTEXT_FETCH_TIMEOUT = float(os.getenv("NCBI_FULLTEXT_TIMEOUT", "30"))

# What happened to the full-text fetch behind an analysis, on the dict
# get_texts_for_analysis_async returns as .full_text_status (with the cause of
# a failure in .full_text_error). Only FULLTEXT_FAILED means the analysis ran
# on less text than the paper has: callers cache such a result for a shorter
# time so a later successful fetch can replace it.
FULLTEXT_RETRIEVED = "retrieved"  # PMC full text fetched
FULLTEXT_NOT_AVAILABLE = "not_available"  # paper isn't in PMC
FULLTEXT_DISABLED = "disabled"  # USE_FULLTEXT is off
FULLTEXT_FAILED = "failed"  # in PMC (or unknown) but the fetch failed

# get_pmc_fulltext() and its helpers swallow errors and return ""/None, the
# same as "not in PMC". While get_texts_for_analysis_async waits on them they
# note each failure here instead (asyncio.to_thread runs them in a copy of the
# caller's context, which shares this list), keeping their return values -
# and every existing caller - unchanged.
_fulltext_failures: contextvars.ContextVar[Optional[List[str]]] = (
    contextvars.ContextVar("_fulltext_failures", default=None)
)


class AnalysisTexts(dict):
    """The texts dict, plus how the full-text fetch went as attributes.

    Attributes rather than keys, so the dict's contents - compared and
    consumed as-is elsewhere - are unchanged. Read them with getattr and a
    default: a mocked or older retriever returns a plain dict.
    """

    full_text_status: str = ""
    full_text_error: str = ""


def _note_fulltext_failure(reason: str) -> None:
    failures = _fulltext_failures.get()
    if failures is not None:
        failures.append(reason)


def _local_tag(tag: str) -> str:
    """Strip the XML namespace prefix from an ElementTree tag ('{ns}sec' -> 'sec')."""
    return tag.split("}")[-1] if "}" in tag else tag


def _all_text(node) -> str:
    """All text under `node`, including inline markup, whitespace-collapsed.

    `node.text` alone stops at the first child element, so a paragraph like
    `<p>Patients with <italic>E. coli</italic> were enrolled.</p>` would yield
    only "Patients with ".
    """
    return " ".join(" ".join(node.itertext()).split())


def _abstract_text(article) -> str:
    """The PubMed abstract, keeping structured-abstract labels.

    A structured abstract has one <AbstractText Label="METHODS"> per part;
    the labels tell the LLM which sentences define the study groups.
    """
    parts = []
    for node in article.findall(".//Abstract/AbstractText"):
        text = _all_text(node)
        if not text:
            continue
        label = (node.get("Label") or "").strip()
        if label and label.upper() != "UNLABELLED":
            text = f"{label.upper()}: {text}"
        parts.append(text)
    return "\n".join(parts)


def _mesh_terms(root) -> List[str]:
    """MeSH descriptor names indexed for the paper; major topics marked with '*'."""
    terms = []
    for heading in root.findall(".//MedlineCitation/MeshHeadingList/MeshHeading"):
        descriptor = heading.find("DescriptorName")
        if descriptor is None:
            continue
        name = _all_text(descriptor)
        if not name:
            continue
        major = descriptor.get("MajorTopicYN") == "Y" or any(
            q.get("MajorTopicYN") == "Y" for q in heading.findall("QualifierName")
        )
        terms.append(f"{name}*" if major else name)
    return terms


def _keywords(root) -> List[str]:
    """Author keywords from the PubMed record."""
    return [
        text
        for text in (
            _all_text(k) for k in root.findall(".//MedlineCitation/KeywordList/Keyword")
        )
        if text
    ]


# PubMed publication types that mark a paper as a review of other studies
# rather than a report of its own data. A review can describe differential
# abundance found by the studies it summarises, so its abstract trips the
# signature flag, but BugSigDB curates signatures from primary studies; in
# the search-recall benchmark 6 of the 23 flagged non-curatable papers had
# one of these types and none of the 245 curatable papers did. Matched
# case-insensitively against <PublicationType> names (see
# https://www.nlm.nih.gov/mesh/pubtypes.html). Editorials, comments and
# letters are left out on purpose: a research letter can report primary data.
REVIEW_PUBLICATION_TYPES = frozenset(
    {
        "review",
        "systematic review",
        "meta-analysis",
        "network meta-analysis",
        "scoping review",
    }
)


def _publication_types(root) -> List[str]:
    """PubMed publication types for the record (e.g. "Journal Article",
    "Review"), in record order, without duplicates."""
    types: List[str] = []
    for node in root.findall(".//PublicationTypeList/PublicationType"):
        name = _all_text(node)
        if name and name not in types:
            types.append(name)
    return types


def is_review_publication(publication_types: Optional[List[str]]) -> bool:
    """True when any publication type is a review type
    (REVIEW_PUBLICATION_TYPES)."""
    return any(
        (t or "").strip().lower() in REVIEW_PUBLICATION_TYPES
        for t in publication_types or []
    )


def _body_section_blocks(body) -> List[str]:
    """PMC `<body>` rendered as `Header: text` blocks, one per top-level `<sec>`.

    The headers are what let bugsigdb_analyzer/parsing.py budget Methods and
    Results separately instead of treating the whole body as one blob.
    Paragraphs outside any `<sec>` fall back to a single "Full Text" block.
    """
    blocks: List[str] = []

    for sec in (child for child in body if _local_tag(child.tag) == "sec"):
        title = next((_all_text(c) for c in sec if _local_tag(c.tag) == "title"), "")
        text = " ".join(
            t
            for t in (_all_text(p) for p in sec.iter() if _local_tag(p.tag) == "p")
            if t
        )
        if text:
            blocks.append(f"{title or 'Full Text'}: {text}")

    loose = " ".join(
        t for t in (_all_text(p) for p in body if _local_tag(p.tag) == "p") if t
    )
    if loose:
        blocks.append(f"Full Text: {loose}")

    return blocks


class PubMedRetrieverError(Exception):
    """Custom exception for PubMed retrieval errors."""

    pass


class PubMedRetriever:
    """Fetches papers from PubMed/PMC via NCBI E-utilities.

    Handles rate limiting (NCBI requires 0.34s between requests) and retries.
    Caches results to avoid hitting API limits.
    """

    BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    DEFAULT_TIMEOUT = 10
    MAX_RETRIES = 3

    def __init__(
        self, api_key: Optional[str] = None, email: str = "bioanalyzer@example.com"
    ):
        """Create retriever instance.

        Args:
            api_key: NCBI API key (optional but recommended for higher rate limits).
            email: Contact email for NCBI requests (required by their ToS).
        """
        self.api_key = api_key
        self.email = email
        self.session = self._create_session()
        self._verify_connectivity()

    def _create_session(self) -> requests.Session:
        """Set up HTTP session with proper User-Agent header."""
        session = requests.Session()
        session.headers.update(
            {"User-Agent": f"BioAnalyzer/1.0 (contact: {self.email})"}
        )
        return session

    def _verify_connectivity(self, retries: int = 3) -> None:
        """Verify NCBI E-utilities connectivity on startup."""
        test_url = f"{self.BASE_URL}/esearch.fcgi"
        params = {"db": "pubmed", "term": "cancer", "retmax": 1}
        for attempt in range(retries):
            try:
                timeout_val = API_TIMEOUT if API_TIMEOUT else 10
                resp = self.session.get(test_url, params=params, timeout=timeout_val)
                resp.raise_for_status()
                logger.info("NCBI E-utilities reachable")
                return
            except requests.exceptions.RequestException as e:
                safe_error = mask_exception_message(e)
                logger.warning(
                    f"NCBI connectivity check failed (attempt {attempt+1}/{retries}): {safe_error}"
                )
                if attempt < retries - 1:
                    time.sleep(2**attempt)
                else:
                    safe_error = mask_exception_message(e)
                    logger.warning(
                        f"Unable to reach NCBI E-utilities after retries: {safe_error}. App will continue with limited functionality."
                    )

    def _make_request(
        self, endpoint: str, params: Dict[str, Any], retries: int = None
    ) -> Optional[str]:
        """
        Make request to NCBI E-utilities with retry logic and rate limiting.

        Returns:
            Response text or None if all retries failed
        """
        if retries is None:
            retries = self.MAX_RETRIES

        url = f"{self.BASE_URL}/{endpoint}"
        params = self._prepare_request_params(params)

        for attempt in range(retries):
            try:
                self._apply_rate_limiting()
                response = self._execute_request(url, params)
                response.raise_for_status()
                return response.text
            except requests.exceptions.RequestException as e:
                if not self._handle_request_error(e, attempt, retries):
                    return None

        logger.error(f"All retry attempts failed for {endpoint}")
        return None

    def _prepare_request_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Prepare request parameters with required fields."""
        if self.api_key:
            params["api_key"] = self.api_key
        params.update({"email": self.email, "tool": "BioAnalyzer"})
        return params

    def _apply_rate_limiting(self):
        """Apply NCBI rate limiting.

        NCBI's documented policy allows 10 req/s with an API key vs 3 req/s
        without one - self.api_key is already sent on every request
        (_prepare_request_params), so this was leaving a safe 3x+ speedup on
        the table. 0.11s (~9.1 req/s) mirrors the same, already-in-production
        numbers app.normalization.host_species._rate_limit_delay() uses.
        """
        delay = 0.11 if self.api_key else NCBI_RATE_LIMIT_DELAY
        wait_for_ncbi_slot(delay)

    def _execute_request(self, url: str, params: Dict[str, Any]) -> requests.Response:
        """Execute the HTTP request."""
        timeout = min(API_TIMEOUT or 30, 8)
        return self.session.get(url, params=params, timeout=(5, timeout))

    def _handle_request_error(
        self,
        error: requests.exceptions.RequestException,
        attempt: int,
        max_retries: int,
    ) -> bool:
        """Handle request errors and determine if retry should continue."""
        status = (
            getattr(error.response, "status_code", None)
            if hasattr(error, "response")
            else None
        )
        is_rate_limited = status == 429

        # Mask any credentials in error message
        from app.utils.credential_masking import mask_exception_message

        safe_error = mask_exception_message(error)

        logger.warning(
            f"NCBI request failed (attempt {attempt+1}/{max_retries}): {safe_error} "
            f"{'(rate limited)' if is_rate_limited else ''}"
        )

        if attempt < max_retries - 1:
            backoff_time = self._calculate_backoff_time(attempt, is_rate_limited)
            time.sleep(backoff_time)
            return True

        logger.error(
            f"PubMed request failed after {max_retries} attempts: {safe_error}"
        )
        return False

    def _calculate_backoff_time(self, attempt: int, is_rate_limited: bool) -> float:
        """Calculate backoff time for retries."""
        base_time = 2**attempt
        multiplier = 2.0 if is_rate_limited else 1.0
        return base_time * multiplier

    @staticmethod
    def validate_field(field: Any) -> bool:
        """Helper to check if a field is non-empty and valid."""
        return bool(field and str(field).strip())

    def fetch_paper_metadata(self, pmid: str) -> Dict[str, Any]:
        xml_data = self._make_request(
            "efetch.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"}
        )

        if not xml_data:
            logger.error(f"No data returned from PubMed for PMID {pmid}")
            return {"error": "PubMed unreachable or invalid response."}

        try:
            root = ElementTree.fromstring(xml_data)
            article = root.find(".//PubmedArticle/MedlineCitation/Article")
            if article is None:
                logger.warning(f"No article node found for PMID {pmid}")
                return {"error": "No article metadata found."}

            # _all_text, not .text/.findtext: those stop at the first inline
            # tag (<i>, <sup>, ...), which cut the abstract short in about a
            # quarter of BugSigDB papers (e.g. at an italicised species name).
            title_node = article.find("ArticleTitle")
            title = (_all_text(title_node) if title_node is not None else "") or "N/A"
            abstract = _abstract_text(article)
            journal = article.findtext("Journal/Title", default="N/A")
            authors = [
                f"{a.findtext('ForeName', default='')} {a.findtext('LastName', default='')}".strip()
                for a in article.findall(".//Author")
                if a.findtext("LastName") is not None
            ]

            metadata = {
                "pmid": pmid,
                "title": title,
                "abstract": abstract,
                "journal": journal,
                "authors": authors,
                "mesh_terms": _mesh_terms(root),
                "keywords": _keywords(root),
                "publication_types": _publication_types(article),
            }

            pub_date = article.findtext(
                "Journal/JournalIssue/PubDate/Year"
            ) or article.findtext("ArticleDate/Year")
            if pub_date:
                metadata["publication_date"] = pub_date

            return metadata

        except ElementTree.ParseError as e:
            safe_error = mask_exception_message(e)
            logger.error(f"XML parsing error for PMID {pmid}: {safe_error}")

        # fallback to esummary
        try:
            xml_sum = self._make_request(
                "esummary.fcgi", {"db": "pubmed", "id": pmid, "retmode": "xml"}
            )
            if not xml_sum:
                return {"error": "Failed to retrieve esummary fallback."}
            root = ElementTree.fromstring(xml_sum)
            doc = root.find(".//DocSum")
            if doc is None:
                return {"error": "No summary record found."}
            fields = {"pmid": pmid}
            for item in doc.findall("Item"):
                name = item.get("Name") or ""
                if name == "Title":
                    fields["title"] = item.text or ""
                elif name == "FullJournalName":
                    fields["journal"] = item.text or ""
                elif name == "PubDate":
                    fields["publication_date"] = item.text or ""
                elif name == "AuthorList":
                    fields["authors"] = [a.text for a in item.findall("Item") if a.text]
            fields.setdefault("abstract", "")
            return fields
        except (ElementTree.ParseError, AttributeError, ValueError) as e:
            safe_error = mask_exception_message(e)
            logger.error(
                f"Error parsing fallback esummary for PMID {pmid}: {safe_error}"
            )
            return {"error": "Fallback retrieval failed."}
        except Exception as e:
            # Catch-all for unexpected parsing errors
            safe_error = mask_exception_message(e)
            logger.error(
                f"Unexpected error parsing fallback esummary for PMID {pmid}: {safe_error}"
            )
            return {"error": "Fallback retrieval failed."}

    def search(self, query: str, max_results: int = 10) -> List[str]:
        xml_data = self._make_request(
            "esearch.fcgi",
            {"db": "pubmed", "term": query, "retmax": max_results, "retmode": "xml"},
        )
        if not xml_data:
            logger.warning(f"Search for '{query}' returned no results.")
            return []
        try:
            root = ElementTree.fromstring(xml_data)
            return [id_elem.text for id_elem in root.findall(".//Id")]
        except ElementTree.ParseError as e:
            safe_error = mask_exception_message(e)
            logger.error(f"Error parsing search results: {safe_error}")
            return []

    async def get_paper_metadata_async(self, pmid: str) -> Dict[str, Any]:
        return await asyncio.to_thread(self.fetch_paper_metadata, pmid)

    def get_pmc_fulltext(self, pmid: str) -> str:
        """Retrieve full text from PubMed Central if available."""
        try:
            pmc_id = self._get_pmc_id_from_pmid(pmid)
            if not pmc_id:
                logger.info(f"No PMC ID found for PMID {pmid}")
                return ""

            return self._get_pmc_fulltext_by_id(pmc_id)

        except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
            _note_fulltext_failure("network_error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Network error retrieving full text for PMID {pmid}: {safe_error}"
            )
            return ""
        except (ElementTree.ParseError, ValueError) as e:
            _note_fulltext_failure("parse_error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Parse error retrieving full text for PMID {pmid}: {safe_error}"
            )
            return ""
        except Exception as e:
            _note_fulltext_failure("error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Unexpected error retrieving full text for PMID {pmid}: {safe_error}"
            )
            return ""

    def _get_pmc_id_from_pmid(self, pmid: str) -> Optional[str]:
        """Get PMC ID from PMID using ELink."""
        try:
            xml_data = self._make_request(
                "elink.fcgi",
                {"dbfrom": "pubmed", "db": "pmc", "id": pmid, "retmode": "xml"},
            )

            if xml_data is None:
                # _make_request gave up (network error / HTTP error after retries).
                _note_fulltext_failure("network_error")
                return None
            if not xml_data:
                return None

            root = ElementTree.fromstring(xml_data)
            for linksetdb in root.findall(".//LinkSetDb"):
                db_to_elem = linksetdb.find("DbTo")
                if db_to_elem is not None and db_to_elem.text == "pmc":
                    link_name_elem = linksetdb.find("LinkName")
                    if (
                        link_name_elem is not None
                        and link_name_elem.text == "pubmed_pmc"
                    ):
                        for id_elem in linksetdb.findall(".//Id"):
                            pmc_id = id_elem.text
                            if pmc_id:
                                # Add PMC prefix if not present
                                if not pmc_id.startswith("PMC"):
                                    pmc_id = f"PMC{pmc_id}"
                                return pmc_id
            return None

        except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
            _note_fulltext_failure("network_error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Network error getting PMC ID for PMID {pmid}: {safe_error}"
            )
            return None
        except (ElementTree.ParseError, AttributeError) as e:
            _note_fulltext_failure("parse_error")
            safe_error = mask_exception_message(e)
            logger.warning(f"Parse error getting PMC ID for PMID {pmid}: {safe_error}")
            return None
        except Exception as e:
            _note_fulltext_failure("error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Unexpected error getting PMC ID for PMID {pmid}: {safe_error}"
            )
            return None

    def _get_pmc_fulltext_by_id(self, pmc_id: str) -> str:
        """Retrieve full text from PMC using PMC ID."""
        try:
            # Remove PMC prefix if present
            clean_id = pmc_id.replace("PMC", "") if pmc_id.startswith("PMC") else pmc_id

            xml_data = self._make_request(
                "efetch.fcgi", {"db": "pmc", "id": clean_id, "retmode": "xml"}
            )

            if xml_data is None:
                _note_fulltext_failure("network_error")
                return ""
            if not xml_data:
                return ""

            root = ElementTree.fromstring(xml_data)

            # Extract full text from PMC XML
            full_text_parts = []

            # Get article title
            title = root.findtext(".//article-title")
            if title:
                full_text_parts.append(f"Title: {title}")

            # Get abstract
            abstract = root.find(".//abstract")
            if abstract is not None:
                abstract_text = _all_text(abstract)
                if abstract_text:
                    full_text_parts.append(f"Abstract: {abstract_text}")

            # Get body text, one labelled block per section
            body = root.find(".//body")
            if body is not None:
                full_text_parts.extend(_body_section_blocks(body))

            return "\n\n".join(full_text_parts)

        except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
            _note_fulltext_failure("network_error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Network error retrieving PMC full text for {pmc_id}: {safe_error}"
            )
            return ""
        except (ElementTree.ParseError, AttributeError, ValueError) as e:
            _note_fulltext_failure("parse_error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Parse error retrieving PMC full text for {pmc_id}: {safe_error}"
            )
            return ""
        except Exception as e:
            _note_fulltext_failure("error")
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Unexpected error retrieving PMC full text for {pmc_id}: {safe_error}"
            )
            return ""

    async def get_pmc_fulltext_async(self, pmid: str) -> str:
        """Async wrapper for PMC full text retrieval."""
        return await asyncio.to_thread(self.get_pmc_fulltext, pmid)

    def get_full_paper_data(self, pmid: str) -> Dict[str, Any]:
        """Retrieve complete paper data including metadata and full text."""
        try:
            logger.info(f"Retrieving full paper data for PMID: {pmid}")

            # Get metadata
            metadata = self.fetch_paper_metadata(pmid)
            if "error" in metadata:
                return metadata

            # Get full text
            full_text = self.get_pmc_fulltext(pmid)

            # Combine all data
            paper_data = {
                "pmid": pmid,
                "title": metadata.get("title", ""),
                "abstract": metadata.get("abstract", ""),
                "journal": metadata.get("journal", ""),
                "authors": metadata.get("authors", []),
                "publication_date": metadata.get("publication_date", ""),
                "full_text": full_text,
                "has_full_text": bool(full_text.strip()),
                "retrieval_timestamp": time.time(),
            }

            logger.info(f"Successfully retrieved paper data for PMID: {pmid}")
            return paper_data

        except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
            safe_error = mask_exception_message(e)
            logger.error(
                f"Network error retrieving full paper data for PMID {pmid}: {safe_error}"
            )
            return {
                "pmid": pmid,
                "error": "Failed to retrieve paper data due to network error",
                "title": "",
                "abstract": "",
                "journal": "",
                "authors": [],
                "publication_date": "",
                "full_text": "",
                "has_full_text": False,
                "retrieval_timestamp": time.time(),
            }

    async def get_full_paper_data_async(self, pmid: str) -> Dict[str, Any]:
        """Async wrapper for full paper data retrieval."""
        return await asyncio.to_thread(self.get_full_paper_data, pmid)

    async def get_texts_for_analysis_async(self, pmid: str) -> Dict[str, str]:
        async def fetch_metadata():
            try:
                return await asyncio.wait_for(
                    self.get_paper_metadata_async(pmid), timeout=METADATA_FETCH_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.error(f"Timeout fetching metadata for PMID {pmid}")
                return {}
            except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
                safe_error = mask_exception_message(e)
                logger.error(
                    f"Network error fetching metadata for PMID {pmid}: {safe_error}"
                )
                return {}
            except Exception as e:
                safe_error = mask_exception_message(e)
                logger.error(
                    f"Unexpected error fetching metadata for PMID {pmid}: {safe_error}"
                )
                return {}

        fulltext_status = {"status": FULLTEXT_DISABLED, "error": ""}

        async def fetch_fulltext():
            # Collects failures get_pmc_fulltext() would otherwise swallow.
            failures: List[str] = []
            _fulltext_failures.set(failures)

            def failed(reason: str) -> str:
                fulltext_status.update(status=FULLTEXT_FAILED, error=reason)
                return ""

            try:
                text = await asyncio.wait_for(
                    self.get_pmc_fulltext_async(pmid), timeout=FULLTEXT_FETCH_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.warning(f"Timeout fetching full text for PMID {pmid}")
                return failed("timeout")
            except (requests.exceptions.RequestException, PubMedRetrieverError) as e:
                safe_error = mask_exception_message(e)
                logger.warning(
                    f"Network error fetching full text for PMID {pmid}: {safe_error}"
                )
                return failed("network_error")
            except Exception as e:
                safe_error = mask_exception_message(e)
                logger.warning(
                    f"Unexpected error fetching full text for PMID {pmid}: {safe_error}"
                )
                return failed("error")
            if failures:
                # The helpers returned "" after an error, not "not in PMC".
                failed(failures[0])
                return text or ""
            fulltext_status["status"] = (
                FULLTEXT_RETRIEVED if (text or "").strip() else FULLTEXT_NOT_AVAILABLE
            )
            return text

        if USE_FULLTEXT:
            metadata, full_text = await asyncio.gather(
                fetch_metadata(), fetch_fulltext()
            )
        else:
            metadata = await fetch_metadata()
            full_text = ""

        texts = AnalysisTexts(
            {
                "title": metadata.get("title", ""),
                "abstract": metadata.get("abstract", ""),
                "full_text": full_text or "",
                "journal": metadata.get("journal", ""),
                "authors": metadata.get("authors", []),
                "publication_date": metadata.get("publication_date", ""),
                "mesh_terms": metadata.get("mesh_terms", []),
                "keywords": metadata.get("keywords", []),
                "publication_types": metadata.get("publication_types", []),
            }
        )
        texts.full_text_status = fulltext_status["status"]
        texts.full_text_error = fulltext_status["error"]
        return texts
