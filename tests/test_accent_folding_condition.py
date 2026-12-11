"""Accented condition names ("Sjögren's syndrome", "Behçet's disease",
"Ménière's disease", "Guillain-Barré syndrome") ground exactly like their
unaccented spellings.

Covers the in-memory comparisons on the condition path: the BugSigDB
vocabulary key, the static dict, the exact-label override, and the queries
handed to the local store, OLS and the embedding matcher. Display text keeps
the paper's accents. Everything runs offline: the local store, OLS and the
embedding model are stubbed.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

import app.normalization.condition as condition
import app.normalization.embedding_match as embedding_match
from app.normalization import bugsigdb_vocabulary
from app.normalization.bugsigdb_vocabulary import BugSigDBVocabulary, _key
from app.normalization.grounding.local_backend import LocalOntologyBackend, normalize
from app.normalization.types import NormalizedTerm

TERMS = {
    "MONDO:0010030": {"label": "Sjogren syndrome"},
    "MONDO:0007191": {"label": "Behcet's syndrome"},
    "MONDO:0005180": {"label": "Parkinson's disease"},
    "MONDO:0004975": {"label": "Alzheimer's disease"},
}


@pytest.fixture
def offline(tmp_path, monkeypatch):
    """Small vocabulary; empty in-memory store; no OLS; no embedding model.
    Tests that need a store hit or an OLS hit install their own stub."""
    path = tmp_path / "vocab.json"
    path.write_text(json.dumps({"terms": TERMS}))
    monkeypatch.setenv("BUGSIGDB_CONDITION_VOCAB_PATH", str(path))
    bugsigdb_vocabulary._load.cache_clear()
    store = LocalOntologyBackend(db_path=":memory:")
    monkeypatch.setattr(condition, "local_lookup", lambda *a, **k: None)
    monkeypatch.setattr(condition, "ols_search", lambda *a, **k: None)
    monkeypatch.setattr(condition, "local_lookup_backend", lambda: store)
    monkeypatch.setattr(embedding_match, "nearest", lambda *a, **k: [])
    yield store
    bugsigdb_vocabulary._load.cache_clear()


def _record(monkeypatch, local=None, ols=None, embed=None):
    """Stub local_lookup / ols_search / nearest with tables keyed by the
    store's own `normalize()` (case and punctuation folded, accents kept),
    recording every query they receive. Like the real index, an accented
    query only meets an accented entry."""
    calls = []

    def fake_local(query, slugs):
        calls.append(("local", query))
        hit = (local or {}).get(normalize(query))
        return NormalizedTerm(hit[0], hit[1], "PRESENT", 0.9) if hit else None

    def fake_ols(query, ontology, prefix, mapping_confidence=0.9):
        calls.append(("ols", query))
        hit = (ols or {}).get(normalize(query))
        return (hit[0], hit[1], mapping_confidence) if hit else None

    def fake_nearest(text, k=5, vocab=None):
        calls.append(("embed", text))
        return list((embed or {}).get(normalize(text), []))

    monkeypatch.setattr(condition, "local_lookup", fake_local)
    monkeypatch.setattr(condition, "ols_search", fake_ols)
    monkeypatch.setattr(embedding_match, "nearest", fake_nearest)
    return calls


def _result(term: NormalizedTerm):
    """Everything but `.raw`, which deliberately keeps the paper's text."""
    return replace(term, raw="")


# --- vocabulary key ----------------------------------------------------------


@pytest.mark.parametrize(
    "accented,plain",
    [
        ("Sjögren's syndrome", "Sjogren's syndrome"),
        ("Sjögren syndrome", "sjogren syndrome"),
        ("Behçet's syndrome", "Behcets syndrome"),
        ("Ménière's disease", "Menieres disease"),
        ("Guillain-Barré syndrome", "guillain barre syndrome"),
        # Already-decomposed input (e + combining acute) folds the same way.
        ("Guillain-Barré syndrome", "Guillain-Barre syndrome"),
    ],
)
def test_key_folds_accents(accented, plain):
    assert _key(accented) == _key(plain)
    assert _key(accented).isascii()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Parkinson's disease", "parkinsons disease"),
        ("PARKINSON’S DISEASE", "parkinsons disease"),
        ("Type II diabetes mellitus", "type ii diabetes mellitus"),
        ("COVID-19", "covid 19"),
        ("  HIV/AIDS  ", "hiv aids"),
    ],
)
def test_key_is_unchanged_for_ascii(text, expected):
    assert _key(text) == expected


