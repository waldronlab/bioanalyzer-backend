"""Tests for app/api/middleware/rate_limit.py.

Regression coverage for a real bug: RateLimitMiddleware used to `raise
HTTPException(429, ...)` from inside its `dispatch()`. Because
BaseHTTPMiddleware sits outside Starlette's ExceptionMiddleware layer (the
thing that normally turns a raised HTTPException into a same-status JSON
response), that exception instead propagated to the app's catch-all
`Exception` handler and got flattened into a generic 500 - silently
discarding the real 429 status code a caller needs to distinguish "back off
and retry" from a genuine server error (this broke the BioAnalyzer CLI's
retry-on-429 logic in scripts/cli.py::analyze_papers).
"""

import pytest

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.middleware.rate_limit import RateLimitMiddleware, _rate_limit_store

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    FastAPI = None
    TestClient = None
    RateLimitMiddleware = None
    _rate_limit_store = None


pytestmark = pytest.mark.skipif(not FASTAPI_AVAILABLE, reason="FastAPI not available")


@pytest.fixture
def client():
    _rate_limit_store.clear()
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, requests_per_minute=3, enabled=True)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False)


def test_requests_within_limit_succeed(client):
    for _ in range(3):
        resp = client.get("/ping")
        assert resp.status_code == 200


def test_exceeding_limit_returns_429_not_500(client):
    for _ in range(3):
        assert client.get("/ping").status_code == 200

    resp = client.get("/ping")
    assert resp.status_code == 429
    assert "Rate limit exceeded" in resp.json()["detail"]


def test_429_response_has_no_500_wrapper(client):
    for _ in range(3):
        client.get("/ping")
    resp = client.get("/ping")
    body = resp.json()
    assert body.get("error") != "Internal Server Error"


# ---------------------------------------------------------------------------
# Client IP extraction: forwarding headers count only from trusted proxies
# ---------------------------------------------------------------------------

from types import SimpleNamespace


def _client_ip(peer, headers=None, trusted_proxies=None):
    middleware = RateLimitMiddleware(
        FastAPI(), requests_per_minute=3, trusted_proxies=trusted_proxies
    )
    request = SimpleNamespace(
        client=SimpleNamespace(host=peer) if peer else None,
        headers=headers or {},
    )
    return middleware._get_client_ip(request)


# The trust list these tests used to get by default. Since the default became
# "trust no peer" (see test_default_trusts_no_peer below), the tests of the
# proxy-hop logic name it explicitly.
PRIVATE_PROXIES = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"


def test_direct_public_client_cannot_spoof_forwarded_for():
    assert (
        _client_ip("203.0.113.9", {"X-Forwarded-For": "198.51.100.1"}) == "203.0.113.9"
    )


def test_direct_public_client_cannot_spoof_real_ip():
    assert _client_ip("203.0.113.9", {"X-Real-IP": "198.51.100.1"}) == "203.0.113.9"


def test_trusted_proxy_forwarded_for_is_used():
    assert _client_ip(
        "172.18.0.5", {"X-Forwarded-For": "203.0.113.9"}, PRIVATE_PROXIES
    ) == ("203.0.113.9")


def test_spoofed_leftmost_forwarded_for_entry_is_ignored():
    # Client sent "X-Forwarded-For: 1.2.3.4"; the proxy appended the real peer.
    headers = {"X-Forwarded-For": "1.2.3.4, 203.0.113.9"}
    assert _client_ip("127.0.0.1", headers, PRIVATE_PROXIES) == "203.0.113.9"


def test_trusted_hops_in_forwarded_for_are_skipped():
    headers = {"X-Forwarded-For": "203.0.113.9, 10.0.0.7"}
    assert _client_ip("127.0.0.1", headers, PRIVATE_PROXIES) == "203.0.113.9"


def test_trusted_proxy_real_ip_is_used_without_forwarded_for():
    assert (
        _client_ip("10.0.0.2", {"X-Real-IP": "203.0.113.9"}, PRIVATE_PROXIES)
        == "203.0.113.9"
    )


def test_trusted_proxy_without_headers_uses_peer():
    assert _client_ip("10.0.0.2") == "10.0.0.2"


def test_missing_client_is_unknown():
    assert _client_ip(None) == "unknown"


