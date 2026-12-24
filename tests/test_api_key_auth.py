"""Optional API-key auth (app/api/security.py) and the analyze-url model allowlist.

Both are off unless configured, so the first tests pin that today's open
behavior is unchanged.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.api.routers import study_analysis
from app.utils import config

# `client` fixture comes from tests/conftest.py.

PROTECTED_GET = "/api/v2/fields"  # cheap route, no external calls


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", frozenset({"key-one", "key-two"}))


# --------------------------------------------------------------------------- #
# Auth disabled (default)
# --------------------------------------------------------------------------- #


def test_auth_disabled_by_default_allows_requests_without_key(client, monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", frozenset())
    assert client.get(PROTECTED_GET).status_code == 200


# --------------------------------------------------------------------------- #
# Auth enabled
# --------------------------------------------------------------------------- #


def test_missing_key_is_rejected(client, auth_on):
    response = client.get(PROTECTED_GET)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "ApiKey"


def test_wrong_key_is_rejected(client, auth_on):
    response = client.get(PROTECTED_GET, headers={"X-API-Key": "nope"})
    assert response.status_code == 401


def test_non_ascii_key_is_rejected_not_500(client, auth_on):
    response = client.get(
        PROTECTED_GET, headers={"X-API-Key": "k\u00e9y".encode("latin-1")}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("key", ["key-one", "key-two"])
def test_any_configured_key_is_accepted(client, auth_on, key):
    assert client.get(PROTECTED_GET, headers={"X-API-Key": key}).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/analyze/12345678",
        "/api/v2/analyze/12345678",
        "/api/v1/analysis-status/some-job",
        "/api/v1/config",
    ],
)
def test_expensive_and_internal_routes_require_key(client, auth_on, path):
    assert client.get(path).status_code == 401


def test_post_routes_require_key(client, auth_on):
    assert client.post("/api/v1/qa", json={"question": "hi"}).status_code == 401
    assert (
        client.post(
            "/api/v1/analyze-url", json={"url": "https://example.org"}
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    "path", ["/", "/health", "/api/v1/", "/api/v1/health", "/api/v1/ping"]
)
def test_liveness_routes_stay_public(client, auth_on, path):
    assert client.get(path).status_code != 401


def test_cors_preflight_is_not_blocked_by_auth(client, auth_on):
    # Preflights never carry the key; CORSMiddleware answers them (200 for an
    # allowed origin, 400 otherwise) before auth runs - never 401.
    response = client.options(
        PROTECTED_GET,
        headers={
            "Origin": "https://curator.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-API-Key",
        },
    )
    assert response.status_code != 401


# --------------------------------------------------------------------------- #
# /api/v1/analyze-url model allowlist
# --------------------------------------------------------------------------- #


@pytest.fixture
def no_background_job():
    study_analysis.job_store.clear()
    with patch.object(study_analysis, "process_url_analysis", AsyncMock()) as m:
        yield m
    study_analysis.job_store.clear()


def test_model_allowlist_off_accepts_any_model(client, monkeypatch, no_background_job):
    monkeypatch.setattr(config, "URL_ANALYSIS_ALLOWED_MODELS", frozenset())
    response = client.post(
        "/api/v1/analyze-url",
        json={"url": "https://example.org", "llm_model": "openai/some-big-model"},
    )
    assert response.status_code == 200


def test_model_allowlist_rejects_unlisted_model(client, monkeypatch, no_background_job):
    monkeypatch.setattr(
        config,
        "URL_ANALYSIS_ALLOWED_MODELS",
        frozenset({"gemini/gemini-2.0-flash", "gemini/text-embedding-004"}),
    )
    response = client.post(
        "/api/v1/analyze-url",
        json={"url": "https://example.org", "llm_model": "openai/some-big-model"},
    )
    assert response.status_code == 422
    assert "llm_model" in response.json()["detail"]
    no_background_job.assert_not_called()
    assert study_analysis.job_store == {}


def test_model_allowlist_accepts_listed_defaults(
    client, monkeypatch, no_background_job
):
    monkeypatch.setattr(
        config,
        "URL_ANALYSIS_ALLOWED_MODELS",
        frozenset({"gemini/gemini-2.0-flash", "gemini/text-embedding-004"}),
    )
    response = client.post("/api/v1/analyze-url", json={"url": "https://example.org"})
    assert response.status_code == 200


# --------------------------------------------------------------------------- #
# Deployment configurations (2026-12)
# --------------------------------------------------------------------------- #
#
# Local development: no keys, nothing required -> open API, as before.
# Exposed deployment: BIOANALYZER_API_KEYS set and
# BIOANALYZER_REQUIRE_API_KEYS=true -> every non-liveness route needs a key,
# and a deployment that forgot the keys refuses to start instead of serving
# an open API.

import logging
import os
import subprocess
import sys

from app.api import security


def test_local_development_configuration_is_open(client, monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", frozenset())
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", False)
    security.check_auth_configuration()  # does not raise
    assert client.get(PROTECTED_GET).status_code == 200


def test_required_keys_without_any_configured_refuses_to_start(monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", frozenset())
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", True)
    with pytest.raises(security.AuthConfigurationError):
        security.check_auth_configuration()


def test_exposed_configuration_enforces_keys(client, monkeypatch):
    key = "k" * 32
    monkeypatch.setattr(config, "API_KEYS", frozenset({key}))
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", True)
    security.check_auth_configuration()  # keys present: starts
    assert client.get(PROTECTED_GET).status_code == 401
    assert client.get(PROTECTED_GET, headers={"X-API-Key": key}).status_code == 200
    assert client.get("/health").status_code != 401


def _hermetic_env(env_overrides):
    """The test's environment with the auth settings pinned.

    Set to empty rather than removed: the app loads a .env file at startup
    without overriding variables that are already set, so a developer's .env
    (with real keys or ENVIRONMENT=production) would otherwise leak in.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("BIOANALYZER_API")}
    env.update(
        {
            "BIOANALYZER_API_KEYS": "",
            "BIOANALYZER_API_KEY": "",
            "BIOANALYZER_REQUIRE_API_KEYS": "",
            "ENVIRONMENT": "development",
        }
    )
    env.update(env_overrides)
    return env


