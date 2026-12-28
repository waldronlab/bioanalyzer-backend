"""Notes which outside services failed while one paper was being analysed.

Ontology lookups, the embedding model, the second (disambiguation) LLM call
and the v2 RAG steps all degrade quietly when a service is down: the analysis
still finishes, but with a poorer answer than on a good day. Finished results
are stored and reused with no time limit, so such an answer would be kept for
good. The analysis starts a list here, the code that swallows the error adds
to it, and cache_policy stores a result with a non-empty list as incomplete,
to be retried.

A context variable, so the functions in between keep their signatures.
``asyncio.to_thread`` and ``asyncio.gather`` copy the caller's context, and
the copies share the one list. Outside an analysis, noting does nothing.
"""

import contextvars
from typing import List, Optional

_failures: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "_run_failures", default=None
)


def start() -> List[str]:
    """Begin collecting for the current analysis; returns the live list."""
    failures: List[str] = []
    _failures.set(failures)
    return failures


def note(service: str) -> None:
    failures = _failures.get()
    if failures is not None and service not in failures:
        failures.append(service)
