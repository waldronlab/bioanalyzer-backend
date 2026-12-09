"""Guard against SSRF when fetching user-supplied URLs (e.g. /api/v1/analyze-url).

Resolves the hostname and rejects private/loopback/link-local/reserved
addresses before the caller fetches it, blocking the scraper from internal
services or cloud metadata endpoints (e.g. 169.254.169.254).

Fetch user-supplied URLs through ``safe_aiohttp_get`` / ``safe_requests_get``,
not a plain ``get``: HTTP clients follow redirects by default, so checking only
the first URL lets a public page redirect the fetch to an internal address.

DNS rebinding (the name resolving to a public address for the check and to an
internal one for the connection) is closed for aiohttp sessions created with
``public_only_session()``: its resolver applies the same check to the
addresses the connection actually uses. Remote images for the visual LLM go
through ``fetch_image_as_data_url``, which uses that session.

``safe_requests_get`` checks each hop but connects with a separate lookup, so
it does not close DNS rebinding; nothing in the app uses it any more. Prefer
the aiohttp helpers for new code.

Read response bodies with ``read_limited`` so a page or file can't exhaust
memory: it stops at a byte cap even without (or despite) a Content-Length.
"""

import asyncio
import base64
import ipaddress
import socket
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, List, Optional
from urllib.parse import urljoin, urlparse

import aiohttp
import requests
from aiohttp.abc import AbstractResolver

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Same limit aiohttp applies by default, so legitimate redirect chains that
# worked before still work.
MAX_REDIRECTS = 10


class UnsafeURLError(ValueError):
    """Raised when a URL resolves to a disallowed (private/internal) address."""


class ResponseTooLargeError(ValueError):
    """Raised by ``read_limited`` when a body exceeds its byte cap."""


def _is_disallowed_ip(address: str) -> bool:
    """True if *address* is not a globally routable unicast address."""
    ip = ipaddress.ip_address(address)
    # ::ffff:a.b.c.d is judged by its embedded IPv4 address.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return (
        # `is_global` catches ranges the explicit checks below miss, e.g.
        # carrier-grade NAT 100.64.0.0/10 (is_private is False for it),
        # which hosts some cloud metadata services and VPN/tailnet peers.
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError if url isn't a public http(s) URL.

    Checks the URL scheme and resolves the hostname, rejecting any URL whose
    host or any resolved IP is private, loopback, link-local, or otherwise
    not globally routable.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise UnsafeURLError("URL has no hostname")

    try:
        addr_info = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as e:
        raise UnsafeURLError(f"Could not resolve host {parsed.hostname!r}: {e}")

    for *_rest, sockaddr in addr_info:
        if _is_disallowed_ip(sockaddr[0]):
            raise UnsafeURLError(
                f"Host {parsed.hostname!r} resolves to a non-public address "
                f"({sockaddr[0]})"
            )


class PublicOnlyResolver(AbstractResolver):
    """aiohttp resolver that refuses names resolving to non-public addresses.

    Checking at connect time, on the very addresses aiohttp will connect to,
    is what closes DNS rebinding: ``assert_public_url`` alone resolves the
    name once for the check and aiohttp resolves it again for the connection.
    Lookups run in a thread (``ThreadedResolver``), so they don't block the
    event loop either.
    """

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> List[Any]:
        infos = await self._inner.resolve(host, port, family)
        for info in infos:
            if _is_disallowed_ip(info["host"]):
                raise UnsafeURLError(
                    f"Host {host!r} resolves to a non-public address ({info['host']})"
                )
        return infos

    async def close(self) -> None:
        await self._inner.close()


def public_only_session(**kwargs: Any) -> aiohttp.ClientSession:
    """``aiohttp.ClientSession(**kwargs)`` whose connections only reach public addresses."""
    connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver())
    return aiohttp.ClientSession(connector=connector, **kwargs)


async def read_limited(response: Any, max_bytes: int) -> bytes:
    """Read a response body, raising ``ResponseTooLargeError`` past *max_bytes*.

    A Content-Length over the cap is refused before reading; otherwise the
    body is streamed and reading stops as soon as the cap is passed, so a
    missing or false Content-Length (or a compressed body that expands)
    can't exhaust memory.
    """
    declared = (getattr(response, "headers", None) or {}).get("Content-Length")
    if declared and str(declared).isdigit() and int(declared) > max_bytes:
        raise ResponseTooLargeError(
            f"response is {int(declared)} bytes (limit {max_bytes})"
        )
    content = getattr(response, "content", None)
    if content is None or not hasattr(content, "iter_chunked"):
        body = await response.read()
        if len(body) > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
        return body
    buf = bytearray()
    async for chunk in content.iter_chunked(64 * 1024):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
    return bytes(buf)


