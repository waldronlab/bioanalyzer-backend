"""Optional API-key authentication for every route.

Off unless ``BIOANALYZER_API_KEYS`` is set. When on, requests must send one of
the configured keys in the ``X-API-Key`` header, except liveness endpoints in
``PUBLIC_PATHS`` (used by Docker healthchecks and the CLI's startup probe).

Production requires keys: with ``ENVIRONMENT=production`` (set by
docker-compose.prod.yml) a missing key list is a startup error instead of an
open API. ``BIOANALYZER_REQUIRE_API_KEYS=true/false`` overrides that in any
environment (see ``check_auth_configuration``).
"""

import logging
import secrets
from typing import Optional

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader

from app.utils import config

API_KEY_HEADER = "X-API-Key"

PUBLIC_PATHS = frozenset({"/", "/health", "/api/v1/", "/api/v1/health", "/api/v1/ping"})

_api_key_header = APIKeyHeader(name=API_KEY_HEADER, auto_error=False)

logger = logging.getLogger(__name__)

# Below this, a key is guessable enough to be worth a startup warning.
MIN_RECOMMENDED_KEY_LENGTH = 20


class AuthConfigurationError(RuntimeError):
    """The server was told to require API keys but none are configured."""


def keys_required() -> bool:
    """Whether startup must fail without API keys.

    BIOANALYZER_REQUIRE_API_KEYS when set; otherwise only in production.
    """
    if config.REQUIRE_API_KEYS is not None:
        return config.REQUIRE_API_KEYS
    return str(config.ENVIRONMENT).lower() == "production"


def check_auth_configuration() -> None:
    """Startup check, run when the app is created. Never logs key values.

    Raises AuthConfigurationError when keys are required (production, or
    BIOANALYZER_REQUIRE_API_KEYS=true) and BIOANALYZER_API_KEYS is empty:
    failing to start is safer than quietly serving an open API on a
    deployment that was meant to be protected.
    """
    if not config.API_KEYS:
        if keys_required():
            raise AuthConfigurationError(
                "API keys are required here (ENVIRONMENT="
                f"{config.ENVIRONMENT}, BIOANALYZER_REQUIRE_API_KEYS="
                f"{'unset' if config.REQUIRE_API_KEYS is None else config.REQUIRE_API_KEYS}) "
                "but BIOANALYZER_API_KEYS is empty; refusing to start an "
                "unauthenticated API. Set BIOANALYZER_API_KEYS, or "
                "BIOANALYZER_REQUIRE_API_KEYS=false to run without keys"
            )
        if str(config.ENVIRONMENT).lower() == "production":
            logger.warning(
                "API key authentication DISABLED in production "
                "(BIOANALYZER_REQUIRE_API_KEYS=false): anyone who can reach "
                "this API can use it"
            )
        else:
            logger.warning(
                "API key authentication disabled: set BIOANALYZER_API_KEYS (and "
                "BIOANALYZER_REQUIRE_API_KEYS=true) before exposing this API "
                "beyond localhost"
            )
        return
    logger.info(
        "API key authentication enabled (%d key(s) configured)", len(config.API_KEYS)
    )
    short = sum(1 for key in config.API_KEYS if len(key) < MIN_RECOMMENDED_KEY_LENGTH)
    if short:
        logger.warning(
            "%d API key(s) shorter than %d characters; generate keys with e.g. "
            '`python -c "import secrets; print(secrets.token_urlsafe(32))"`',
            short,
            MIN_RECOMMENDED_KEY_LENGTH,
        )


def _is_valid_key(candidate: str) -> bool:
    # Constant-time compare, and no early exit, so response timing doesn't
    # reveal how much of a key was right or which key matched.
    candidate_bytes = candidate.encode()
    matched = False
    for key in config.API_KEYS:
        matched |= secrets.compare_digest(candidate_bytes, key.encode())
    return matched


async def require_api_key(
    request: Request, api_key: Optional[str] = Security(_api_key_header)
) -> None:
    """FastAPI dependency: 401 unless auth is off, the path is public, or the key is valid."""
    if not config.API_KEYS or request.url.path in PUBLIC_PATHS:
        return
    if api_key and _is_valid_key(api_key):
        return
    raise HTTPException(
        status_code=401,
        detail=f"Missing or invalid API key. Send it in the {API_KEY_HEADER} header.",
        headers={"WWW-Authenticate": "ApiKey"},
    )
