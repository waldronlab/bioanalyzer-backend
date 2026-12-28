import os
from pathlib import Path
import logging
from typing import List, Optional
from .credential_masking import mask_exception_message, mask_string
from .default_models import (
    DEFAULT_GEMINI_EMBEDDING_MODEL,
    DEFAULT_GEMINI_LITELLM_MODEL,
)
from app.core.settings import get_settings

try:
    from dotenv import load_dotenv  # type: ignore
except ImportError:

    def load_dotenv(*args: object, **kwargs: object) -> None:  # type: ignore[no-redef]
        """Fallback when python-dotenv is not installed."""
        logger = logging.getLogger(__name__)
        logger.warning(
            "python-dotenv not installed; .env files will not be auto-loaded. "
            "Install it with 'pip install python-dotenv' for local development."
        )


possible_env_paths = [
    Path(__file__).parents[1] / ".env",  # Original location
    Path("/app/.env"),  # Docker container location
    Path(".env"),  # Current directory
    Path(__file__).parents[2] / ".env",  # Project root
]

env_loaded = False
for env_path in possible_env_paths:
    if env_path.exists():
        load_dotenv(dotenv_path=env_path)
        env_loaded = True
        break

if not env_loaded:
    load_dotenv()

NCBI_API_KEY = os.getenv("NCBI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
EMAIL = os.getenv("EMAIL", "")

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "").lower() or None
LLM_MODEL = os.getenv("LLM_MODEL", "") or None

DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "gemini")
AVAILABLE_MODELS: List[str] = []

if GEMINI_API_KEY:
    AVAILABLE_MODELS.append("gemini")
if OPENAI_API_KEY:
    AVAILABLE_MODELS.append("openai")
if ANTHROPIC_API_KEY:
    AVAILABLE_MODELS.append("anthropic")
if os.getenv("OLLAMA_BASE_URL") or os.getenv("OLLAMA_HOST"):
    AVAILABLE_MODELS.append("ollama")


def validate_env_vars() -> bool:
    """Validate that required environment variables are set."""
    missing_vars: List[str] = []

    if not NCBI_API_KEY:
        missing_vars.append("NCBI_API_KEY")
    if not EMAIL:
        missing_vars.append("EMAIL")
    if not GEMINI_API_KEY:
        missing_vars.append("GEMINI_API_KEY")

    # At least one LLM provider must be available
    if not AVAILABLE_MODELS:
        missing_vars.append("GEMINI_API_KEY")

    if missing_vars:
        # This runs at import time, before this module's own `logger` (set up
        # further down via setup_logging()) exists - use the stdlib logger
        # directly rather than depending on that module-level assignment order.
        logging.getLogger(__name__).warning(
            "Missing environment variables: %s. Set them in your .env file or "
            "environment.",
            ", ".join(missing_vars),
        )

    return len(missing_vars) == 0


# Validate on import
validate_env_vars()


# Performance Configuration - balanced timeouts for reliability
#
# The two LLM timeouts nest: GEMINI_TIMEOUT bounds a single provider call
# (inside LLMProviderManager.chat / GeminiQA), ANALYSIS_TIMEOUT bounds the
# whole extraction attempt that wraps it (field prompt + provider fallbacks).
# The inner one must therefore be <= the outer one, or the outer deadline
# fires first and the analysis aborts instead of degrading gracefully; see
# _enforce_timeout_nesting() at the bottom of this module.
API_TIMEOUT = int(os.getenv("API_TIMEOUT", "30"))  # seconds - NCBI API timeout
ANALYSIS_TIMEOUT = int(
    os.getenv("ANALYSIS_TIMEOUT", "90")
)  # seconds - total analysis timeout (one extraction attempt)
GEMINI_TIMEOUT = int(
    os.getenv("GEMINI_TIMEOUT", "60")
)  # seconds - single LLM provider call timeout
FRONTEND_TIMEOUT = int(
    os.getenv("FRONTEND_TIMEOUT", "60")
)  # seconds - API client timeout


def _parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            "Invalid %s=%r; using default %s", name, raw, default
        )
        return default


def _parse_optional_int_env(name: str, default: Optional[int]) -> Optional[int]:
    """Int env var; empty/unset -> default, "none"/"off" -> None (disabled)."""
    raw = os.getenv(name, "")
    if raw is None or not str(raw).strip():
        return default
    if str(raw).strip().lower() in ("none", "null", "off", "disabled"):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            "Invalid %s=%r; using default %s", name, raw, default
        )
        return default


