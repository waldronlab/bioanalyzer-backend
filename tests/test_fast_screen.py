"""Fast abstract screening (app/services/fast_screen.py). All network and LLM
calls are faked."""

import asyncio
import csv
import io
import json
from datetime import date
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

pytest.importorskip("defusedxml")

from app.normalization.coarse_levels import CATEGORY_KEYS, REGION_KEYS
from app.services import fast_screen as fs

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    """Records requests; ``handler(endpoint, params) -> FakeResponse``."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def _do(self, method, url, params):
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append((method, endpoint, dict(params)))
        return self.handler(endpoint, dict(params))

    def get(self, url, params=None, timeout=None):
        return self._do("GET", url, params or {})

    def post(self, url, data=None, timeout=None):
        return self._do("POST", url, data or {})


@pytest.fixture(autouse=True)
def _no_rate_limit_wait(monkeypatch):
    monkeypatch.setattr(fs, "wait_for_ncbi_slot", lambda interval: None)


def _client(handler, **kwargs):
    session = FakeSession(handler)
    client = fs.EUtilsClient(
        api_key="secret-key-123", email="t@example.com", session=session, **kwargs
    )
    client._sleep = lambda s: None
    return client, session


def _esearch_json(count, ids):
    return FakeResponse(
        json.dumps({"esearchresult": {"count": str(count), "idlist": ids}})
    )


class FakeLLM:
    """LLMProviderManager double: ``answers`` is a list of response dicts (or
    a callable(prompt) -> dict)."""

    def __init__(self, answers, delay=0.0):
        self.answers = answers
        self.delay = delay
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.model = "gemini/test-model"
        self.provider = SimpleNamespace(value="gemini")

    async def chat(self, messages, json_mode=False, timeout=60.0, **kw):
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            prompt = messages[0]["content"]
            if callable(self.answers):
                return self.answers(prompt)
            return self.answers.pop(0)
        finally:
            self.in_flight -= 1


async def _no_sleep(seconds):
    return None


def _answer(payload, usage=None):
    return {
        "text": json.dumps(payload),
        "usage": usage or {"prompt_tokens": 1000, "completion_tokens": 50},
    }


GOOD_PAYLOAD = {
    "signature": {"present": True, "confidence": 0.9},
    "host_species": [{"term": "infants", "species": "Homo sapiens"}],
    "body_sites": [
        {"term": "meconium", "region": "gut"},
        {"term": "stool", "region": "gut"},
    ],
    "conditions": [
        {"term": "caesarean section", "category": "pregnancy, birth or early life"}
    ],
}

# ---------------------------------------------------------------------------
# E-utilities client
# ---------------------------------------------------------------------------


def test_client_retries_429_then_succeeds():
    responses = [FakeResponse("", 429), FakeResponse("ok")]
    client, session = _client(lambda e, p: responses.pop(0))
    assert client.request("esearch.fcgi", {"term": "x"}) == "ok"
    assert len(session.calls) == 2
    params = session.calls[0][2]
    assert params["api_key"] == "secret-key-123" and params["tool"] == "BioAnalyzer"


def test_client_error_is_masked_and_raised():
    import requests

    def boom(endpoint, params):
        raise requests.exceptions.ConnectionError(
            "failed for url ?api_key=AIzaSyD-THISISAFAKEKEY123456789012345"
        )

    client, _ = _client(boom, max_retries=2)
    with pytest.raises(fs.EUtilsError) as exc:
        client.request("efetch.fcgi", {})
    assert "AIzaSyD-THISISAFAKEKEY123456789012345" not in str(exc.value)


# ---------------------------------------------------------------------------
# Search: paging by date and seeded sampling
# ---------------------------------------------------------------------------


def _date_db(n):
    """n records, one PMID per day from 2000-01-01."""
    start = date(2000, 1, 1).toordinal()
    return [(str(1000 + i), date.fromordinal(start + i)) for i in range(n)]


def _db_handler(db):
    def handler(endpoint, params):
        assert endpoint == "esearch.fcgi"
        if "mindate" in params:
            lo = date(*map(int, params["mindate"].split("/")))
            hi = date(*map(int, params["maxdate"].split("/")))
            hits = [p for p, d in db if lo <= d <= hi]
        else:
            hits = [p for p, _ in db]
        retmax = int(params["retmax"])
        return _esearch_json(len(hits), hits[:retmax])

    return handler


def test_small_result_set_is_one_call():
    client, session = _client(_db_handler(_date_db(7)))
    pmids = fs.search_all_pmids(client, "q")
    assert pmids == [str(1000 + i) for i in range(7)]
    assert len(session.calls) == 1
    assert session.calls[0][2]["retmax"] == fs.ESEARCH_MAX_RETMAX


def test_large_result_set_is_split_by_date_until_each_part_fits(monkeypatch):
    monkeypatch.setattr(fs, "ESEARCH_MAX_RETMAX", 5)
    db = _date_db(23)
    client, session = _client(_db_handler(db))
    pmids = fs.search_all_pmids(client, "q", today=date(2001, 1, 1))
    assert pmids == sorted((p for p, _ in db), key=int)
    # Every call that asked for IDs either covered the whole (small) set or
    # a date range with at most retmax hits, so nothing was truncated.
    for _, _, params in session.calls[1:]:
        if int(params["retmax"]) > 0:
            lo = date(*map(int, params["mindate"].split("/")))
            hi = date(*map(int, params["maxdate"].split("/")))
            assert sum(lo <= d <= hi for _, d in db) <= 5


def test_esearch_error_field_raises():
    client, _ = _client(
        lambda e, p: FakeResponse(json.dumps({"esearchresult": {"ERROR": "bad"}}))
    )
    with pytest.raises(fs.EUtilsError):
        fs.esearch(client, "q")


def test_seeded_sample_is_reproducible_and_from_whole_set():
    pmids = [str(i) for i in range(1, 501)]
    a = fs.select_pmids(pmids, sample=20, seed=7)
    b = fs.select_pmids(list(reversed(pmids)), sample=20, seed=7)
    c = fs.select_pmids(pmids, sample=20, seed=8)
    assert a == b  # input order doesn't matter
    assert a != c
    assert len(a) == 20 and len(set(a)) == 20 and set(a) <= set(pmids)
    assert a == sorted(a, key=int)


def test_sample_larger_than_set_returns_all():
    assert fs.select_pmids(["3", "1", "2"], sample=10) == ["1", "2", "3"]


def test_select_dedupes_drops_non_pmids_and_max_keeps_newest():
    assert fs.select_pmids(["5", "5", "x", " 7 ", "6"]) == ["5", "7", "6"]
    assert fs.select_pmids(["5", "9", "7", "6"], max_n=2) == ["9", "7"]
    assert len(fs.select_pmids([str(i) for i in range(100)], sample=10, max_n=3)) == 3


def test_search_pmids_samples_beyond_first_page(monkeypatch):
    monkeypatch.setattr(fs, "ESEARCH_MAX_RETMAX", 5)
    db = _date_db(40)
    client, _ = _client(_db_handler(db))
    first = fs.search_pmids("q", client=client, sample=10, seed=1)
    client2, _ = _client(_db_handler(db))
    second = fs.search_pmids("q", client=client2, sample=10, seed=1)
    assert first == second
    pmids, hits = first
    assert hits == 40 and len(pmids) == 10
    first_page = {p for p, _ in db[:5]}
    assert set(pmids) - first_page


# ---------------------------------------------------------------------------
# efetch parsing
# ---------------------------------------------------------------------------

EFETCH_XML = """<?xml version="1.0"?>
<PubmedArticleSet>
<PubmedArticle><MedlineCitation>
  <PMID Version="1">111</PMID>
  <Article>
    <Journal><Title>Gut Microbes</Title>
      <JournalIssue><PubDate><MedlineDate>2019 Nov-Dec</MedlineDate></PubDate></JournalIssue>
    </Journal>
    <ArticleTitle>Meconium <i>Bacteroides</i> and delivery</ArticleTitle>
    <Abstract>
      <AbstractText Label="BACKGROUND">Why.</AbstractText>
      <AbstractText Label="RESULTS">More <i>Bacteroides</i> in group A.</AbstractText>
      <AbstractText Label="CONCLUSIONS">So.</AbstractText>
    </Abstract>
    <PublicationTypeList>
      <PublicationType UI="D016428">Journal Article</PublicationType>
      <PublicationType UI="D016454">Review</PublicationType>
    </PublicationTypeList>
  </Article>
  <MeshHeadingList>
    <MeshHeading><DescriptorName MajorTopicYN="Y">Meconium</DescriptorName></MeshHeading>
    <MeshHeading><DescriptorName MajorTopicYN="N">Humans</DescriptorName></MeshHeading>
  </MeshHeadingList>
  <KeywordList><Keyword>microbiota</Keyword></KeywordList>