def test_vocabulary_matches_accented_text():
    vocab = BugSigDBVocabulary(TERMS)
    assert vocab.match_label("Sjögren syndrome") == (
        "Sjogren syndrome",
        "MONDO:0010030",
    )
    assert vocab.match_label("Behçet's syndrome") == (
        "Behcet's syndrome",
        "MONDO:0007191",
    )
    # Still exact equality only.
    assert vocab.match_label("primary Sjögren syndrome") is None


def test_shipped_vocabulary_matches_accented_text():
    bugsigdb_vocabulary._load.cache_clear()
    vocab = bugsigdb_vocabulary._load(str(bugsigdb_vocabulary.DEFAULT_VOCAB_PATH))
    assert vocab.match_label("Sjögren syndrome") == (
        "Sjogren syndrome",
        "MONDO:0010030",
    )
    assert vocab.match_label("Behçet's syndrome")[1] == "MONDO:0007191"


# --- normalize_condition -----------------------------------------------------


def test_exact_vocabulary_label_with_accents(offline):
    term = condition.normalize_condition("Sjögren syndrome")
    assert (term.label, term.ontology_id) == ("Sjogren syndrome", "MONDO:0010030")
    assert term.mapping_confidence < 1.0  # exact-label step: review, not auto
    assert term.raw == "Sjögren syndrome"
    assert _result(term) == _result(condition.normalize_condition("Sjogren syndrome"))


def test_static_dict_matches_accented_spelling_like_plain_spelling(offline):
    # Contrived accent, but it exercises the static-dict path: the plain
    # spelling is a clean 1.0 static match, so the accented one may be too.
    accented = condition.normalize_condition("Alzhéimer's disease")
    plain = condition.normalize_condition("Alzheimer's disease")
    assert plain.mapping_confidence == 1.0
    assert _result(accented) == _result(plain)
    assert accented.raw == "Alzhéimer's disease"


STORE = {
    # The real store holds "behcets disease" as an exact EFO synonym, but
    # "behçets disease" only as a related MONDO synonym (confidence 0.47).
    "behcets disease": ("Behcet disease", "EFO:0003780"),
    "behçets disease": ("Behcet disease", "MONDO:0007191"),
    "sjogrens syndrome": ("Sjogren syndrome", "EFO:0000699"),
}


@pytest.mark.parametrize(
    "accented,plain",
    [
        ("Behçet's disease", "Behcet's disease"),
        ("Sjögren's syndrome", "Sjogren's syndrome"),
        ("patients with Sjögren's syndrome", "patients with Sjogren's syndrome"),
    ],
)
def test_local_store_path_matches_plain_spelling(offline, monkeypatch, accented, plain):
    calls = _record(monkeypatch, local=STORE)
    expected = condition.normalize_condition(plain)
    plain_calls = list(calls)
    calls.clear()

    term = condition.normalize_condition(accented)
    assert _result(term) == _result(expected)
    assert term.ontology_id == expected.ontology_id != ""
    assert term.raw == accented.strip()
    # The same plain-spelling queries, in the same order, reach the store;
    # each step also asks the accented spelling.
    assert [c for c in calls if c[1].isascii()] == plain_calls


def test_ols_receives_folded_query(offline, monkeypatch):
    calls = _record(
        monkeypatch, ols={"menieres disease": ("Meniere disease", "MONDO:0007972")}
    )
    term = condition.normalize_condition("Ménière's disease")
    assert term.ontology_id == "MONDO:0007972"
    assert term.mapping_confidence < 1.0
    assert term.raw == "Ménière's disease"
    assert all(q.isascii() for kind, q in calls if kind == "ols")
    plain = condition.normalize_condition("Meniere's disease")
    assert _result(term) == _result(plain)