def test_custom_trusted_proxies_replace_defaults():
    headers = {"X-Forwarded-For": "203.0.113.9"}
    # Public load balancer listed explicitly -> trusted.
    assert _client_ip("198.51.100.7", headers, "198.51.100.0/24") == "203.0.113.9"
    # Private range no longer trusted once the list is overridden.
    assert _client_ip("10.0.0.2", headers, "198.51.100.0/24") == "10.0.0.2"


def test_wildcard_restores_trust_everyone_behavior():
    headers = {"X-Forwarded-For": "198.51.100.1"}
    assert _client_ip("203.0.113.9", headers, "*") == "198.51.100.1"


def test_rotating_spoofed_forwarded_for_does_not_reset_limit(client):
    # TestClient's peer ("testclient") isn't a trusted proxy, so each new fake
    # X-Forwarded-For value must not get a fresh rate-limit bucket.
    for i in range(3):
        headers = {"X-Forwarded-For": f"198.51.100.{i}"}
        assert client.get("/ping", headers=headers).status_code == 200
    resp = client.get("/ping", headers={"X-Forwarded-For": "198.51.100.99"})
    assert resp.status_code == 429


# ---------------------------------------------------------------------------
# Default: no peer is trusted (the X-Forwarded-For bypass, 2026-12)
# ---------------------------------------------------------------------------
#
# The old default trusted loopback/private peers. In the default Docker
# Compose stack a client can reach the API from the bridge gateway
# (172.x.0.1) or a LAN address, so rotating X-Forwarded-For gave every
# request a fresh bucket (70/70 requests got through a 60/min limit).


@pytest.mark.parametrize(
    "peer", ["172.25.0.1", "10.0.0.2", "192.168.1.20", "127.0.0.1", "::1"]
)
def test_default_trusts_no_peer(peer):
    headers = {"X-Forwarded-For": "198.51.100.1", "X-Real-IP": "198.51.100.2"}
    assert _client_ip(peer, headers) == peer


@pytest.mark.parametrize("spec", [None, "", "  ", ","])
def test_unset_or_empty_trusted_proxies_trusts_nothing(spec):
    from app.api.middleware.rate_limit import parse_trusted_proxies

    assert parse_trusted_proxies(spec) == []


@pytest.fixture
def gateway_client():
    """App whose TCP peer is the Docker bridge gateway, as in the live test."""
    _rate_limit_store.clear()
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, requests_per_minute=3, enabled=True)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False, client=("172.25.0.1", 5555))


def test_spoofed_forwarded_for_from_docker_gateway_is_rate_limited(gateway_client):
    for i in range(3):
        headers = {"X-Forwarded-For": f"198.51.100.{i}"}
        assert gateway_client.get("/ping", headers=headers).status_code == 200
    resp = gateway_client.get("/ping", headers={"X-Forwarded-For": "198.51.100.99"})
    assert resp.status_code == 429


def test_configured_proxy_gives_each_real_client_its_own_bucket():
    """A legitimate reverse proxy (named in TRUSTED_PROXIES) still works."""
    _rate_limit_store.clear()
    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware,
        requests_per_minute=2,
        enabled=True,
        trusted_proxies="172.25.0.10/32",
    )

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    proxy = TestClient(app, raise_server_exceptions=False, client=("172.25.0.10", 1))
    for client_ip in ("203.0.113.1", "203.0.113.2"):
        for _ in range(2):
            r = proxy.get("/ping", headers={"X-Forwarded-For": client_ip})
            assert r.status_code == 200
        r = proxy.get("/ping", headers={"X-Forwarded-For": client_ip})
        assert r.status_code == 429
    # A client that prepends a fake hop is still keyed by what the proxy saw.
    r = proxy.get("/ping", headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.1"})
    assert r.status_code == 429
    # Another container on the same network is not the proxy: its header is ignored.
    other = TestClient(app, raise_server_exceptions=False, client=("172.25.0.11", 1))
    for i in range(2):
        r = other.get("/ping", headers={"X-Forwarded-For": f"198.51.100.{i}"})
        assert r.status_code == 200
    assert other.get("/ping", headers={"X-Forwarded-For": "9.9.9.9"}).status_code == 429
