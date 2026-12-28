"""The default Gemini models: none retired, one source, and requests built
correctly for them (checked on the HTTP body LiteLLM really sends).

Regression: the defaults still named gemini-2.0-flash and text-embedding-004
months after Google shut both down, so every call with them failed.
"""

import inspect
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.models.llm_provider import LLMProvider, LLMProviderManager
from app.utils import config
from app.utils.default_models import (
    DEFAULT_GEMINI_EMBEDDING_MODEL,
    DEFAULT_GEMINI_LITELLM_MODEL,
    DEFAULT_GEMINI_MODEL,
)

ROOT = Path(__file__).resolve().parent.parent

# Shut down, or routed to another model, per
# https://ai.google.dev/gemini-api/docs/deprecations (read 2026-12-28).
# gemini-2.5-flash is routed too, but is the chosen default all the same.
RETIRED = re.compile(
    r"gemini-1\.\d|gemini-2\.0-|gemini-2\.5-pro(?!-)"
    r"|gemini-3-pro-preview|text-embedding-004|(?<!gemini-)embedding-001"
)


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "name",
    [
        "gemini/gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-2.5-pro",
        "gemini/text-embedding-004",
    ],
)
def test_retired_pattern_matches_retired_names(name):
    assert RETIRED.search(name)


@pytest.mark.parametrize(
    "name", ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-embedding-001"]
)
def test_retired_pattern_spares_live_names(name):
    assert not RETIRED.search(name)


def test_no_retired_gemini_model_in_code_or_deployment_files():
    files = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("scripts/*.py"),
        *ROOT.glob("docker-compose*.yml"),
        *ROOT.glob(".github/workflows/*.yml"),
        ROOT / ".env.example",
    ]
    assert len(files) > 50
    found = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in files
        for number, line in enumerate(path.read_text("utf-8").splitlines(), 1)
        if RETIRED.search(line)
    ]
    assert found == []


def _default(func, parameter):
    return inspect.signature(func).parameters[parameter].default


def test_every_default_is_the_shared_constant():
    from app.models.paperqa_agent import PaperQAAgent
    from app.services.agent_orchestrator import AgentOrchestrator
    from app.services.vector_store_service import VectorStoreService

    assert DEFAULT_GEMINI_MODEL == "gemini-2.5-flash"
    llm = DEFAULT_GEMINI_LITELLM_MODEL
    embedding = DEFAULT_GEMINI_EMBEDDING_MODEL
    assert LLMProviderManager.DEFAULT_MODELS[LLMProvider.GEMINI] == llm
    assert config.URL_ANALYSIS_DEFAULT_LLM_MODEL == llm
    assert config.URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL == embedding
    assert _default(PaperQAAgent, "model") == llm
    assert _default(AgentOrchestrator, "llm_model") == llm
    assert _default(AgentOrchestrator, "embedding_model") == embedding
    assert _default(VectorStoreService, "embedding_model") == embedding


def test_cli_defaults_match_the_server_defaults():
    from scripts.cli import _build_parser

    args = _build_parser().parse_args(["analyze-url", "https://example.org"])
    assert args.llm_model == DEFAULT_GEMINI_LITELLM_MODEL
    assert args.embedding_model == DEFAULT_GEMINI_EMBEDDING_MODEL


def test_explicit_model_still_wins():
    manager = LLMProviderManager(provider="gemini", model="gemini-2.5-flash-lite")
    assert manager.model == "gemini/gemini-2.5-flash-lite"


# --------------------------------------------------------------------------- #
# Requests, captured by a fake Gemini API on localhost
# --------------------------------------------------------------------------- #


class Requests(list):
    answered_by = DEFAULT_GEMINI_MODEL