def test_british_spelling_and_accents_compose(offline, monkeypatch):
    calls = _record(monkeypatch)
    condition.normalize_condition("Sjögren's syndrome with oesophageal haemorrhage")
    accented_calls = list(calls)
    calls.clear()
    condition.normalize_condition("Sjogren's syndrome with oesophageal haemorrhage")
    # The plain-spelling queries are identical; the accented ones are extra
    # store queries (see test_accent_only_store_entry_is_still_found).
    assert [c for c in accented_calls if c[1].isascii()] == calls
    # Folding first leaves the British words for normalize_spelling to fix.
    store_queries = [q for kind, q in accented_calls if kind == "local"]
    assert store_queries[0] == "sjogren's syndrome with esophageal hemorrhage"


def test_unmatched_accented_text_is_kept_verbatim(offline, monkeypatch):
    calls = _record(monkeypatch)
    term = condition.normalize_condition("Behçet-like ūnknown condition")
    assert term.label == "Behçet-like ūnknown condition"
    assert term.ontology_id == ""
    assert term.status == "PARTIALLY_PRESENT"
    # Folded text goes to OLS and the embedding model, never to the curator.
    assert all(q.isascii() for kind, q in calls if kind != "local")


def test_embedding_query_is_folded(offline, monkeypatch):
    calls = _record(
        monkeypatch,
        embed={
            "behcet like vasculitis": [("Behcet's syndrome", "MONDO:0007191", 0.95)]
        },
    )
    monkeypatch.setattr(condition, "_is_live", lambda curie: True)
    term = condition.normalize_condition("Behçet-like vasculitis")
    assert ("embed", "Behcet-like vasculitis") in calls
    assert term.ontology_id == "MONDO:0007191"
    assert term.mapping_confidence < 1.0
    assert term.raw == "Behçet-like vasculitis"


def test_more_specific_override_compares_folded_labels(offline, monkeypatch):
    # Contrived accent on a real override: the full text is an exact EFO
    # label, so it beats the generic static "alzheimer's" key.
    _record(
        monkeypatch,
        local={
            "alzheimers disease biomarker measurement": (
                "Alzheimer's disease biomarker measurement",
                "EFO:0006514",
            )
        },
    )
    accented = condition.normalize_condition(
        "Alzhéimer's disease biomarker measurement"
    )
    plain = condition.normalize_condition("Alzheimer's disease biomarker measurement")
    assert plain.ontology_id == "EFO:0006514"
    assert _result(accented) == _result(plain)


@pytest.mark.parametrize(
    "text",
    [
        "Parkinson's disease",
        "Behcet's disease",
        "Sjogren's syndrome",
        "healthy",
        "patients with Crohn's disease",
        "Something entirely unknown",
    ],
)
def test_ascii_input_reaches_the_same_queries(offline, monkeypatch, text):
    calls = _record(monkeypatch, local=STORE)
    term = condition.normalize_condition(text)
    # ASCII queries are passed through untouched.
    assert all(q.isascii() for _, q in calls)
    if not term.ontology_id:
        assert term.label == text


# --- accent-only store entries -------------------------------------------
# The store's keys keep accents, and some terms are listed only with them.
# Both spellings are asked at each step; the stronger hit wins, and on a
# tie the plain spelling does.

CHEDIAK = ("Chédiak-Higashi disease", "MONDO:0008963")


def test_accent_only_store_entry_is_still_found(offline, monkeypatch):
    calls = _record(monkeypatch, local={normalize(CHEDIAK[0]): CHEDIAK})
    term = condition._ground_condition("Chédiak-Higashi disease")
    assert (term.label, term.ontology_id) == CHEDIAK
    local = [q for kind, q in calls if kind == "local"]
    assert local[:2] == ["chediak-higashi disease", "chédiak-higashi disease"]