</MedlineCitation></PubmedArticle>
<PubmedArticle><MedlineCitation>
  <PMID Version="1">222</PMID>
  <Article>
    <Journal><Title>J Two</Title>
      <JournalIssue><PubDate><Year>2021</Year></PubDate></JournalIssue></Journal>
    <ArticleTitle>No abstract here</ArticleTitle>
    <PublicationTypeList><PublicationType>Letter</PublicationType></PublicationTypeList>
  </Article>
</MedlineCitation></PubmedArticle>
<PubmedBookArticle><BookDocument><PMID>333</PMID></BookDocument></PubmedBookArticle>
</PubmedArticleSet>
"""


def test_parse_pubmed_records():
    recs = fs.parse_pubmed_records(EFETCH_XML)
    assert set(recs) == {"111", "222"}
    a = recs["111"]
    assert a["title"] == "Meconium Bacteroides and delivery"
    assert a["abstract"] == (
        "BACKGROUND: Why.\nRESULTS: More Bacteroides in group A.\nCONCLUSIONS: So."
    )
    assert a["year"] == "2019"
    assert a["journal"] == "Gut Microbes"
    assert a["mesh_terms"] == ["Meconium*", "Humans"]
    assert a["keywords"] == ["microbiota"]
    assert a["publication_types"] == ["Journal Article", "Review"]
    b = recs["222"]
    assert b["abstract"] == "" and b["year"] == "2021" and b["mesh_terms"] == []


def test_efetch_posts_comma_separated_ids_and_caps_batch():
    client, session = _client(lambda e, p: FakeResponse(EFETCH_XML))
    recs = fs.efetch_records(client, ["111", "222"])
    method, endpoint, params = session.calls[0]
    assert (method, endpoint) == ("POST", "efetch.fcgi")
    assert params["id"] == "111,222" and params["db"] == "pubmed"
    assert set(recs) == {"111", "222"}
    with pytest.raises(ValueError):
        fs.efetch_records(client, [str(i) for i in range(fs.EFETCH_BATCH_SIZE + 1)])


# ---------------------------------------------------------------------------
# Prompt and JSON handling
# ---------------------------------------------------------------------------


def test_prompt_lists_every_region_and_category_and_ends_with_record():
    prompt = fs.build_prompt(
        {
            "title": "T",
            "abstract": "RESULTS: x",
            "journal": "J",
            "year": "2020",
            "mesh_terms": ["Humans"],
            "keywords": ["gut"],
        }
    )
    for key in (*REGION_KEYS, *CATEGORY_KEYS):
        assert f"- {key}: " in prompt
    assert prompt.rstrip().endswith("--- RECORD END ---")
    assert "MESH TERMS:\nHumans" in prompt and "KEYWORDS:\ngut" in prompt
    assert "(no abstract in PubMed)" in fs.build_prompt({"title": "T"})


@pytest.mark.parametrize(
    "text",
    [
        '{"signature": {"present": true}}',
        '```json\n{"signature": {"present": true}}\n```',
        'Here you go:\n{"signature": {"present": true}}\nHope this helps.',
    ],
)
def test_parse_llm_json_tolerates_fences_and_trailing_text(text):
    assert fs.parse_llm_json(text) == {"signature": {"present": True}}


@pytest.mark.parametrize("text", ["", "not json", "[1, 2]", "{}", '{"a": '])
def test_parse_llm_json_rejects_non_objects(text):
    assert fs.parse_llm_json(text) is None


def test_coerce_payload_validates_regions_and_categories():
    out = fs.coerce_payload(
        {
            "signature": {"present": "true", "confidence": 1.7},
            "host_species": "mice",
            "body_sites": [
                {"term": "cecal content", "region": "GUT "},
                {"term": "liver", "region": "hepatic"},
                {"term": "vagina", "region": "ugenital"},
                "saliva",
                {"term": "  ", "region": "mouth"},
                {"term": "cecal content", "region": "gut"},
            ],
            "conditions": [
                {"term": "colitis", "category": "digestive disease"},
                {"term": "dextran sulfate sodium", "category": "chemical"},
                {"term": "null", "category": "diet"},
                {"term": "age", "category": None},
            ],
        }
    )
    assert out["signature_present"] is True
    assert out["signature_confidence"] == 1.0
    assert out["hosts"] == [{"term": "mice", "species": None}]
    # Labels the model left out or got wrong are filled from the offline
    # region/category table (liver -> other, saliva -> mouth, age -> host
    # characteristic); a term the table doesn't know stays None.
    assert out["body_sites"] == [
        {"term": "cecal content", "region": "gut"},
        {"term": "liver", "region": "other"},
        {"term": "vagina", "region": "urogenital"},
        {"term": "saliva", "region": "mouth"},
    ]
    assert out["conditions"] == [
        {"term": "colitis", "category": "digestive disease", "taxa_differ": None},
        {"term": "dextran sulfate sodium", "category": None, "taxa_differ": None},
        {"term": "age", "category": "host characteristic", "taxa_differ": None},
    ]
    assert out["invalid_labels"] == [
        "region:hepatic",
        "region:ugenital->urogenital",
        "category:chemical",
    ]


def test_coerce_payload_handles_missing_and_wrong_types():
    out = fs.coerce_payload({"signature": "no", "body_sites": {"term": "skin"}})
    assert out["signature_present"] is False
    assert out["signature_confidence"] is None
    assert out["hosts"] == [] and out["conditions"] == []
    assert out["body_sites"] == [{"term": "skin", "region": "skin"}]


@pytest.mark.parametrize(
    "raw,expected",
    [
        (True, True),
        (False, False),
        ("true", True),
        ("No", False),
        (None, None),
        ("null", None),
        ("unclear", None),
        (1, True),
        (0, False),
        (1.0, True),
        (0.0, False),
        (2, None),
        ("partly", None),
    ],
)
def test_taxa_differ_is_true_false_or_none(raw, expected):
    out = fs.coerce_payload(
        {
            "conditions": [
                {"term": "delivery mode", "category": None, "taxa_differ": raw}
            ]
        }
    )
    assert out["conditions"][0]["taxa_differ"] is expected


def test_repeated_condition_keeps_taxa_differ_true_if_any_copy_says_so():
    out = fs.coerce_payload(
        {
            "conditions": [
                {"term": "delivery mode", "taxa_differ": None},
                {"term": "Delivery mode", "taxa_differ": False},
                {"term": "delivery mode", "taxa_differ": True},
            ]
        }
    )
    assert len(out["conditions"]) == 1
    assert out["conditions"][0]["taxa_differ"] is True
    # A later null never erases an earlier explicit False.
    kept = fs.coerce_payload(
        {
            "conditions": [
                {"term": "infant sex", "taxa_differ": False},
                {"term": "infant sex", "taxa_differ": None},
            ]
        }
    )["conditions"]
    assert kept[0]["taxa_differ"] is False


def test_sample_sources_are_validated_and_synonyms_mapped():
    out = fs.coerce_payload(
        {
            "sample_sources": [
                "Human",
                "in vitro",
                "environmental",
                "martian",
                "human",
                None,
                "mice",
                "Plants",
                "in-vitro",
            ]
        }
    )
    assert out["sample_sources"] == [
        "human",
        "in_vitro",
        "environment",
        "animal",
        "plant",
    ]
    assert out["invalid_labels"] == [
        "source:environmental->environment",
        "source:martian",
        "source:mice->animal",
        "source:Plants->plant",
    ]
    assert fs.coerce_payload({})["sample_sources"] == []
    assert fs.coerce_payload({"sample_sources": "plant"})["sample_sources"] == ["plant"]


@pytest.mark.parametrize("raw", ["in vivo", "in_vivo", "planet", "fod", "plan"])
def test_sample_sources_never_guess_a_near_miss(raw):
    """Regression: fuzzy matching on six short keys mapped "in vivo" (host
    samples) to in_vitro and noise like "planet" to plant."""
    out = fs.coerce_payload({"sample_sources": [raw]})
    assert out["sample_sources"] == []
    assert out["invalid_labels"] == [f"source:{raw}"]


def test_csv_lists_a_condition_term_once():
    """The same term with two labels (model vs table) is one search tag."""
    result = {
        **fs._base_record("1", None),
        "conditions": [
            {"term": "delivery mode", "category": None, "taxa_differ": True},
            {"term": "delivery mode", "category": "other disease", "taxa_differ": True},
        ],
    }
    row = fs.csv_row(result)
    assert row["Condition tags"] == "delivery mode"
    assert row["Condition tags (taxa differ)"] == "delivery mode"


def test_prompt_lists_sample_sources_and_asks_for_factors_without_a_signature():
    prompt = fs.build_prompt({"title": "T"})
    for key in fs.SOURCE_KEYS:
        assert f"- {key}: " in prompt
    # Regression: unflagged papers came back with no condition tags (about
    # 60% of them), so they could not be found by topic, and every one got
    # confidence 0.0, so no "maybe" band could be read off.
    assert "whether or not signature.present is true" in prompt
    assert "When present is false,\n  confidence is 0.4, 0.2 or 0.0." in prompt
    assert '"taxa_differ": <true, false or null>' in prompt


def test_reviewed_table_term_overrides_the_model_label():
    """A term that is in the reviewed table gets the table's value, so a
    prediction is classified like the same curated BugSigDB term."""
    out = fs.coerce_payload(
        {
            "body_sites": [{"term": "saliva", "region": "airway"}],
            "conditions": [{"term": "asthma", "category": "other disease"}],
        }
    )
    assert out["body_sites"] == [{"term": "saliva", "region": "mouth"}]
    assert out["conditions"] == [
        {
            "term": "asthma",
            "category": "immune or allergic disease",
            "taxa_differ": None,
        }
    ]


def test_model_label_kept_for_terms_outside_the_table():
    """Keyword rules never override a valid model label; only exact table
    terms do."""
    out = fs.coerce_payload(
        {
            "body_sites": [{"term": "rectal swab of piglets", "region": "skin"}],
            "conditions": [
                {"term": "years since diagnosis", "category": "study design or method"}
            ],
        }
    )
    assert out["body_sites"] == [{"term": "rectal swab of piglets", "region": "skin"}]
    assert out["conditions"] == [
        {
            "term": "years since diagnosis",
            "category": "study design or method",
            "taxa_differ": None,
        }
    ]


def test_host_terms_pair_paper_words_with_species():
    out = fs.coerce_payload(
        {
            "host_species": [
                {"term": "C57BL/6 mice", "species": "Mus musculus"},
                {"term": "C57BL/6 mice", "species": "Mus musculus"},
                {"term": None, "species": "Homo sapiens"},
                {"term": "honey bees", "species": "null"},
                "dogs",
            ]
        }
    )
    assert out["hosts"] == [
        {"term": "C57BL/6 mice", "species": "Mus musculus"},
        {"term": "Homo sapiens", "species": "Homo sapiens"},
        {"term": "honey bees", "species": None},
        {"term": "dogs", "species": None},
    ]


def test_fast_screen_does_not_load_the_grounding_backend():
    """The fast path must not import the ontology-grounding stack (which
    opens the local ontology database at import time)."""
    import subprocess
    import sys

    code = (
        "import sys, app.services.fast_screen; "
        "print(any(m.startswith('app.normalization.grounding') "
        "or m.startswith('app.services.bugsigdb_analyzer') for m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip().splitlines()[-1] == "False"


# ---------------------------------------------------------------------------
# LLM call: retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_llm_retries_once_on_malformed_json():
    llm = FakeLLM(
        [
            {"text": "Sorry, I can't", "usage": {"prompt_tokens": 10}},
            {
                "text": '{"signature": {"present": false}}',
                "usage": {"prompt_tokens": 12},
            },
        ]
    )
    payload, usage, attempts = await fs.call_llm(llm, "p", sleep=_no_sleep)
    assert payload == {"signature": {"present": False}}
    assert attempts == 2 and usage == {"prompt_tokens": 22}


@pytest.mark.asyncio
async def test_call_llm_gives_up_after_second_malformed_answer():
    llm = FakeLLM([{"text": "nope"}, {"text": "still nope"}, {"text": "{}"}])
    with pytest.raises(fs.LLMScreenError):
        await fs.call_llm(llm, "p", sleep=_no_sleep)
    assert llm.calls == 2


@pytest.mark.asyncio
async def test_call_llm_backs_off_on_rate_limit():
    slept = []

    async def sleep(s):
        slept.append(s)

    rate_limited = {
        "text": "Error: litellm.RateLimitError: 429 RESOURCE_EXHAUSTED",
        "error": "litellm.RateLimitError: 429 RESOURCE_EXHAUSTED",
        "error_type": "RateLimitError",
    }
    llm = FakeLLM([dict(rate_limited), dict(rate_limited), _answer(GOOD_PAYLOAD)])
    payload, _, attempts = await fs.call_llm(llm, "p", sleep=sleep, backoff_base=1.0)
    assert payload["signature"]["present"] is True
    assert attempts == 3
    assert len(slept) == 2 and slept[1] > slept[0] >= 1.0


@pytest.mark.asyncio
async def test_call_llm_stops_after_rate_limit_retries():
    llm = FakeLLM(
        lambda p: {"text": "Error: 429", "error": "429", "error_type": "RateLimitError"}
    )
    with pytest.raises(fs.LLMScreenError):
        await fs.call_llm(llm, "p", sleep=_no_sleep, rate_limit_retries=2)
    assert llm.calls == 3


@pytest.mark.asyncio
async def test_call_llm_hard_error_is_not_retried():
    llm = FakeLLM(
        [
            {
                "text": "Error: bad request",
                "error": "bad request",
                "error_type": "BadRequestError",
            }
        ]
    )
    with pytest.raises(fs.LLMScreenError):
        await fs.call_llm(llm, "p", sleep=_no_sleep)
    assert llm.calls == 1


# ---------------------------------------------------------------------------
# Per-paper results and CSV
# ---------------------------------------------------------------------------


def _record(pmid="111", pub_types=("Journal Article",)):
    return {
        "pmid": pmid,
        "title": "Meconium microbiota by delivery mode",
        "abstract": "RESULTS: x",
        "year": "2020",
        "journal": "J",
        "mesh_terms": ["Humans"],
        "keywords": [],
        "publication_types": list(pub_types),
    }


@pytest.mark.asyncio
async def test_screen_record_fills_coarse_levels_tokens_and_latency():
    llm = FakeLLM(
        [
            _answer(
                GOOD_PAYLOAD,
                usage={
                    "prompt_tokens": 1500,
                    "completion_tokens": 80,
                    "reasoning_tokens": 300,
                    "total_tokens": 1880,
                },
            )
        ]
    )
    r = await fs.screen_record("111", _record(), llm, sleep=_no_sleep)
    assert r["status"] == fs.STATUS_OK and r["error"] is None
    assert r["likely_signature"] is True and r["is_review"] is False
    assert r["host_species"] == ["Homo sapiens"]
    assert r["host_species_tags"] == ["infants"]
    assert r["body_regions"] == ["gut"]
    assert r["condition_categories"] == ["pregnancy, birth or early life"]
    assert r["prompt_tokens"] == 1500 and r["reasoning_tokens"] == 300
    assert r["latency_s"] is not None and r["llm_attempts"] == 1
    assert r["llm_payload"] == GOOD_PAYLOAD
    assert r["model"] == "gemini/test-model"


@pytest.mark.asyncio
async def test_review_is_never_a_likely_signature():
    llm = FakeLLM([_answer(GOOD_PAYLOAD)])
    r = await fs.screen_record(
        "111", _record(pub_types=("Journal Article", "Review")), llm, sleep=_no_sleep
    )
    assert r["signature_present"] is True
    assert r["is_review"] is True
    assert r["likely_signature"] is False


@pytest.mark.asyncio
async def test_screen_record_error_is_recorded_and_masked():
    secret = "sk-" + "a" * 40
    llm = FakeLLM(
        [
            {
                "text": f"Error: auth {secret}",
                "error": f"auth {secret}",
                "error_type": "AuthenticationError",
            }
        ]
    )
    r = await fs.screen_record("111", _record(), llm, sleep=_no_sleep)
    assert r["status"] == fs.STATUS_ERROR
    assert secret not in r["error"]
    assert r["likely_signature"] is None


def test_csv_column_order_and_content():
    result = {
        **fs._base_record("111", _record(pub_types=("Journal Article", "Review"))),
        "signature_present": True,
        "signature_confidence": 0.9,
        "likely_signature": False,
        "host_species": ["Homo sapiens"],
        "host_species_tags": ["infants", "mothers"],
        "body_sites": [
            {"term": "meconium", "region": "gut"},
            {"term": "breast milk", "region": "breast"},
        ],
        "body_regions": ["gut", "breast"],
        "conditions": [
            {
                "term": "caesarean section",
                "category": "pregnancy, birth or early life",
                "taxa_differ": True,
            },
            {
                "term": "infant sex",
                "category": "host characteristic",
                "taxa_differ": False,
            },
            {"term": "feeding", "category": "diet", "taxa_differ": None},
        ],
        "condition_categories": ["pregnancy, birth or early life"],
        "sample_sources": ["human"],
    }
    text = fs.render_csv([result])
    rows = list(csv.reader(io.StringIO(text)))
    assert tuple(rows[0]) == fs.CSV_COLUMNS
    assert list(fs.CSV_COLUMNS) == [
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
    ]
    row = dict(zip(rows[0], rows[1]))
    assert row["PMID"] == "111"
    assert row["Publication types"] == "Journal Article; Review"
    assert row["Is review"] == "yes" and row["Likely signature"] == "no"
    assert row["Signature confidence"] == "0.9"
    assert row["Body regions"] == "gut; breast"
    assert row["Body site tags"] == "meconium; breast milk"
    # Every compared factor is searchable; the last column keeps only those
    # the record says taxa differed by.
    assert row["Condition tags"] == "caesarean section; infant sex; feeding"
    assert row["Condition tags (taxa differ)"] == "caesarean section"
    assert row["Host species tags"] == "infants; mothers"
    assert row["Sample sources"] == "human"
    # A review is never a signature in abstract, even when flagged.
    assert row["Signature in abstract"] == "no"


def test_csv_row_for_failed_paper_leaves_llm_columns_blank():
    row = fs.csv_row({**fs._base_record("9", None), "status": fs.STATUS_ERROR})
    assert row["PMID"] == "9"
    assert row["Likely signature"] == "" and row["Signature confidence"] == ""
    assert row["Signature in abstract"] == ""


# ---------------------------------------------------------------------------
# Likely signature: flagged or possible (confidence >= 0.4), not a review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "present, confidence, is_review, expected",
    [
        (True, 0.9, True, False),  # a review is never a likely signature
        (False, 0.4, True, False),
        (False, 0.4, False, True),  # possible: compared, no taxa reported
        (False, 0.2, False, False),
        (False, 0.0, False, False),
        (True, None, False, True),  # no confidence: the flag alone decides
        (False, None, False, False),
        (None, None, False, False),
        (None, 0.6, False, True),
        (False, 0.399, False, False),  # just under the boundary
        (False, "0.4", False, True),  # coerced like the payload's confidence
        (False, 0.1 + 0.3, False, True),  # 0.4000000000000001 float noise
        (False, 0.39999999, False, True),  # rounds to 0.4 like _as_confidence
    ],
)
def test_is_likely_signature_rule(present, confidence, is_review, expected):
    assert fs.is_likely_signature(present, confidence, is_review) is expected


def test_maybe_signature_threshold_is_04():
    assert fs.MAYBE_SIGNATURE_CONFIDENCE == 0.4
    assert fs.is_likely_signature(False, fs.MAYBE_SIGNATURE_CONFIDENCE, False)


def _payload(present, confidence):
    signature = {"present": present}
    if confidence is not None:
        signature["confidence"] = confidence
    return {**GOOD_PAYLOAD, "signature": signature}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "present, confidence, pub_types, likely, in_abstract",
    [
        (True, 0.9, ("Journal Article", "Review"), False, "no"),
        (False, 0.4, ("Journal Article",), True, "no"),
        (False, 0.4, ("Journal Article", "Review"), False, "no"),
        (False, 0.2, ("Journal Article",), False, "no"),
        (True, None, ("Journal Article",), True, "yes"),
        (False, None, ("Journal Article",), False, "no"),
        (True, 0.8, ("Journal Article",), True, "yes"),
    ],
)
async def test_screen_record_likely_signature_and_signature_in_abstract(
    present, confidence, pub_types, likely, in_abstract
):
    llm = FakeLLM([_answer(_payload(present, confidence))])
    r = await fs.screen_record(
        "111", _record(pub_types=pub_types), llm, sleep=_no_sleep
    )
    assert r["status"] == fs.STATUS_OK
    assert r["signature_present"] is present
    assert r["likely_signature"] is likely
    row = fs.csv_row(r)
    assert row["Likely signature"] == ("yes" if likely else "no")
    assert row["Signature in abstract"] == in_abstract


def test_csv_signature_in_abstract_is_the_last_column():
    possible = {
        **fs._base_record("1", _record("1")),
        "signature_present": False,
        "signature_confidence": 0.4,
        "likely_signature": True,
    }
    flagged = {
        **possible,
        "pmid": "2",
        "signature_present": True,
        "signature_confidence": 0.8,
    }
    failed = {**fs._base_record("3", None), "status": fs.STATUS_ERROR}
    rows = list(csv.reader(io.StringIO(fs.render_csv([possible, flagged, failed]))))
    assert rows[0][-1] == "Signature in abstract"
    assert rows[0][:-1] == list(fs.CSV_COLUMNS[:-1])
    by_pmid = {r[0]: dict(zip(rows[0], r)) for r in rows[1:]}
    assert by_pmid["1"]["Likely signature"] == "yes"
    assert by_pmid["1"]["Signature in abstract"] == "no"
    assert by_pmid["2"]["Likely signature"] == "yes"
    assert by_pmid["2"]["Signature in abstract"] == "yes"
    assert by_pmid["3"]["Likely signature"] == ""
    assert by_pmid["3"]["Signature in abstract"] == ""


# ---------------------------------------------------------------------------
# Orchestration: error isolation, concurrency, streaming output
# ---------------------------------------------------------------------------


def _efetch_handler(pmids_present, fail_batches_containing=()):
    def handler(endpoint, params):
        ids = params["id"].split(",")
        if any(p in fail_batches_containing for p in ids):
            return FakeResponse("", 500)
        arts = "".join(
            f"<PubmedArticle><MedlineCitation><PMID>{p}</PMID><Article>"
            f"<Journal><Title>J</Title></Journal><ArticleTitle>Paper {p}</ArticleTitle>"
            f"<Abstract><AbstractText>Text {p}.</AbstractText></Abstract>"
            f"</Article></MedlineCitation></PubmedArticle>"
            for p in ids
            if p in pmids_present
        )
        return FakeResponse(f"<PubmedArticleSet>{arts}</PubmedArticleSet>")

    return handler


@pytest.mark.asyncio
async def test_one_bad_paper_does_not_abort_the_run():
    pmids = ["1", "2", "3", "4"]

    def answers(prompt):
        if "Paper 2" in prompt:
            return {
                "text": "Error: boom",
                "error": "boom",
                "error_type": "BadRequestError",
            }
        return _answer(GOOD_PAYLOAD)

    client, _ = _client(_efetch_handler({"1", "2", "4"}))
    seen = []
    results = await fs.screen_pmids(
        pmids,
        client=client,
        llm=FakeLLM(answers),
        on_result=seen.append,
        sleep=_no_sleep,
    )
    assert [r["pmid"] for r in results] == pmids
    status = {r["pmid"]: r["status"] for r in results}
    assert status == {
        "1": fs.STATUS_OK,
        "2": fs.STATUS_ERROR,
        "3": fs.STATUS_NOT_FOUND,
        "4": fs.STATUS_OK,
    }
    assert len(seen) == 4


@pytest.mark.asyncio
async def test_failed_efetch_batch_marks_only_that_batch():
    client, _ = _client(
        _efetch_handler({"1", "2", "3", "4"}, fail_batches_containing={"3"}),
        max_retries=1,
    )
    results = await fs.screen_pmids(
        ["1", "2", "3", "4"],
        client=client,
        llm=FakeLLM(lambda p: _answer(GOOD_PAYLOAD)),
        batch_size=2,
        sleep=_no_sleep,
    )
    status = [r["status"] for r in results]
    assert status == [fs.STATUS_OK, fs.STATUS_OK, fs.STATUS_ERROR, fs.STATUS_ERROR]
    assert "efetch" in results[2]["error"]


@pytest.mark.asyncio
async def test_concurrency_limit_is_respected():
    pmids = [str(i) for i in range(1, 21)]
    client, _ = _client(_efetch_handler(set(pmids)))
    llm = FakeLLM(lambda p: _answer(GOOD_PAYLOAD), delay=0.01)
    results = await fs.screen_pmids(
        pmids, client=client, llm=llm, concurrency=3, sleep=_no_sleep
    )
    assert len(results) == 20 and all(r["status"] == fs.STATUS_OK for r in results)
    assert llm.max_in_flight == 3


@pytest.mark.asyncio
async def test_efetch_batches_are_at_most_200():
    pmids = [str(i) for i in range(1, 451)]
    client, session = _client(_efetch_handler(set(pmids)))
    await fs.screen_pmids(
        pmids,
        client=client,
        llm=FakeLLM(lambda p: _answer(GOOD_PAYLOAD)),
        concurrency=50,
        sleep=_no_sleep,
    )
    sizes = [len(params["id"].split(",")) for _, _, params in session.calls]
    assert sizes == [200, 200, 50]


def test_result_writer_streams_csv_and_jsonl(tmp_path):
    csv_path, jsonl_path = tmp_path / "s.csv", tmp_path / "s.jsonl"
    r1 = {**fs._base_record("1", _record("1")), "likely_signature": True}
    r2 = {**fs._base_record("2", None), "status": fs.STATUS_ERROR, "error": "x"}
    with fs.ResultWriter(str(csv_path), str(jsonl_path)) as w:
        w.write(r1)
        w.write(r2)
    rows = list(csv.DictReader(csv_path.open()))
    assert [r["PMID"] for r in rows] == ["1", "2"]
    lines = [json.loads(line) for line in jsonl_path.read_text().splitlines()]
    assert lines[1]["status"] == fs.STATUS_ERROR and lines[1]["error"] == "x"


def test_summarize_reports_medians():
    ok = {
        **fs._base_record("1", _record()),
        "latency_s": 2.0,
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "likely_signature": True,
    }
    ok2 = {**ok, "pmid": "2", "latency_s": 4.0, "prompt_tokens": 300}
    err = {**fs._base_record("3", None), "status": fs.STATUS_ERROR}
    s = fs.summarize([ok, ok2, err])
    assert s["papers"] == 3 and s["ok"] == 2 and s["errors"] == 1
    assert s["median_latency_s"] == 3.0 and s["median_prompt_tokens"] == 200
    assert s["likely_signature"] == 2


def test_summarize_counts_likely_and_strict_signatures():
    base = fs._base_record("1", _record())
    flagged = {**base, "signature_present": True, "likely_signature": True}
    possible = {
        **base,
        "pmid": "2",
        "signature_present": False,
        "signature_confidence": 0.4,
        "likely_signature": True,
    }
    unlikely = {**base, "pmid": "3", "signature_present": False}
    unlikely["likely_signature"] = False
    err = {**fs._base_record("4", None), "status": fs.STATUS_ERROR}
    s = fs.summarize([flagged, possible, unlikely, err])
    assert s["likely_signature"] == 2
    assert s["signature_in_abstract"] == 1


def test_usage_dict_reads_litellm_usage():
    from app.models.llm_provider import _usage_dict

    resp = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=1200,
            completion_tokens=90,
            total_tokens=1600,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=310),
            prompt_tokens_details={"cached_tokens": 1024},
        )
    )
    assert _usage_dict(resp) == {
        "prompt_tokens": 1200,
        "completion_tokens": 90,
        "total_tokens": 1600,
        "reasoning_tokens": 310,
        "cached_tokens": 1024,
    }
    assert _usage_dict(SimpleNamespace()) == {}


# ---------------------------------------------------------------------------
# Thinking budget, provider plumbing and CLI
# ---------------------------------------------------------------------------


class KwargsLLM(FakeLLM):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.kwargs = []

    async def chat(self, messages, json_mode=False, timeout=60.0, **kw):
        self.kwargs.append(kw)
        return await super().chat(messages, json_mode=json_mode, timeout=timeout)


@pytest.mark.asyncio
async def test_reasoning_effort_is_sent_only_when_set():
    llm = KwargsLLM(lambda p: _answer(GOOD_PAYLOAD))
    await fs.call_llm(llm, "p", sleep=_no_sleep)
    await fs.call_llm(llm, "p", reasoning_effort="disable", sleep=_no_sleep)
    assert llm.kwargs == [{}, {"reasoning_effort": "disable"}]


@pytest.mark.asyncio
async def test_provider_chat_reports_usage_and_forwards_reasoning_effort(monkeypatch):
    from unittest.mock import AsyncMock

    from app.models import llm_provider
    from app.models.llm_provider import LLMProviderManager

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12),
    )
    recorder = AsyncMock(return_value=response)
    monkeypatch.setattr(llm_provider.litellm, "acompletion", recorder)
    mgr = LLMProviderManager(provider="gemini", model="gemini-2.5-flash")

    out = await mgr.chat([{"role": "user", "content": "hi"}])
    assert out["usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "total_tokens": 12,
    }
    assert "reasoning_effort" not in recorder.call_args.kwargs

    await mgr.chat([{"role": "user", "content": "hi"}], reasoning_effort="disable")
    assert recorder.call_args.kwargs["reasoning_effort"] == "disable"


@pytest.mark.asyncio
async def test_provider_chat_error_reports_error_type(monkeypatch):
    from unittest.mock import AsyncMock

    from app.models import llm_provider
    from app.models.llm_provider import LLMProviderManager

    class RateLimitError(Exception):
        pass

    monkeypatch.setattr(
        llm_provider.litellm,
        "acompletion",
        AsyncMock(side_effect=RateLimitError("429 quota")),
    )
    mgr = LLMProviderManager(provider="gemini", model="gemini-2.5-flash")
    out = await mgr.chat([{"role": "user", "content": "hi"}])
    assert out["error_type"] == "RateLimitError"
    assert fs._classify_error(out) == "rate_limit"


def _screen_args(**overrides):
    from scripts.cli import _build_parser

    argv = ["screen"]
    for key, value in overrides.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    return _build_parser().parse_args(argv)


def test_cli_screen_parses_options():
    args = _screen_args(
        query="meconium AND microbiome",
        sample=300,
        seed=7,
        max=50,
        concurrency=4,
        reasoning_effort="disable",
        output="o.csv",
        jsonl="o.jsonl",
    )
    assert args.command == "screen"
    assert (args.query, args.sample, args.seed, args.max) == (
        "meconium AND microbiome",
        300,
        7,
        50,
    )
    assert (args.concurrency, args.reasoning_effort) == (4, "disable")
    assert (args.output, args.jsonl) == ("o.csv", "o.jsonl")
    defaults = _screen_args(pmids_file="p.txt")
    assert defaults.seed is None and defaults.concurrency is None
    # Thinking off by default: same results on the benchmark at ~1/5 the cost.
    assert defaults.reasoning_effort == "disable"
    assert _screen_args(pmids_file="p.txt", reasoning_effort="default")


def test_cli_screen_default_reasoning_means_provider_default(monkeypatch, tmp_path):
    """--reasoning-effort default sends no reasoning_effort to the provider."""
    from scripts import cli as cli_mod
    from app.services import fast_screen as fs_mod

    seen = {}

    async def fake_screen_pmids(pmids, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(
        cli_mod.BioAnalyzerCLI, "_screen_deps_available", staticmethod(lambda: True)
    )
    monkeypatch.setattr(fs_mod, "screen_pmids", fake_screen_pmids)
    pmids = tmp_path / "p.txt"
    pmids.write_text("123\n", encoding="utf-8")
    cli = cli_mod.BioAnalyzerCLI()
    for value, expected in (("default", None), ("disable", "disable")):
        seen.clear()
        args = _screen_args(
            pmids_file=str(pmids),
            reasoning_effort=value,
            output=str(tmp_path / "o.csv"),
        )
        cli.screen_papers(args)
        assert seen.get("reasoning_effort", "missing") == expected


def test_cli_screen_stdout_is_only_the_csv(monkeypatch, tmp_path, capsys):
    """Regression: without --output the CSV goes to stdout, so status lines
    must go to stderr; `screen ... > out.csv` used to mix them into the CSV."""
    from scripts import cli as cli_mod
    from app.services import fast_screen as fs_mod

    result = {**fs._base_record("123", _record()), "status": fs.STATUS_OK}

    async def fake_screen_pmids(pmids, *, on_result=None, **kw):
        on_result(result)
        return [result]

    monkeypatch.setattr(
        cli_mod.BioAnalyzerCLI, "_screen_deps_available", staticmethod(lambda: True)
    )
    monkeypatch.setattr(fs_mod, "screen_pmids", fake_screen_pmids)
    pmids = tmp_path / "p.txt"
    pmids.write_text("123\n", encoding="utf-8")
    cli = cli_mod.BioAnalyzerCLI()
    capsys.readouterr()
    assert cli.screen_papers(_screen_args(pmids_file=str(pmids))) is True
    out, err = capsys.readouterr()
    assert out == fs.render_csv([result])
    assert "screening 1" in err and "📊" in err


def test_cli_screen_requires_exactly_one_source():
    from scripts.cli import BioAnalyzerCLI

    cli = BioAnalyzerCLI()
    assert cli.screen_papers(_screen_args()) is False
    assert cli.screen_papers(_screen_args(query="q", pmids_file="p.txt")) is False


def test_cli_screen_reruns_in_docker_without_local_deps(monkeypatch, tmp_path):
    from scripts import cli as cli_mod

    cli = cli_mod.BioAnalyzerCLI()
    monkeypatch.setattr(
        cli_mod.BioAnalyzerCLI, "_screen_deps_available", staticmethod(lambda: False)
    )
    monkeypatch.setattr(cli, "check_docker", lambda: True)
    monkeypatch.setattr(cli, "check_image", lambda: True)
    monkeypatch.setattr(cli, "_collect_env_flags", lambda: ["--env-file", "/x/.env"])
    calls = []
    monkeypatch.setattr(
        cli_mod.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0),
    )
    out_csv = tmp_path / "out" / "s.csv"
    args = _screen_args(query="q", sample=5, output=str(out_csv))
    assert cli.screen_papers(args) is True
    cmd = calls[0]
    assert cmd[:3] == ["docker", "run", "--rm"]
    assert f"{out_csv.parent}:{out_csv.parent}" in cmd
    inner = cmd[cmd.index(cli.image_name) + 1 :]
    assert inner[:3] == ["python", "scripts/cli.py", "screen"]
    assert inner[inner.index("--output") + 1] == str(out_csv)
    assert inner[inner.index("--sample") + 1] == "5"
    assert "--seed" not in inner  # defaults are filled in by the inner run
    assert out_csv.parent.is_dir()