def _redirect_target(
    current_url: str, status: int, location: Optional[str]
) -> Optional[str]:
    """Return the absolute next-hop URL if this response is a redirect, else None."""
    if status in _REDIRECT_STATUSES and location:
        return urljoin(current_url, location)
    return None


@asynccontextmanager
async def safe_aiohttp_get(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_redirects: int = MAX_REDIRECTS,
    **kwargs: Any,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Drop-in for ``async with session.get(url, ...)`` that is SSRF-safe across redirects.

    Redirects are followed manually so every hop is checked with
    ``assert_public_url``. Raises ``UnsafeURLError`` if any hop is non-public
    or the chain exceeds ``max_redirects``.
    """
    current = url
    for _ in range(max_redirects + 1):
        # getaddrinfo blocks; keep it off the event loop.
        await asyncio.to_thread(assert_public_url, current)
        response = await session.get(current, allow_redirects=False, **kwargs)
        next_url = _redirect_target(
            current, response.status, response.headers.get("Location")
        )
        if next_url is None:
            try:
                yield response
            finally:
                response.release()
            return
        response.release()
        current = next_url
    raise UnsafeURLError(f"Too many redirects (more than {max_redirects})")


# Remote images described by the visual LLM (UnifiedQA.analyze_image). Same
# per-image cap as ImageProcessorService.
IMAGE_FETCH_MAX_BYTES = 10 * 1024 * 1024
IMAGE_FETCH_TIMEOUT_SECONDS = 15


class ImageFetchError(ValueError):
    """A remote image could not be fetched safely (details are for logs only)."""


async def fetch_image_as_data_url(
    url: str,
    *,
    max_bytes: int = IMAGE_FETCH_MAX_BYTES,
    timeout: float = IMAGE_FETCH_TIMEOUT_SECONDS,
) -> str:
    """Download a remote image over a public-only connection as a ``data:`` URL.

    Every hop of a redirect chain is checked, the connection itself can only
    reach public addresses (``public_only_session``), the body is capped at
    *max_bytes*, the whole fetch at *timeout* seconds, and only ``image/*``
    content is accepted. Handing the result to an LLM library means that
    library never fetches a remote URL itself: LiteLLM downloads http(s)
    image URLs for Gemini and Anthropic inside this process, with none of
    these checks.

    Raises ImageFetchError (or UnsafeURLError) on any failure; their messages
    may name addresses, so log them and show callers something generic.
    """
    try:
        async with public_only_session() as session:
            async with safe_aiohttp_get(
                session, url, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as response:
                response.raise_for_status()
                body = await read_limited(response, max_bytes)
                mime = (
                    (response.headers.get("Content-Type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
    except (UnsafeURLError, ImageFetchError):
        raise
    except asyncio.TimeoutError as e:
        raise ImageFetchError(f"timed out after {timeout}s fetching {url}") from e
    except Exception as e:
        raise ImageFetchError(f"could not fetch {url}: {e}") from e
    if not mime.startswith("image/"):
        raise ImageFetchError(f"{url} is not an image (Content-Type {mime!r})")
    return f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"


def safe_requests_get(
    url: str,
    *,
    timeout: float,
    max_redirects: int = MAX_REDIRECTS,
    **kwargs: Any,
) -> requests.Response:
    """Drop-in for ``requests.get(url, ...)`` that checks every redirect hop.

    Deprecated, and unused by the application: requests resolves the name
    again to connect, so this is not DNS-rebinding-safe (see the module
    docstring). Use ``public_only_session`` + ``safe_aiohttp_get`` (or
    ``fetch_image_as_data_url``) instead. Kept only for its existing tests;
    tests/test_url_fetch_guard.py fails if application code starts using it.
    """
    import warnings

    warnings.warn(
        "safe_requests_get is not DNS-rebinding-safe; use public_only_session "
        "with safe_aiohttp_get instead",
        DeprecationWarning,
        stacklevel=2,
    )
    current = url
    for _ in range(max_redirects + 1):
        assert_public_url(current)
        response = requests.get(
            current, allow_redirects=False, timeout=timeout, **kwargs
        )
        next_url = _redirect_target(
            current, response.status_code, response.headers.get("Location")
        )
        if next_url is None:
            return response
        response.close()
        current = next_url
    raise UnsafeURLError(f"Too many redirects (more than {max_redirects})")
