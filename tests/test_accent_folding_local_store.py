"""Accent folding on the local ontology store's query side.

The store's `label_normalized`/`synonym_normalized` keys were computed at seed
time with `normalize()`, which keeps letters such as "ö". A query spelled
"Sjögren syndrome" therefore never met a term stored as "Sjogren syndrome".
`LocalOntologyBackend.lookup()` and `lookup_obsolete()` now retry with the
accent-folded key when the query's own key finds nothing. Stored keys are
unchanged, so no reseed is needed. These tests use a small in-memory store,
never the real one.
"""

from __future__ import annotations

import pytest

from app.normalization import local_lookup as local_lookup_module
from app.normalization.grounding.backend import (
    SCOPE_EXACT,
    rank_candidates_explained,
)
from app.normalization.grounding.local_backend import LocalOntologyBackend
from app.normalization.local_lookup import local_lookup

_ALL = ("exact", "broad", "narrow", "related")


@pytest.fixture
def store(monkeypatch):
    backend = LocalOntologyBackend(db_path=":memory:")
    monkeypatch.setattr(local_lookup_module, "_backend", backend)
    yield backend
    backend.close()


def _curies(results):
    return [t.curie for t in results]


# --- LocalOntologyBackend.lookup ------------------------------------------


def test_accented_query_finds_unaccented_stored_label(store):
    store.upsert_term("mondo", "MONDO:0010030", "Sjogren syndrome")
    assert _curies(store.lookup("Sjögren syndrome", "mondo")) == ["MONDO:0010030"]
    assert _curies(store.lookup("sjögren's syndrome", "mondo", scopes=_ALL)) == []
    store.insert_synonym("mondo", "MONDO:0010030", "Sjogren's syndrome", "exact")
    assert _curies(store.lookup("sjögren's syndrome", "mondo", scopes=_ALL)) == [
        "MONDO:0010030"
    ]


def test_accented_query_finds_unaccented_stored_synonym(store):
    store.upsert_term("efo", "EFO:0003780", "Behcet syndrome")
    store.insert_synonym("efo", "EFO:0003780", "Behcet's disease", "exact")
    results = store.lookup("behçet's disease", "efo", scopes=_ALL)
    assert _curies(results) == ["EFO:0003780"]
    assert results[0].label == "Behcet syndrome"
    assert results[0].scope == SCOPE_EXACT


def test_exact_accented_stored_synonym_still_found_and_wins(store):
    """The query's own key is tried first. When it matches, the folded key
    is not tried, so an exact accented entry is never mixed with a
    different term that only matches without the accent."""
    store.upsert_term("mondo", "MONDO:1", "Behcet disease")
    store.upsert_term("mondo", "MONDO:2", "Behçet-like thing")
    store.insert_synonym("mondo", "MONDO:2", "Behçet disease", "exact")
    assert _curies(store.lookup("Behçet disease", "mondo")) == ["MONDO:2"]
    assert _curies(store.lookup("Behcet disease", "mondo")) == ["MONDO:1"]


def test_ascii_query_does_a_single_attempt(store):
    """ASCII text folds to itself, so a miss costs no second round of
    queries."""
    calls = []
    real_execute = store._db.execute

    def spy(sql, params=()):
        calls.append(params)
        return real_execute(sql, params)

    store._db.execute = spy
    assert store.lookup("Sjogren syndrome", "mondo", scopes=_ALL) == []
    assert len(calls) == 2  # labels + synonyms, once
    calls.clear()
    assert store.lookup("Sjögren syndrome", "mondo", scopes=_ALL) == []
    assert len(calls) == 4  # original key, then folded key
    assert calls[2][-1] == "sjogren syndrome"


def test_ascii_results_unchanged(store):
    store.upsert_term("mondo", "MONDO:0010030", "Sjögren syndrome")
    store.upsert_term("mondo", "MONDO:9", "Sjogren syndrome")
    assert _curies(store.lookup("Sjogren syndrome", "mondo")) == ["MONDO:9"]
    assert _curies(store.lookup("Sjögren syndrome", "mondo")) == ["MONDO:0010030"]


def test_obsolete_terms_stay_excluded_after_folding(store):
    store.upsert_term("mondo", "MONDO:1", "Sjogren syndrome", obsolete=True)
    assert store.lookup("Sjögren syndrome", "mondo") == []


# --- LocalOntologyBackend.lookup_obsolete ----------------------------------