@pytest.fixture
def gemini_api(monkeypatch):
    """Requests LiteLLM sends to Gemini, as (path, JSON body). The reply names
    the model in ``requests.answered_by``."""
    litellm = pytest.importorskip("litellm")
    try:
        litellm.Message(content="x")
    except Exception as e:
        # litellm 1.97.0 on Python 3.10: no real call can succeed there.
        pytest.skip(f"this litellm cannot build a reply: {type(e).__name__}")
    requests = Requests()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            requests.append((self.path.split("?")[0], body))
            if "requests" in body:
                reply = {
                    "embeddings": [
                        {"values": [float(i), 1.0]}
                        for i in range(len(body["requests"]))
                    ]
                }
            else:
                reply = {
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": [{"text": "{}"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 1, "totalTokenCount": 1},
                    "modelVersion": requests.answered_by,
                }
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GEMINI_API_BASE", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    yield requests
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.asyncio
async def test_json_mode_and_temperature_reach_the_default_model(
    gemini_api, monkeypatch
):
    """LiteLLM is called with drop_params=True, so a parameter it thinks the
    model lacks would vanish without an error."""
    monkeypatch.setattr(config, "LLM_TEMPERATURE", 0.0)
    manager = LLMProviderManager(provider="gemini")
    reply = await manager.chat([{"role": "user", "content": "hi"}], json_mode=True)

    assert reply.get("error") is None
    [(path, body)] = gemini_api
    assert path.endswith(f"/models/{DEFAULT_GEMINI_MODEL}:generateContent")
    generation = body["generationConfig"]
    assert generation["temperature"] == 0.0
    assert generation["response_mime_type"] == "application/json"
    assert generation["seed"] == config.LLM_SEED == 0
    assert generation["thinkingConfig"] == {"thinkingBudget": 0}
    # The model's thinking counts towards an output cap, so none is sent.
    assert "max_output_tokens" not in generation


@pytest.mark.asyncio
async def test_repeatability_settings_survive_an_old_litellm_model_list(
    gemini_api, monkeypatch
):
    """Without internet access LiteLLM falls back to its bundled model list,
    which may not know the default model."""
    import litellm

    monkeypatch.delitem(litellm.model_cost, DEFAULT_GEMINI_LITELLM_MODEL, raising=False)
    await LLMProviderManager(provider="gemini").chat(
        [{"role": "user", "content": "hi"}], json_mode=True, seed=7
    )
    generation = gemini_api[0][1]["generationConfig"]
    assert generation["seed"] == 7
    assert generation["thinkingConfig"] == {"thinkingBudget": 0}
    assert generation["response_mime_type"] == "application/json"


@pytest.mark.asyncio
async def test_seed_can_be_disabled(gemini_api, monkeypatch):
    monkeypatch.setattr(config, "LLM_SEED", None)
    await LLMProviderManager(provider="gemini").chat([{"role": "user", "content": "x"}])
    assert "seed" not in gemini_api[0][1]["generationConfig"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, thinking",
    [
        ("gemini-2.5-flash", {"thinkingBudget": 0}),
        ("gemini-2.5-flash-lite", {"thinkingBudget": 0}),
        ("gemini-3.5-flash-lite", {"thinkingLevel": "minimal"}),
        ("gemini-3.8-flash", None),  # rejects "minimal"
    ],
)
async def test_thinking_setting_is_in_the_form_the_model_documents(
    gemini_api, model, thinking
):
    manager = LLMProviderManager(provider="gemini", model=model)
    await manager.chat([{"role": "user", "content": "hi"}])
    generation = gemini_api[0][1]["generationConfig"]
    assert generation["seed"] == 0
    assert generation.get("thinkingConfig") == thinking


@pytest.mark.parametrize("effort, ours", [("disable", True), ("high", False)])
def test_a_caller_can_ask_for_more_thinking(effort, ours):
    kwargs = LLMProviderManager(provider="gemini")._gemini_kwargs(0, effort)
    assert ("extra_body" in kwargs) is ours


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answered_by, warns",
    [
        (DEFAULT_GEMINI_MODEL, False),
        (f"{DEFAULT_GEMINI_MODEL}-001", False),
        ("gemini-3.5-flash-lite", True),
    ],
)
async def test_reports_the_model_that_answered(gemini_api, caplog, answered_by, warns):
    """Google reroutes retired models without an error."""
    gemini_api.answered_by = answered_by
    manager = LLMProviderManager(provider="gemini")
    with caplog.at_level("WARNING", logger="app.models.llm_provider"):
        for _ in range(2):
            reply = await manager.chat([{"role": "user", "content": "hi"}])
    assert reply["model"] == DEFAULT_GEMINI_LITELLM_MODEL
    assert reply["model_version"] == answered_by
    assert caplog.text.count(f"{answered_by} answered") == int(warns)  # once only


@pytest.mark.asyncio
async def test_default_model_accepts_images(gemini_api):
    manager = LLMProviderManager(provider="gemini")
    assert await manager.analyze_image("data:image/png;base64,AAAA", "look") == "{}"
    [(path, body)] = gemini_api
    assert path.endswith(f"/models/{DEFAULT_GEMINI_MODEL}:generateContent")
    assert "inline_data" in body["contents"][0]["parts"][1]
    assert body["generationConfig"]["seed"] == 0