def _start_app(env_overrides):
    env = _hermetic_env(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", "import app.api.app"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_app_does_not_start_when_keys_required_but_missing():
    proc = _start_app({"BIOANALYZER_REQUIRE_API_KEYS": "true"})
    assert proc.returncode != 0
    assert "AuthConfigurationError" in proc.stderr
    assert "refusing to start" in proc.stderr


def test_app_starts_when_keys_required_and_present():
    proc = _start_app(
        {
            "BIOANALYZER_REQUIRE_API_KEYS": "true",
            "BIOANALYZER_API_KEYS": "a-long-enough-test-key-0123456789",
        }
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "a-long-enough-test-key-0123456789" not in proc.stderr + proc.stdout


def test_short_keys_get_a_warning_without_the_key(monkeypatch, caplog):
    monkeypatch.setattr(config, "API_KEYS", frozenset({"short-key"}))
    with caplog.at_level(logging.WARNING, logger="app.api.security"):
        security.check_auth_configuration()
    assert "shorter than" in caplog.text
    assert "short-key" not in caplog.text


def test_api_keys_never_reach_logs_or_responses(client, monkeypatch, caplog):
    good = "configured-key-abcdef0123456789"
    sent_wrong = "wrong-key-sent-by-client-987654"
    monkeypatch.setattr(config, "API_KEYS", frozenset({good}))
    with caplog.at_level(logging.DEBUG):
        ok = client.get(PROTECTED_GET, headers={"X-API-Key": good})
        bad = client.get(PROTECTED_GET, headers={"X-API-Key": sent_wrong})
    assert ok.status_code == 200 and bad.status_code == 401
    assert good not in bad.text and sent_wrong not in bad.text
    assert good not in caplog.text and sent_wrong not in caplog.text


def test_configured_secrets_are_masked_wherever_they_appear(monkeypatch):
    from app.utils.credential_masking import mask_string

    monkeypatch.setenv(
        "BIOANALYZER_API_KEYS", "first-key-0123456789,second-key-abcdefghij"
    )
    monkeypatch.setenv("NCBI_API_KEY", "ncbi0123456789abcdef")
    # No "key=" label for the pattern rules to latch onto:
    text = "upstream said: bad credential first-key-0123456789 / ncbi0123456789abcdef"
    masked = mask_string(text)
    assert "first-key-0123456789" not in masked
    assert "ncbi0123456789abcdef" not in masked
    assert masked.startswith("upstream said: bad credential ")


# --------------------------------------------------------------------------- #
# Production requires keys by default (round 3)
# --------------------------------------------------------------------------- #
#
# BIOANALYZER_REQUIRE_API_KEYS unset: required when ENVIRONMENT=production
# (docker-compose.prod.yml sets it), not required otherwise. An explicit
# true/false wins in every environment.


@pytest.mark.parametrize(
    "environment, setting, required",
    [
        ("development", None, False),
        ("staging", None, False),
        ("production", None, True),
        ("PRODUCTION", None, True),
        ("production", False, False),
        ("development", True, True),
    ],
)
def test_keys_required_by_environment(monkeypatch, environment, setting, required):
    monkeypatch.setattr(config, "ENVIRONMENT", environment)
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", setting)
    assert security.keys_required() is required


def test_production_without_keys_refuses_to_start(monkeypatch):
    monkeypatch.setattr(config, "ENVIRONMENT", "production")
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", None)
    monkeypatch.setattr(config, "API_KEYS", frozenset())
    with pytest.raises(security.AuthConfigurationError, match="BIOANALYZER_API_KEYS"):
        security.check_auth_configuration()


def test_production_opt_out_warns_loudly(monkeypatch, caplog):
    monkeypatch.setattr(config, "ENVIRONMENT", "production")
    monkeypatch.setattr(config, "REQUIRE_API_KEYS", False)
    monkeypatch.setattr(config, "API_KEYS", frozenset())
    with caplog.at_level(logging.WARNING, logger="app.api.security"):
        security.check_auth_configuration()
    assert "DISABLED in production" in caplog.text


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", None),
        ("true", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("maybe", None),
    ],
)
def test_require_api_keys_setting_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("BIOANALYZER_REQUIRE_API_KEYS", raw)
    assert config._optional_bool_env("BIOANALYZER_REQUIRE_API_KEYS") is expected


def test_production_app_does_not_start_without_keys():
    proc = _start_app({"ENVIRONMENT": "production"})
    assert proc.returncode != 0
    assert "AuthConfigurationError" in proc.stderr


def test_production_app_starts_with_keys_and_keeps_them_out_of_output():
    key = "prod-key-0123456789abcdefghij"
    proc = _start_app({"ENVIRONMENT": "production", "BIOANALYZER_API_KEYS": key})
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert key not in proc.stderr + proc.stdout


def test_production_app_starts_with_explicit_opt_out():
    proc = _start_app(
        {"ENVIRONMENT": "production", "BIOANALYZER_REQUIRE_API_KEYS": "false"}
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "DISABLED in production" in proc.stderr


def test_development_app_still_starts_without_keys():
    proc = _start_app({"ENVIRONMENT": "development"})
    assert proc.returncode == 0, proc.stderr[-2000:]


def _run_server_script(env_overrides):
    """scripts/main.py, the container's entry point (exits before serving)."""
    env = _hermetic_env(env_overrides)
    return subprocess.run(
        [sys.executable, "scripts/main.py", "--port", "0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_server_script_reports_missing_production_keys_in_one_clear_line():
    proc = _run_server_script({"ENVIRONMENT": "production"})
    assert proc.returncode == 78
    assert "ERROR: API keys are required" in proc.stderr
    assert "BIOANALYZER_REQUIRE_API_KEYS=false" in proc.stderr  # the way out
    assert "Traceback" not in proc.stderr