def test_lookup_obsolete_folds_accents(store):
    store.upsert_term(
        "efo", "EFO:0001", "Meniere disease", obsolete=True, replaced_by="MONDO:7"
    )
    store.upsert_term("efo", "EFO:0002", "old term", obsolete=True)
    store.insert_synonym("efo", "EFO:0002", "Guillain Barre syndrome", "exact")
    assert store.lookup_obsolete("Ménière disease", "efo") == [("EFO:0001", "MONDO:7")]
    assert store.lookup_obsolete("Guillain Barré syndrome", "efo") == [("EFO:0002", "")]
    assert store.lookup_obsolete("Meniere disease", "efo") == [("EFO:0001", "MONDO:7")]


def test_lookup_obsolete_exact_accented_entry_wins(store):
    store.upsert_term("efo", "EFO:1", "Meniere disease", obsolete=True)
    store.upsert_term("efo", "EFO:2", "Ménière disease", obsolete=True)
    assert store.lookup_obsolete("Ménière disease", "efo") == [("EFO:2", "")]


# --- local_lookup -----------------------------------------------------------


def test_local_lookup_accented_equals_unaccented(store):
    store.upsert_term("mondo", "MONDO:0010030", "Sjogren syndrome")
    store.insert_synonym("mondo", "MONDO:0010030", "Sjogren's syndrome", "exact")
    for accented, plain in [
        ("Sjögren syndrome", "Sjogren syndrome"),
        ("sjögren's syndrome", "sjogren's syndrome"),
        ("primary Sjögren syndrome", "primary Sjogren syndrome"),
    ]:
        assert local_lookup(accented, ("efo", "mondo")) == local_lookup(
            plain, ("efo", "mondo")
        )
    hit = local_lookup("Sjögren syndrome", ("efo", "mondo"))
    assert hit is not None
    assert hit.label == "Sjogren syndrome"
    assert hit.ontology_id == "MONDO:0010030"
    assert hit.mapping_confidence <= 0.9


def test_local_lookup_related_scope_confidence_matches_unaccented(store):
    """Below the 0.9 cap confidence depends on string similarity to the
    label, so the accented query must score like the plain one."""
    store.upsert_term("mondo", "MONDO:1", "Behcet disease")
    store.insert_synonym("mondo", "MONDO:1", "Behcet's thing", "related")
    accented = local_lookup("Behçet's thing", ("mondo",))
    plain = local_lookup("Behcet's thing", ("mondo",))
    assert plain is not None and plain.mapping_confidence < 0.9
    assert accented == plain


def test_local_lookup_keeps_ontology_order(store):
    """Folding happens per ontology, so an accented query resolves in EFO
    exactly as the plain spelling does, even when MONDO stores the accented
    spelling."""
    store.upsert_term("efo", "EFO:0003780", "Behcet disease")
    store.upsert_term("mondo", "MONDO:0007191", "Behcet disease")
    store.insert_synonym("mondo", "MONDO:0007191", "Behçet disease", "exact")
    accented = local_lookup("Behçet disease", ("efo", "mondo"))
    assert accented == local_lookup("Behcet disease", ("efo", "mondo"))
    assert accented.ontology_id == "EFO:0003780"


def test_local_lookup_still_misses_when_nothing_matches(store):
    store.upsert_term("mondo", "MONDO:1", "Sjogren syndrome")
    assert local_lookup("Ménière disease", ("efo", "mondo")) is None


def test_local_lookup_direct_accented_match_keeps_its_score(store):
    """A query matched by its own accented key is ranked exactly as before:
    folding never changes the score of a match that needed no folding."""
    store.upsert_term("mondo", "MONDO:1", "Behcet disease")
    store.insert_synonym("mondo", "MONDO:1", "Behçet's thing", "related")
    hit = local_lookup("Behçet's thing", ("mondo",))
    expected = rank_candidates_explained(
        store.lookup("Behçet's thing", "mondo", scopes=_ALL),
        query="Behçet's thing",
        backend=store,
    )[0]
    assert hit.mapping_confidence == min(expected.confidence, 0.9)


def test_lookup_with_folding_reports_which_key_matched(store):
    store.upsert_term("mondo", "MONDO:1", "Sjogren syndrome")
    store.upsert_term("mondo", "MONDO:2", "Behçet disease")
    assert store.lookup_with_folding("Sjögren syndrome", "mondo")[1] is True
    assert store.lookup_with_folding("Behçet disease", "mondo")[1] is False
    assert store.lookup_with_folding("Sjogren syndrome", "mondo")[1] is False
    assert store.lookup_with_folding("Ménière disease", "mondo") == ([], False)