def test_plain_spelling_wins_when_both_are_stored(offline, monkeypatch):
    _record(
        monkeypatch,
        local={
            normalize(CHEDIAK[0]): CHEDIAK,
            "chediak higashi disease": ("Chediak-Higashi syndrome", "MONDO:0000001"),
        },
    )
    term = condition._ground_condition("Chédiak-Higashi disease")
    assert term.ontology_id == "MONDO:0000001"


def test_full_accented_spelling_beats_a_shortened_plain_query(offline, monkeypatch):
    # "Chediak-Higashi disease cohort" shortens to "Chediak-Higashi disease"
    # and then "Chediak-Higashi"; the full accented name must come first.
    calls = _record(
        monkeypatch,
        local={
            normalize("Chédiak-Higashi disease cohort"): CHEDIAK,
            "chediak higashi disease": ("wrong, shortened", "MONDO:0000002"),
        },
    )
    term = condition._ground_condition("Chédiak-Higashi disease cohort")
    assert term.ontology_id == CHEDIAK[1]
    local = [q for kind, q in calls if kind == "local"]
    assert local == ["chediak-higashi disease cohort", "chédiak-higashi disease cohort"]


def test_ascii_text_sends_no_extra_store_queries(offline, monkeypatch):
    calls = _record(monkeypatch)
    condition._ground_condition("Chediak-Higashi disease cohort")
    local = [q for kind, q in calls if kind == "local"]
    progressive = list(condition._progressive_queries(local[0]))
    # Then `_exact_fallback`'s own lookup.
    assert local[: len(progressive)] == progressive
    assert all(q.isascii() for q in local)


def test_retired_term_tries_plain_then_accented_spelling(offline, monkeypatch):
    seen = []

    def lookup_obsolete(value, ontology):
        seen.append((ontology, value))
        if value == "chédiak-higashi disease" and ontology == "efo":
            return [("EFO:0000001", "MONDO:0007191")]
        return []

    monkeypatch.setattr(offline, "lookup_obsolete", lookup_obsolete)
    monkeypatch.setattr(offline, "is_obsolete", lambda curie, prefix: False)
    vocab = bugsigdb_vocabulary.get_vocabulary()
    assert (
        condition._retired_term_replacement("Chédiak-Higashi disease", vocab)
        == "MONDO:0007191"
    )
    assert seen == [
        ("efo", "chediak-higashi disease"),
        ("efo", "chédiak-higashi disease"),
    ]


def test_stronger_accented_match_beats_weaker_plain_match(offline, monkeypatch):
    # Real case: "Papillon Lefevre Syndrome" meets only a related synonym
    # (0.45) while the accented spelling is an exact synonym (0.9).
    def fake_local(query, slugs):
        conf = {"papillon lefèvre syndrome": 0.9, "papillon lefevre syndrome": 0.45}
        if query in conf:
            return NormalizedTerm(
                "Papillon-Lefevre disease", "MONDO:0009490", "PRESENT", conf[query]
            )
        return None

    monkeypatch.setattr(condition, "local_lookup", fake_local)
    term = condition._ground_condition("Papillon Lefèvre Syndrome")
    assert term.mapping_confidence == 0.9


def test_exact_fallback_also_asks_the_accented_spelling(offline, monkeypatch):
    # Only the "<X> measurement" fallback reaches this entry, and the store
    # lists it only with accents.
    entry = ("Möbitz index measurement", "EFO:0000003")
    calls = _record(monkeypatch, local={normalize(entry[0]): entry})
    monkeypatch.setattr(condition, "_is_live", lambda curie: True)
    term = condition._ground_condition("Möbitz index")
    assert term.ontology_id == entry[1]
    assert term.mapping_confidence < 0.9
    assert term.raw == "Möbitz index"
    local = [q for kind, q in calls if kind == "local"]
    assert local[-2:] == ["mobitz index measurement", "möbitz index measurement"]
