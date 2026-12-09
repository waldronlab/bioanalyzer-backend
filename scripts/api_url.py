"""BIOANALYZER_API_URL handling shared by the CLI and the daily pipeline.

README.md documents BIOANALYZER_API_URL as either the root URL (recommended)
or the /api/v1 base. The callers used it verbatim as the /api/v1 base, so the
recommended root form sent requests to "<root>/analyze/<pmid>", which 404s.
"""

from __future__ import annotations

import re

DEFAULT_API_URL = "http://localhost:8000/api/v1"

_VERSION_SUFFIX = re.compile(r"/api/v\d+$")


def api_versioned_base(url: str | None) -> str:
    """The versioned API base for ``url``: root URLs get ``/api/v1``.

    An explicit ``/api/vN`` suffix is kept as given.
    """
    base = (url or "").strip().rstrip("/") or DEFAULT_API_URL
    if _VERSION_SUFFIX.search(base):
        return base
    return f"{base}/api/v1"


def api_root(url: str | None) -> str:
    """The server root (where /health lives) for either accepted form."""
    return _VERSION_SUFFIX.sub("", api_versioned_base(url))