@pytest.mark.asyncio
async def test_default_embedding_model_gets_one_request_per_text(gemini_api):
    """gemini-embedding-2 merges several inputs of one request into a single
    vector, so each text must be its own request in the batch."""
    from app.services.vector_store_service import VectorStoreService

    model = VectorStoreService(store_type="numpy").embedding_model
    assert await model.embed_documents(["a", "b"]) == [[0.0, 1.0], [1.0, 1.0]]
    [(path, body)] = gemini_api
    assert path.endswith("/models/gemini-embedding-2:batchEmbedContents")
    texts = [r["content"]["parts"] for r in body["requests"]]
    assert texts == [[{"text": "a"}], [{"text": "b"}]]


def test_gemini_qa_sends_json_mode_and_temperature_to_the_default_model(monkeypatch):
    genai = pytest.importorskip("google.generativeai")
    from app.models import gemini_qa

    monkeypatch.setattr(gemini_qa, "LLM_TEMPERATURE", 0.0)
    # The SDK's own request builder; nothing is sent.
    model = genai.GenerativeModel(DEFAULT_GEMINI_MODEL)
    request = model._prepare_request(
        contents="hi",
        generation_config=gemini_qa._chat_generation_config(True),
        tools=None,
        tool_config=None,
    )
    assert request.model == f"models/{DEFAULT_GEMINI_MODEL}"
    assert request.generation_config.temperature == 0.0
    assert request.generation_config.response_mime_type == "application/json"


# --------------------------------------------------------------------------- #
# The Gemini-only fallbacks keep to the configured model
# --------------------------------------------------------------------------- #


@pytest.fixture
def gemini_sdk(monkeypatch):
    genai = pytest.importorskip("google.generativeai")
    monkeypatch.setattr(genai, "configure", lambda **kwargs: None)
    monkeypatch.setattr(genai, "list_models", lambda: [])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    return genai


@pytest.mark.parametrize(
    "provider, model, expected",
    [
        ("gemini", None, DEFAULT_GEMINI_MODEL),
        ("gemini", "gemini/gemini-2.5-flash-lite", "gemini-2.5-flash-lite"),
        ("gemini", "models/gemini-2.5-flash-lite", "gemini-2.5-flash-lite"),
        ("openai", "gpt-4o", DEFAULT_GEMINI_MODEL),
    ],
)
def test_gemini_qa_uses_the_configured_model(
    gemini_sdk, monkeypatch, provider, model, expected
):
    from app.models.gemini_qa import GeminiQA

    monkeypatch.setattr(config, "LLM_PROVIDER", provider)
    monkeypatch.setattr(config, "LLM_MODEL", model)
    monkeypatch.setattr(config, "DEFAULT_MODEL", "gemini")
    assert GeminiQA(api_key="test-key").model == expected


def test_unified_qa_gives_its_model_to_the_gemini_fallback(gemini_sdk):
    from app.models.unified_qa import UnifiedQA

    qa = UnifiedQA(
        provider="gemini", model="gemini/gemini-2.5-flash-lite", use_paperqa=False
    )
    assert qa.llm_manager.model == "gemini/gemini-2.5-flash-lite"
    assert qa.qa_system.model == "gemini-2.5-flash-lite"


def test_unified_qa_never_replaces_another_provider_with_gemini(
    gemini_sdk, monkeypatch
):
    from app.models import unified_qa

    def unavailable(**kwargs):
        raise RuntimeError("no LiteLLM")

    monkeypatch.setattr(unified_qa, "LLMProviderManager", unavailable)
    qa = unified_qa.UnifiedQA(provider="openai", model="gpt-4o")
    assert qa.llm_manager is None
    assert qa.qa_system is None


@pytest.mark.asyncio
async def test_gemini_qa_reports_a_cut_off_reply_as_an_error(gemini_sdk, monkeypatch):
    """finish_reason 2 is the token limit; it was reported as a safety block,
    in words that callers took for model output."""
    from types import SimpleNamespace

    from app.models.gemini_qa import GeminiQA
    from app.utils.llm_response import is_llm_error_response

    class Model:
        def __init__(self, name):
            pass

        async def generate_content_async(self, *args, **kwargs):
            candidate = SimpleNamespace(finish_reason=2)
            return SimpleNamespace(candidates=[candidate], text='{"host')

    monkeypatch.setattr(gemini_sdk, "GenerativeModel", Model)
    reply = await GeminiQA(api_key="test-key").chat("hi", json_mode=True)
    assert "token limit" in reply["text"]
    assert is_llm_error_response(reply)
