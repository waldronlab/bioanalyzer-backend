"""Guards against reintroducing unsafe URL fetching in application code.

* safe_requests_get only checks addresses before connecting (requests then
  resolves the name again), so it is deprecated and must stay unused.
* Every function that hands an image to an LLM library must fetch remote
  images itself first (fetch_image_as_data_url): LiteLLM downloads image URLs
  for Gemini and Anthropic inside this process with no address checks.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCES = [
    p
    for folder in ("app", "scripts")
    for p in (ROOT / folder).rglob("*.py")
    if p.name != "url_safety.py"
]


def test_safe_requests_get_is_not_used_by_application_code():
    users = [
        str(p.relative_to(ROOT))
        for p in SOURCES
        if "safe_requests_get" in p.read_text("utf-8")
    ]
    assert users == []


def test_safe_requests_get_warns_when_called(monkeypatch):
    from app.utils import url_safety

    monkeypatch.setattr(url_safety, "assert_public_url", lambda url: None)

    class _Resp:
        status_code = 200
        headers = {}

    monkeypatch.setattr(url_safety.requests, "get", lambda *a, **k: _Resp())
    with pytest.warns(DeprecationWarning, match="DNS-rebinding"):
        url_safety.safe_requests_get("https://public.example/x", timeout=1)


def _functions_sending_images_to_an_llm():
    """(file, function, source) for every function building an image_url part."""
    found = []
    for path in SOURCES:
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                source = ast.get_source_segment(path.read_text("utf-8"), node) or ""
                if '"type": "image_url"' in source:
                    found.append((str(path.relative_to(ROOT)), node.name, source))
    return found


def test_image_llm_calls_are_known():
    found = {(f, n) for f, n, _ in _functions_sending_images_to_an_llm()}
    assert found == {
        ("app/models/llm_provider.py", "analyze_image"),
        ("app/models/unified_qa.py", "analyze_image"),
    }


@pytest.mark.parametrize(
    "path, name, source",
    _functions_sending_images_to_an_llm(),
    ids=lambda v: v if isinstance(v, str) and "/" in v else None,
)
def test_every_image_llm_call_fetches_remote_images_itself(path, name, source):
    fetch = source.find("fetch_image_as_data_url(")
    llm = source.find('"type": "image_url"')
    assert (
        0 <= fetch < llm
    ), f"{path}:{name} must fetch remote images before the LLM call"


# --------------------------------------------------------------------------- #
# The dependency-review exception for litellm rests on this
# --------------------------------------------------------------------------- #


def test_litellm_proxy_server_is_not_used():
    """.github/workflows/dependency-review.yml allows two litellm advisories
    because they only affect LiteLLM's proxy server, which this app must not
    import or run. If this fails, remove that exception and upgrade litellm."""
    import re

    pattern = re.compile(
        r"litellm\.proxy|from litellm import proxy|litellm --(port|config)"
    )
    users = [
        str(p.relative_to(ROOT))
        for p in SOURCES
        + [
            ROOT / "Dockerfile",
            ROOT / "docker-compose.yml",
            ROOT / "docker-compose.prod.yml",
        ]
        if pattern.search(p.read_text("utf-8"))
    ]
    assert users == []


def test_dependency_review_exception_is_exactly_the_two_proxy_advisories():
    import yaml

    wf = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "dependency-review.yml").read_text("utf-8")
    )
    step = [
        s
        for s in wf["jobs"]["dependency-review"]["steps"]
        if s.get("name") == "Dependency Review"
    ][0]
    allowed = {g.strip() for g in step["with"]["allow-ghsas"].split(",")}
    assert allowed == {"GHSA-g5ff-637f-6q2m", "GHSA-7hp6-4w63-5g45"}
    assert step["with"]["fail-on-severity"] == "high"