# LLM sampling configuration. Extraction is a classification task, so it
# runs greedy (temperature 0.0) by default: at the old 0.7 default, 33/100
# Condition answers changed between two otherwise identical benchmark runs.
# Gemini 3.5 and newer (which also answer for the default gemini-2.5-flash)
# silently ignore the temperature; there only LLM_SEED can limit changes.
# LLM_SEED is sent to providers that accept a seed (Gemini, OpenAI, Ollama,
# llamafile); Anthropic has none. LLM_SEED=none disables it.
LLM_TEMPERATURE = _parse_float_env("LLM_TEMPERATURE", 0.0)
LLM_SEED: Optional[int] = _parse_optional_int_env("LLM_SEED", 0)

# RAG Configuration - Advanced RAG with Contextual Summarization
RAG_SUMMARY_PROVIDER = (
    os.getenv("RAG_SUMMARY_PROVIDER", "").lower() or None
)  # Provider for summarization LLM
RAG_SUMMARY_MODEL = (
    os.getenv("RAG_SUMMARY_MODEL", "") or None
)  # Model for summarization (can be cheaper/faster)
RAG_SUMMARY_LENGTH = os.getenv(
    "RAG_SUMMARY_LENGTH", "medium"
)  # "short", "medium", "long"
RAG_SUMMARY_QUALITY = os.getenv(
    "RAG_SUMMARY_QUALITY", "balanced"
)  # "fast", "balanced", "high"
RAG_RERANK_METHOD = os.getenv(
    "RAG_RERANK_METHOD", "hybrid"
)  # "keyword", "llm", "hybrid"
RAG_USE_SUMMARY_CACHE = os.getenv("RAG_USE_SUMMARY_CACHE", "true").lower() in (
    "true",
    "1",
    "yes",
)
RAG_MAX_SUMMARY_KEY_POINTS = int(os.getenv("RAG_MAX_SUMMARY_KEY_POINTS", "5"))
RAG_TOP_K_CHUNKS = int(
    os.getenv("RAG_TOP_K_CHUNKS", "10")
)  # Number of top chunks to use after re-ranking

# Cache Configuration
CACHE_VALIDITY_HOURS = int(os.getenv("CACHE_VALIDITY_HOURS", "24"))
# How long a cached analysis is reused when it was produced from the abstract
# only because the PMC full-text fetch failed (timeout, network or parse
# error). Shorter than CACHE_VALIDITY_HOURS so the paper is re-analysed from
# its full text soon after PMC recovers. Results from papers that simply
# aren't in PMC, or with USE_FULLTEXT off, are complete and use the normal TTL.
INCOMPLETE_CACHE_VALIDITY_HOURS = float(
    os.getenv("INCOMPLETE_CACHE_VALIDITY_HOURS", "1")
)
MAX_CACHE_SIZE = int(os.getenv("MAX_CACHE_SIZE", "1000"))  # number of entries

# Rate Limiting
NCBI_RATE_LIMIT_DELAY = float(os.getenv("NCBI_RATE_LIMIT_DELAY", "0.34"))  # seconds
MAX_CONCURRENT_REQUESTS = int(os.getenv("MAX_CONCURRENT_REQUESTS", "3"))

# Retrieval configuration
USE_FULLTEXT = os.getenv("USE_FULLTEXT", "0").lower() in ("1", "true", "yes")
# Append the PubMed record's MeSH headings and author keywords to the text
# the extraction prompt sees. They come with the same efetch call as the
# abstract, so they cost no extra NCBI request.
INCLUDE_INDEX_TERMS = os.getenv("INCLUDE_INDEX_TERMS", "1").lower() in (
    "1",
    "true",
    "yes",
)

# Production Configuration
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()
# Browser origins allowed to call the API cross-origin (comma-separated).
# Empty (default) = same-origin only; "*" = any site. Server-side clients
# (CLI, scripts, Streamlit, Shiny) aren't affected by CORS either way.
CORS_ORIGINS = [
    o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
]
ENABLE_RATE_LIMITING = os.getenv("ENABLE_RATE_LIMITING", "true").lower() in (
    "true",
    "1",
    "yes",
)
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "60"))
# Peers (comma-separated IPs/CIDRs) whose X-Forwarded-For / X-Real-IP headers
# the rate limiter believes. Unset/empty = none (headers ignored; the TCP peer
# is the client); "*" = any peer, which lets clients spoof their IP.
TRUSTED_PROXIES = os.getenv("TRUSTED_PROXIES")
ENABLE_REQUEST_ID = os.getenv("ENABLE_REQUEST_ID", "true").lower() in (
    "true",
    "1",
    "yes",
)


