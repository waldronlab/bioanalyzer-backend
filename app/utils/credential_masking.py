"""
Credential masking utility for secure logging.

Safely masks API keys, tokens, and secrets without over-masking
scientific identifiers or normal text.
"""

import os
import re
from typing import Optional, Iterable, Any, Dict

# Environment / config keys that should always be masked
API_KEY_ENV_VARS: set[str] = {
    "gemini_api_key",
    "openai_api_key",
    "anthropic_api_key",
    "ncbi_api_key",
    "api_key",
    "apikey",
    "api-key",
    "api_secret",
    "secret",
    "secret_key",
    "token",
    "access_token",
    "auth_token",
    "authorization",
    "password",
    "passwd",
    "pwd",
}


# Environment variables holding this server's own secrets. Their values are
# masked wherever they appear, whatever the surrounding text looks like: a
# key echoed back without a "key=" label (e.g. in a provider's error message,
# or one of the API keys clients send in X-API-Key) has no pattern to match.
SECRET_ENV_VARS = (
    "BIOANALYZER_API_KEYS",
    "BIOANALYZER_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "NCBI_API_KEY",
)

# Shorter values are too likely to occur in ordinary text to mask literally.
_MIN_LITERAL_SECRET_LENGTH = 8


def _configured_secret_values() -> list:
    values = set()
    for name in SECRET_ENV_VARS:
        for part in os.environ.get(name, "").split(","):
            part = part.strip()
            if len(part) >= _MIN_LITERAL_SECRET_LENGTH:
                values.add(part)
    # Longest first, so a key that contains another is masked whole.
    return sorted(values, key=len, reverse=True)


def mask_credential(value: Optional[str], show_last: int = 4) -> str:
    """
    Mask a credential value while preserving total length.

    For very short values (<= 8 chars) or values shorter than show_last, return fixed "****".
    For longer values, preserve length and show last N characters.
    """
    if not value:
        return "****"

    value = str(value)

    if len(value) <= 8 or len(value) <= show_last:
        return "****"

    masked_len = len(value) - show_last
    return "*" * masked_len + value[-show_last:]


def mask_string(text: str, show_last: int = 4) -> str:
    """
    Mask credentials inside free text.

    Only masks:
    - Google API keys (AIza...)
    - OpenAI-style keys (sk-...)
    - Bearer tokens
    - key=value / key: value patterns
    """
    if not isinstance(text, str):
        return str(text) if text is not None else ""

    masked = text

    # 0. This server's configured secrets, verbatim.
    for secret in _configured_secret_values():
        if secret in masked:
            masked = masked.replace(secret, mask_credential(secret, show_last))

    # 1. Explicit API key formats
    explicit_patterns = [
        r"(AIza[0-9A-Za-z\-_]{15,})",
        # OpenAI ("sk-...", "sk-proj-...") and Anthropic ("sk-ant-api03-...")
        # keys. Hyphens/underscores are part of the key: the old
        # `sk-[0-9A-Za-z]{16,}` stopped at the first hyphen, so "sk-ant-..."
        # and "sk-proj-..." keys were not masked at all. The lookbehind keeps
        # ordinary words such as "risk-adjusted-regression-model" from being
        # masked now that hyphens are allowed.
        r"(?<![A-Za-z0-9_\-])(sk-[0-9A-Za-z_\-]{16,})",
    ]

    for pattern in explicit_patterns:
        masked = re.sub(
            pattern,
            lambda m: mask_credential(m.group(1), show_last),
            masked,
            flags=re.IGNORECASE,
        )

    # 2. Bearer tokens
    masked = re.sub(
        r"(Bearer\s+)([A-Za-z0-9\-\._]+)",
        lambda m: m.group(1) + mask_credential(m.group(2), show_last),
        masked,
        flags=re.IGNORECASE,
    )

    # 3. key=value or key: value patterns, including quoted/JSON forms
    # (`api_key="..."`, `"api_key": "..."`) and base64-style values
    # (`token=abc/def+ghi==`), which the unquoted alnum-only pattern missed.
    for key in API_KEY_ENV_VARS:
        pattern = (
            rf"({re.escape(key)}[\"']?\s*[:=]\s*[\"']?)" r"([A-Za-z0-9\-\._~+/]+=*)"
        )
        masked = re.sub(
            pattern,
            lambda m: m.group(1) + mask_credential(m.group(2), show_last),
            masked,
            flags=re.IGNORECASE,
        )

    return masked


def mask_dict(
    data: Dict[str, Any], keys_to_mask: Optional[Iterable[str]] = None
) -> Dict[str, Any]:
    """
    Recursively mask sensitive values in dictionaries.
    """
    if keys_to_mask is None:
        keys_to_mask = API_KEY_ENV_VARS

    normalized_keys = {k.lower() for k in keys_to_mask}
    masked = {}

    for key, value in data.items():
        key_lower = str(key).lower()

        if key_lower in normalized_keys and isinstance(value, str):
            masked[key] = mask_credential(value)
        elif isinstance(value, dict):
            masked[key] = mask_dict(value, keys_to_mask)
        else:
            masked[key] = value

    return masked


def safe_log_message(message: str, *args: Any, **kwargs: Any) -> str:
    """
    Format a log message and safely mask any credentials.
    """
    try:
        formatted = message % args if args else message
        if kwargs:
            formatted = formatted.format(**kwargs)
    except Exception:
        formatted = str(message)

    return mask_string(formatted)


def mask_exception_message(exception: Exception) -> str:
    """
    Mask credentials inside exception messages.
    """
    return mask_string(str(exception))
