"""Analysing a paper again returns the same result.

The LLM double gives a different answer on every call, as a hosted model may,
so any repeated call shows up as a changed result. Before: finished results
expired after 24 h, v1, v2 and every model shared one row per PMID, and v2
never read it (app/services/bugsigdb_analyzer/cache_policy.py).

Real SQLite CacheManager and real pipelines; PubMed, the LLM and ontology
services are faked.
"""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

pytest.importorskip("defusedxml")

import app.services.bugsigdb_analyzer as analyzer
from app.normalization import embedding_match, ols, ontology_cache
from app.services import bugsigdb_check
from app.services.bugsigdb_analyzer import (
    cache_policy,
    condition_disambiguation,
    simple_analysis,
)
from app.services.cache_manager import CacheManager
from app.services.data_retrieval import (
    FULLTEXT_FAILED,
    FULLTEXT_NOT_AVAILABLE,
    FULLTEXT_RETRIEVED,
    AnalysisTexts,
)
from app.utils import config, run_failures

PMID = "12345678"
CONDITIONS = ["ulcerative colitis", "Crohn's disease", "obesity", "asthma"]


class FakeQA:
    """Answers with the next condition each time; raise/garble with .reply."""

    def __init__(self, model="gemini/model-a"):
        self.llm_manager = SimpleNamespace(
            provider=SimpleNamespace(value="gemini"), model=model
        )
        self.calls = 0
        self.reply = None
        self.version = None

    async def chat(self, prompt, **_):
        self.calls += 1
        await asyncio.sleep(0)  # let a concurrent request in
        if self.reply is not None:
            return {"text": self.reply}
        condition = CONDITIONS[(self.calls - 1) % len(CONDITIONS)]
        answer = {
            "host_species_raw": "human",
            "body_site_raw": "stool",
            "condition_raw": condition,
            "conditions": [condition],
            "sequencing_type_raw": "16S",
            "sample_size_raw": 60,
        }
        return {
            "text": json.dumps(answer),
            "model": self.llm_manager.model,
            "model_version": self.version,
        }


class World:
    """The faked outside world of one test."""

    def __init__(self, cache):
        self.cache = cache
        self.qa = FakeQA()
        self.in_bugsigdb = False
        self.abstract = "Stool of 60 people was sequenced."
        self.full_text = ""
        self.status = FULLTEXT_RETRIEVED
        self.fetches = 0

    async def texts(self, pmid):
        self.fetches += 1
        texts = AnalysisTexts(
            title="T",
            abstract=self.abstract,
            full_text=self.full_text,
            publication_date="2023",
            journal="J",
            authors=["A"],
        )
        texts.full_text_status = self.status
        return texts

    def age(self, hours):
        when = (datetime.now() - timedelta(hours=hours)).isoformat()
        with sqlite3.connect(self.cache.db_path) as conn:
            for table in ("analysis_cache", "analysis_results"):
                conn.execute(f"UPDATE {table} SET timestamp = ?", (when,))

    def metadata(self):
        with sqlite3.connect(self.cache.db_path) as conn:
            [(metadata,)] = conn.execute(
                "SELECT metadata FROM analysis_results"
            ).fetchall()
        return json.loads(metadata)