def _csv_env(name: str) -> frozenset:
    """Comma-separated env var -> set of non-empty, stripped values."""
    return frozenset(v.strip() for v in os.getenv(name, "").split(",") if v.strip())


def _bool_env(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("true", "1", "yes")


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    """Integer env var; unparsable or below *minimum* falls back to *default*."""
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        logging.getLogger(__name__).warning(
            "Ignoring non-integer %s=%r; using %d", name, raw, default
        )
        return default
    if value < minimum:
        logging.getLogger(__name__).warning(
            "Ignoring %s=%d (minimum %d); using %d", name, value, minimum, default
        )
        return default
    return value


# API keys accepted in the X-API-Key header. Empty (the default) leaves the
# API open, as it has always been; set it before exposing the API publicly.
API_KEYS = _csv_env("BIOANALYZER_API_KEYS")


def _optional_bool_env(name: str) -> Optional[bool]:
    """True/False when set to a recognised value, None when unset or empty."""
    raw = os.getenv(name, "").strip().lower()
    if raw in ("true", "1", "yes"):
        return True
    if raw in ("false", "0", "no"):
        return False
    if raw:
        logging.getLogger(__name__).warning(
            "Ignoring unrecognised %s=%r (use true or false)", name, raw
        )
    return None


# Refuse to start without BIOANALYZER_API_KEYS. Unset = required only when
# ENVIRONMENT=production (as docker-compose.prod.yml sets), so production
# fails closed while local development stays keyless; true/false overrides
# that either way (see app/api/security.py and docs/SETUP_GUIDE.md).
REQUIRE_API_KEYS = _optional_bool_env("BIOANALYZER_REQUIRE_API_KEYS")

# Models a caller may pick for /api/v1/analyze-url. Unset or empty = only the
# endpoint's own defaults (also used by AnalyzeURLRequest in
# app/api/routers/study_analysis.py); "*" = any model LiteLLM can reach with
# this server's keys. Internally an empty set means "any".
URL_ANALYSIS_DEFAULT_LLM_MODEL = DEFAULT_GEMINI_LITELLM_MODEL
URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL = DEFAULT_GEMINI_EMBEDDING_MODEL


def _url_analysis_allowed_models() -> frozenset:
    configured = _csv_env("URL_ANALYSIS_ALLOWED_MODELS")
    if "*" in configured:
        return frozenset()
    return configured or frozenset(
        {URL_ANALYSIS_DEFAULT_LLM_MODEL, URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL}
    )


URL_ANALYSIS_ALLOWED_MODELS = _url_analysis_allowed_models()

# /api/v1/analyze-url resource limits (see .env.example for the reasoning).
# Jobs queued or running at once; further requests get 429 until one ends.
URL_ANALYSIS_MAX_CONCURRENT_JOBS = _int_env("URL_ANALYSIS_MAX_CONCURRENT_JOBS", 2)
# Whole-job wall-clock limit (scrape + images + LLM extraction).
URL_ANALYSIS_JOB_TIMEOUT_SECONDS = _int_env("URL_ANALYSIS_JOB_TIMEOUT_SECONDS", 900)
# Per HTTP request made while scraping (page, each file, each image).
URL_ANALYSIS_REQUEST_TIMEOUT_SECONDS = _int_env(
    "URL_ANALYSIS_REQUEST_TIMEOUT_SECONDS", 30
)
# Largest page or linked file fetched (MB); images keep their own 10 MB cap.
URL_ANALYSIS_MAX_DOWNLOAD_MB = _int_env("URL_ANALYSIS_MAX_DOWNLOAD_MB", 50)
# All linked files of one job together (MB).
URL_ANALYSIS_MAX_TOTAL_DOWNLOAD_MB = _int_env("URL_ANALYSIS_MAX_TOTAL_DOWNLOAD_MB", 200)
# Finished jobs kept for status/result lookups (oldest dropped first; all
# jobs are dropped after 24 h regardless).
URL_ANALYSIS_MAX_STORED_JOBS = _int_env("URL_ANALYSIS_MAX_STORED_JOBS", 1000)

# Logging Configuration
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
LOG_FILE_FORMAT = (
    "%(asctime)s - %(name)s - %(levelname)s - %(funcName)s:%(lineno)d - %(message)s"
)

# Logging paths
LOG_DIR = Path("logs")
try:
    LOG_DIR.mkdir(exist_ok=True)
except (PermissionError, OSError) as e:
    # This runs at import time, before this module's own `logger` (set up
    # further down via setup_logging()) exists - use the stdlib logger
    # directly rather than depending on that module-level assignment order.
    logging.getLogger(__name__).warning(
        "Could not create log directory %s: %s. File logging may be unavailable.",
        LOG_DIR,
        mask_exception_message(e),
    )

# Main application log
MAIN_LOG_FILE = LOG_DIR / "bioanalyzer.log"
# Performance log for PMID queries
PERFORMANCE_LOG_FILE = LOG_DIR / "performance.log"
# Error log for detailed error tracking
ERROR_LOG_FILE = LOG_DIR / "errors.log"
# API log for external API calls
API_LOG_FILE = LOG_DIR / "api_calls.log"

# Log rotation settings
MAX_LOG_SIZE = 10 * 1024 * 1024  # 10MB
MAX_LOG_FILES = 5  # Keep 5 rotated log files


def setup_logging() -> logging.Logger:
    """Configure logging with file rotation.

    Falls back to console-only logging if file handlers can't be created.
    """
    import logging.handlers

    # Create formatters
    console_formatter = logging.Formatter(LOG_FORMAT)
    file_formatter = logging.Formatter(LOG_FILE_FORMAT)

    # Create handlers
    console_handler = logging.StreamHandler()
    console_handler.setLevel(getattr(logging, LOG_LEVEL.upper()))
    console_handler.setFormatter(console_formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # Remove existing handlers to avoid duplicates
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # Try to create file handlers, but handle permission errors gracefully
    file_handlers_created: List[str] = []

    try:
        # Main application log handler with rotation
        main_file_handler = logging.handlers.RotatingFileHandler(
            MAIN_LOG_FILE,
            maxBytes=MAX_LOG_SIZE,
            backupCount=MAX_LOG_FILES,
            encoding="utf-8",
        )
        main_file_handler.setLevel(logging.INFO)
        main_file_handler.setFormatter(file_formatter)
        root_logger.addHandler(main_file_handler)
        file_handlers_created.append("main")
    except (PermissionError, OSError) as e:
        # Fall back to console-only logging if file handlers fail
        logging.getLogger(__name__).warning(
            "Could not create main log file handler: %s", mask_exception_message(e)
        )

    try:
        # Performance log handler
        perf_file_handler = logging.handlers.RotatingFileHandler(
            PERFORMANCE_LOG_FILE,
            maxBytes=MAX_LOG_SIZE,
            backupCount=MAX_LOG_FILES,
            encoding="utf-8",
        )
        perf_file_handler.setLevel(logging.INFO)
        perf_file_handler.setFormatter(file_formatter)
        root_logger.addHandler(perf_file_handler)
        file_handlers_created.append("performance")
    except (PermissionError, OSError) as e:
        logging.getLogger(__name__).warning(
            "Could not create performance log file handler: %s",
            mask_exception_message(e),
        )

    try:
        # Error log handler
        error_file_handler = logging.handlers.RotatingFileHandler(
            ERROR_LOG_FILE,
            maxBytes=MAX_LOG_SIZE,
            backupCount=MAX_LOG_FILES,
            encoding="utf-8",
        )
        error_file_handler.setLevel(logging.ERROR)
        error_file_handler.setFormatter(file_formatter)
        root_logger.addHandler(error_file_handler)
        file_handlers_created.append("error")
    except (PermissionError, OSError) as e:
        logging.getLogger(__name__).warning(
            "Could not create error log file handler: %s", mask_exception_message(e)
        )

    try:
        # API log handler
        api_file_handler = logging.handlers.RotatingFileHandler(
            API_LOG_FILE,
            maxBytes=MAX_LOG_SIZE,
            backupCount=MAX_LOG_FILES,
            encoding="utf-8",
        )
        api_file_handler.setLevel(logging.INFO)
        api_file_handler.setFormatter(file_formatter)
        root_logger.addHandler(api_file_handler)
        file_handlers_created.append("api")
    except (PermissionError, OSError) as e:
        logging.getLogger(__name__).warning(
            "Could not create API log file handler: %s", mask_exception_message(e)
        )

    # Always add console handler (it should always work)
    root_logger.addHandler(console_handler)

    # Set specific logger levels
    logging.getLogger("app.api.app").setLevel(logging.INFO)
    logging.getLogger("app.services.data_retrieval").setLevel(logging.INFO)
    logging.getLogger("app.services.cache_manager").setLevel(logging.INFO)
    logging.getLogger("app.models.gemini_qa").setLevel(logging.INFO)

    # Reduce noise from external libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("Bio").setLevel(logging.WARNING)

    return root_logger


logger = setup_logging()

# ---------------------------------------------------------------------------
# Bridge to structured settings (app.core.settings)
# This keeps app.core.settings as the single source of truth while preserving
# existing config module attributes used across the codebase.
# ---------------------------------------------------------------------------
try:
    _settings = get_settings()

    # API / timeout settings
    API_TIMEOUT = _settings.api.timeout
    ANALYSIS_TIMEOUT = _settings.api.analysis_timeout
    GEMINI_TIMEOUT = _settings.api.gemini_timeout
    FRONTEND_TIMEOUT = _settings.api.frontend_timeout
    NCBI_RATE_LIMIT_DELAY = _settings.api.ncbi_rate_limit_delay
    MAX_CONCURRENT_REQUESTS = _settings.api.max_concurrent_requests

    # LLM config
    if _settings.llm.provider:
        LLM_PROVIDER = _settings.llm.provider
    if _settings.llm.model:
        LLM_MODEL = _settings.llm.model

    # RAG settings
    RAG_SUMMARY_PROVIDER = _settings.rag.summary_provider or RAG_SUMMARY_PROVIDER
    RAG_SUMMARY_MODEL = _settings.rag.summary_model or RAG_SUMMARY_MODEL
    RAG_SUMMARY_LENGTH = _settings.rag.summary_length.value
    RAG_SUMMARY_QUALITY = _settings.rag.summary_quality.value
    RAG_RERANK_METHOD = _settings.rag.rerank_method.value
    RAG_USE_SUMMARY_CACHE = _settings.rag.use_cache
    RAG_MAX_SUMMARY_KEY_POINTS = _settings.rag.max_summary_key_points
    RAG_TOP_K_CHUNKS = _settings.rag.top_k_chunks

    # Cache settings
    CACHE_VALIDITY_HOURS = _settings.cache.validity_hours
    MAX_CACHE_SIZE = _settings.cache.max_size

    # Retrieval settings
    USE_FULLTEXT = _settings.retrieval.use_fulltext
    if _settings.retrieval.ncbi_api_key:
        NCBI_API_KEY = _settings.retrieval.ncbi_api_key
    if _settings.retrieval.email:
        EMAIL = _settings.retrieval.email

    # Security / environment
    ENVIRONMENT = _settings.environment.value
    CORS_ORIGINS = _settings.security.cors_origins
    ENABLE_REQUEST_ID = _settings.security.enable_request_id

    # Rate limiting
    ENABLE_RATE_LIMITING = _settings.rate_limit.enabled
    RATE_LIMIT_PER_MINUTE = _settings.rate_limit.requests_per_minute

    # Logging
    LOG_LEVEL = _settings.logging.level.value
except Exception as e:
    # Fall back to the env-based values defined above, but don't fail silently -
    # a broken settings file should be visible at startup, not just swallowed.
    logger.warning(
        "Failed to load structured settings; falling back to raw env vars: %s",
        mask_exception_message(e),
    )


def _enforce_timeout_nesting(inner: int, outer: int) -> int:
    """Return the inner (single LLM call) timeout clamped to the outer
    (whole extraction attempt) timeout.

    If GEMINI_TIMEOUT were longer than ANALYSIS_TIMEOUT, the outer
    ``asyncio.wait_for`` would fire first and raise out of the analysis,
    losing the graceful "timed out -> error dict -> heuristic fallback" path
    the inner timeout provides. Clamping keeps env overrides honoured while
    making the pair consistent, and logs so a misconfiguration is visible.
    """
    if inner > outer:
        logger.warning(
            "GEMINI_TIMEOUT=%ss exceeds ANALYSIS_TIMEOUT=%ss; clamping the per-call "
            "LLM timeout to %ss so the analysis deadline is the outer one.",
            inner,
            outer,
            outer,
        )
        return outer
    return inner


GEMINI_TIMEOUT = _enforce_timeout_nesting(GEMINI_TIMEOUT, ANALYSIS_TIMEOUT)
