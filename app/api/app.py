"""FastAPI application for BioAnalyzer Package API."""

import logging
from typing import Dict

from fastapi import Depends, FastAPI

from app.api.models.api_models import HealthResponse
from app.api.routers import (
    bugsigdb_analysis_v2,
    study_analysis,
    system,
)
from app.api.middleware.rate_limit import RateLimitMiddleware
from app.api.middleware.request_id import RequestIDMiddleware
from app.api.security import check_auth_configuration, require_api_key

from app.core.lifespan import lifespan
from app.core.exceptions import register_exception_handlers

from app.utils.config import (
    API_KEYS,
    CORS_ORIGINS,
    ENABLE_RATE_LIMITING,
    RATE_LIMIT_PER_MINUTE,
    TRUSTED_PROXIES,
    ENABLE_REQUEST_ID,
    setup_logging,
)

from fastapi.middleware.cors import CORSMiddleware

setup_logging()

logger = logging.getLogger(__name__)

app = FastAPI(
    title="BioAnalyzer Package API",
    description=(
        "BioAnalyzer finds PubMed papers likely to be curatable into BugSigDB. "
        "The main tool is the `BioAnalyzer screen` command, which does not use "
        "this API. The API gives optional per-paper detail: host species, body "
        "site, condition, sequencing type and sample size. It is not a curation "
        "tool."
    ),
    version="1.0.0",
    lifespan=lifespan,
    # No-op unless BIOANALYZER_API_KEYS is set; see app/api/security.py.
    dependencies=[Depends(require_api_key)],
    contact={
        "name": "BioAnalyzer Team",
        "url": "https://github.com/your-repo/bioanalyzer-package",
    },
    license_info={
        "name": "MIT",
        "url": "https://opensource.org/licenses/MIT",
    },
    openapi_tags=[
        {
            "name": "BugSigDB Analysis",
            "description": "Optional per-paper analysis: five BugSigDB fields for one or more PMIDs.",
        },
        {
            "name": "System",
            "description": "System endpoints for health checks, configuration, and metrics.",
        },
    ],
)

# Logs whether auth is on; raises (the server doesn't start) when
# BIOANALYZER_REQUIRE_API_KEYS is set without any keys.
check_auth_configuration()

if "*" in CORS_ORIGINS and not API_KEYS:
    logger.warning(
        "CORS_ORIGINS allows any site while API key auth is off: any web page a "
        "user visits can call this API from their browser"
    )

# Register centralized exception handling
register_exception_handlers(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=[
        "X-Request-ID",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
    ],
)

if ENABLE_REQUEST_ID:
    app.add_middleware(RequestIDMiddleware)

if ENABLE_RATE_LIMITING:
    app.add_middleware(
        RateLimitMiddleware,
        requests_per_minute=RATE_LIMIT_PER_MINUTE,
        enabled=ENABLE_RATE_LIMITING,
        trusted_proxies=TRUSTED_PROXIES,
    )
    logger.info(f"Rate limiting enabled: {RATE_LIMIT_PER_MINUTE} requests/minute")


app.include_router(study_analysis.router)
app.include_router(system.router)
app.include_router(bugsigdb_analysis_v2.v1_router)
app.include_router(bugsigdb_analysis_v2.router)


@app.get("/")
async def root() -> Dict[str, str]:
    """API root endpoint."""
    return {
        "message": "BioAnalyzer Package API",
        "version": "1.0.0",
        "description": "Optional per-paper analysis of candidate papers for BugSigDB",
        "documentation": "/docs",
        "health_check": "/health",
        "metrics": "/metrics",
    }


@app.get("/health")
async def health_check() -> HealthResponse:
    """Health check endpoint."""
    from app.api.routers.system import health_check as system_health_check

    return await system_health_check()


if __name__ == "__main__":
    import uvicorn

    # Binding to 0.0.0.0 is required for containerized deployment
    uvicorn.run(app, host="0.0.0.0", port=8000)  # nosec B104