@pytest.fixture
def world(tmp_path, monkeypatch):
    cache = CacheManager(str(tmp_path), str(tmp_path / "analysis_cache.db"))
    w = World(cache)
    retriever = MagicMock()
    retriever.get_texts_for_analysis_async = AsyncMock(side_effect=w.texts)
    monkeypatch.setattr(ontology_cache, "_cache_manager", cache)
    monkeypatch.setattr(analyzer, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(analyzer, "get_pubmed_retriever", lambda: retriever)
    monkeypatch.setattr(analyzer, "get_unified_qa", lambda: w.qa)
    monkeypatch.setattr(analyzer, "is_in_bugsigdb", lambda pmid: w.in_bugsigdb)
    monkeypatch.setattr(bugsigdb_check, "_bugsigdb_pmids", {1})
    monkeypatch.setenv("CONDITION_LLM_DISAMBIGUATION", "0")
    # Grounding must not reach the network or an ontology store on this machine.
    monkeypatch.setattr(
        "app.services.bugsigdb_analyzer.field_extraction.tier_for", lambda t: "review"
    )
    return w


def v1(refresh=False):
    return analyzer.analyze_paper_simple(PMID, force_refresh=refresh)


def v2(refresh=False, **kwargs):
    kwargs.setdefault("use_rag", False)
    return analyzer.analyze_paper_with_rag(PMID, force_refresh=refresh, **kwargs)


# --------------------------------------------------------------------------- #
# A finished result is reused
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("analyze", [v1, v2])
@pytest.mark.asyncio
async def test_rerun_a_year_later_is_identical_without_an_llm_call(world, analyze):
    first = await analyze()
    world.age(24 * 365)
    assert await analyze() == first
    assert world.qa.calls == 1
    assert world.fetches == 1


@pytest.mark.parametrize("analyze", [v1, v2])
@pytest.mark.asyncio
async def test_refresh_analyses_again_and_replaces_the_result(world, analyze):
    first = await analyze()
    refreshed = await analyze(refresh=True)
    assert world.qa.calls == 2
    assert refreshed["fields"]["condition"] != first["fields"]["condition"]
    assert await analyze() == refreshed


@pytest.mark.asyncio
async def test_v1_and_v2_keep_separate_results(world):
    one, two = await v1(), await v2()
    assert await v1() == one and "rag_enabled" not in one
    assert await v2() == two and "rag_enabled" in two
    await v2(refresh=True)
    assert await v1() == one


@pytest.mark.asyncio
async def test_simultaneous_requests_share_one_analysis(world):
    first, second = await asyncio.gather(v1(), v1())
    assert first == second
    assert world.qa.calls == 1


@pytest.mark.asyncio
async def test_all_fields_absent_is_a_result_too(world):
    """The model read the paper and found nothing: asking again on every
    rerun is what makes results change."""
    world.abstract = "An editorial."
    world.qa.reply = json.dumps({"host_species_raw": None, "condition_raw": None})
    first = await v1()
    world.age(48)
    assert await v1() == first
    assert world.qa.calls == 1


# --------------------------------------------------------------------------- #
# What triggers a new analysis
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_changed_model_is_analysed_again_and_changing_back_is_not(world):
    first = await v1()
    model_a, world.qa = world.qa, FakeQA("gemini/model-b")
    world.qa.calls = 1  # answers differently from model-a's first call
    other = await v1()
    assert other["model_used"] == "gemini/model-b"
    assert other["fields"]["condition"] != first["fields"]["condition"]
    world.qa = model_a
    assert await v1() == first
    assert model_a.calls == 1


@pytest.mark.asyncio
async def test_provider_switching_the_model_behind_a_name_changes_nothing(world):
    """Google answers some retired names with a newer model: recorded, but
    not a reason to redo finished papers."""
    world.qa.version = "model-a"
    first = await v1()
    assert world.metadata()["answered_by"] == "model-a"
    world.qa.version = "model-a-successor"
    assert await v1() == first
    await v1(refresh=True)
    assert world.metadata()["answered_by"] == "model-a-successor"


@pytest.mark.parametrize(
    "target, name, value",
    [
        (cache_policy, "EXTRACTION_PROMPT", "new prompt"),
        (condition_disambiguation, "DISAMBIGUATION_PROMPT", "new prompt"),
        (cache_policy, "PIPELINE_VERSION", 999),
        (config, "USE_FULLTEXT", not config.USE_FULLTEXT),
        (config, "INCLUDE_INDEX_TERMS", not config.INCLUDE_INDEX_TERMS),
        (config, "LLM_TEMPERATURE", 0.5),
    ],
)
@pytest.mark.asyncio
async def test_changed_prompt_version_or_setting_is_analysed_again(
    world, monkeypatch, target, name, value
):
    await v1()
    monkeypatch.setattr(target, name, value)
    await v1()
    assert world.qa.calls == 2


@pytest.mark.asyncio
async def test_changed_condition_vocabulary_is_analysed_again(
    world, monkeypatch, tmp_path
):
    await v1()
    path = tmp_path / "vocabulary.json"
    path.write_text('{"terms": {"EFO:1": {"label": "x"}}}')
    monkeypatch.setenv("BUGSIGDB_CONDITION_VOCAB_PATH", str(path))
    await v1()
    assert world.qa.calls == 2


@pytest.mark.asyncio
async def test_v2_results_are_per_rag_setting(world):
    keyword = {"rerank_method": "keyword"}
    first = await v2(use_rag=True, rag_config=keyword)
    await v2(use_rag=True, rag_config={"rerank_method": "llm"})
    assert world.qa.calls == 2
    assert await v2(use_rag=True, rag_config=keyword) == first


def test_fingerprint_is_the_same_in_every_process(world):
    """No hash() or object identity in it."""
    assert cache_policy.fingerprint("v1") == cache_policy.fingerprint("v1")
    world.qa.llm_manager.model = "models/model-a"
    google_sdk_name = cache_policy.fingerprint("v1")
    world.qa.llm_manager.model = "gemini/model-a"
    assert cache_policy.fingerprint("v1") == cache_policy.fingerprint("v1")
    assert google_sdk_name != ""


# --------------------------------------------------------------------------- #
# in_bugsigdb stays current
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_in_bugsigdb_is_current_on_a_stored_result(world):
    first = await v1()
    world.in_bugsigdb = True
    assert await v1() == {**first, "in_bugsigdb": True}
    assert world.qa.calls == 1


@pytest.mark.asyncio
async def test_unavailable_bugsigdb_export_does_not_turn_yes_into_no(
    world, monkeypatch
):
    world.in_bugsigdb = True
    await v1()
    world.in_bugsigdb = False
    monkeypatch.setattr(bugsigdb_check, "_bugsigdb_pmids", set())
    assert (await v1())["in_bugsigdb"] is True
    monkeypatch.setattr(bugsigdb_check, "_bugsigdb_pmids", {1})
    assert (await v1())["in_bugsigdb"] is False


def test_failed_export_reload_keeps_the_loaded_one(monkeypatch):
    monkeypatch.setattr(bugsigdb_check, "_bugsigdb_pmids", {42})
    monkeypatch.setattr(bugsigdb_check, "_cache_loaded_at", 0.0)
    monkeypatch.setattr(bugsigdb_check, "_load_from_local_file", lambda: None)
    monkeypatch.setattr(
        bugsigdb_check.requests,
        "get",
        MagicMock(side_effect=requests.ConnectionError("down")),
    )
    assert bugsigdb_check.is_in_bugsigdb(42) is True


# --------------------------------------------------------------------------- #
# Results that aren't final are retried, but don't wander
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("analyze", [v1, v2])
@pytest.mark.asyncio
async def test_retry_without_new_text_does_not_ask_the_llm_again(world, analyze):
    world.status = FULLTEXT_FAILED
    first = await analyze()
    world.age(2)
    assert await analyze() == first
    assert (world.qa.calls, world.fetches) == (1, 2)

    # The fetch works now, and says there is no full text: that settles it.
    world.status = FULLTEXT_NOT_AVAILABLE
    assert await analyze() == first
    world.age(48)
    assert await analyze() == first
    assert (world.qa.calls, world.fetches) == (1, 3)


@pytest.mark.asyncio
async def test_retry_with_the_full_text_is_a_new_analysis(world):
    world.status = FULLTEXT_FAILED
    await v1()
    world.age(2)
    world.status, world.full_text = FULLTEXT_RETRIEVED, "Methods: 60 people."
    await v1()
    assert world.qa.calls == 2


@pytest.mark.parametrize("reply", [None, '{"condition_raw": null}'])
@pytest.mark.asyncio
async def test_llm_outage_during_a_retry_returns_the_stored_result(world, reply):
    world.qa.reply = reply
    world.status = FULLTEXT_FAILED
    first = await v1()
    world.age(2)
    world.status, world.full_text = FULLTEXT_RETRIEVED, "Methods: 60 people."
    world.qa.reply = "not json"
    assert await v1() == first


@pytest.mark.asyncio
async def test_heuristic_result_is_not_kept(world):
    world.qa.reply = "not json"
    assert (await v1())["extraction_source"] == "heuristic"
    world.qa.reply = None
    assert (await v1())["extraction_source"] == "llm"


@pytest.mark.asyncio
async def test_json_without_any_field_is_retried(world):
    world.qa.reply = '{"message": "try later"}'
    await v1()
    world.qa.reply = None
    world.age(2)
    assert (await v1())["fields"]["condition"]["status"] == "PRESENT"


@pytest.mark.parametrize("analyze", [v1, v2])
@pytest.mark.asyncio
async def test_failed_ontology_lookup_is_repeated_on_the_same_llm_answer(
    world, monkeypatch, analyze
):
    """With the LLM's answer fixed, an OLS outage alone changed the result;
    stored without a time limit, the poorer one would have stayed."""
    unknown = "zorblatt syndrome"
    world.qa.reply = json.dumps({"condition_raw": unknown, "conditions": [unknown]})
    down = MagicMock(side_effect=requests.ConnectionError("down"))
    monkeypatch.setattr(ols.requests, "get", down)
    first = await analyze()
    assert first["fields"]["condition"]["ontology_id"] == ""
    assert world.metadata()["failures"] == ["ols"]

    world.age(2)
    assert await analyze() == first  # still down: same result, no LLM call

    reply = MagicMock()
    reply.json.return_value = {
        "response": {"docs": [{"label": unknown, "obo_id": "EFO:0009999"}]}
    }
    monkeypatch.setattr(ols.requests, "get", MagicMock(return_value=reply))
    final = await analyze()
    assert final["fields"]["condition"]["ontology_id"] == "EFO:0009999"
    world.age(48)
    monkeypatch.setattr(ols.requests, "get", down)
    assert await analyze() == final
    assert world.qa.calls == 1


@pytest.mark.asyncio
async def test_failed_rag_step_is_retried(world, monkeypatch):
    """The LLM then saw a poorer context, so its answer isn't kept either."""
    from app.services import advanced_rag

    world.full_text = "Methods: " + "Stool of 60 people was sequenced. " * 60
    service = MagicMock()
    service.get_contextual_context = AsyncMock(side_effect=RuntimeError("down"))
    service.get_rerank_metrics.return_value = {}
    monkeypatch.setattr(advanced_rag, "AdvancedRAGService", lambda **_: service)

    first = await v2(use_rag=True)
    assert world.metadata()["failures"] == ["rag"]
    world.age(2)
    assert await v2(use_rag=True) == first  # still down
    assert world.qa.calls == 1

    service.get_contextual_context = AsyncMock(return_value="summary")
    final = await v2(use_rag=True)
    assert world.qa.calls == 2
    world.age(48)
    assert await v2(use_rag=True) == final


def test_missing_embedding_model_is_noted(monkeypatch):
    monkeypatch.setenv("CONDITION_EMBEDDING_MATCH", "1")
    monkeypatch.setattr(embedding_match, "_get_model", lambda: None)
    failures = run_failures.start()
    assert embedding_match.nearest("some disease") == []
    assert failures == ["embedding_model"]


# --------------------------------------------------------------------------- #
# Rows from before results had a fingerprint
# --------------------------------------------------------------------------- #


def _store_old_row(world, source, **extra):
    fields = {"condition": {"status": "PRESENT", "value": "old"}}
    world.cache.store_analysis_result(
        PMID, {"pmid": PMID, "fields": fields, **extra}, {"title": "T"}, source=source
    )


@pytest.mark.asyncio
async def test_old_row_is_served_while_fresh_and_never_deleted(world):
    _store_old_row(world, "models/model-a")
    world.age(20)
    assert (await v1())["fields"]["condition"]["value"] == "old"
    assert world.qa.calls == 0

    world.age(30)
    assert (await v1())["fields"]["condition"]["value"] != "old"
    row = world.cache.get_analysis_result(PMID)
    assert row["analysis_data"]["fields"]["condition"]["value"] == "old"


@pytest.mark.parametrize(
    "source, extra",
    [("gemini/model-b", {}), ("gemini/model-a", {"rag_enabled": True})],
)
@pytest.mark.asyncio
async def test_old_row_from_another_model_or_v2_is_not_served(world, source, extra):
    _store_old_row(world, source, **extra)
    assert (await v1())["fields"]["condition"]["value"] != "old"


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("refresh", [True, False])
@pytest.mark.asyncio
async def test_v2_endpoints_pass_refresh_on(monkeypatch, refresh):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routers import bugsigdb_analysis_v2 as router

    analyze = AsyncMock(return_value=None)
    monkeypatch.setattr(router, "analyze_paper_with_rag", analyze)
    app = FastAPI()
    app.include_router(router.router)
    client = TestClient(app)
    client.get(f"/api/v2/analyze/{PMID}", params={"refresh": refresh})
    client.post("/api/v2/analyze", json={"pmid": PMID, "refresh": refresh})
    client.post("/api/v2/analyze/batch", json={"pmids": [PMID], "refresh": refresh})
    assert [c.kwargs["force_refresh"] for c in analyze.await_args_list] == [refresh] * 3
