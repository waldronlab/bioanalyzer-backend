"""Remote images for the visual LLM are fetched over a public-only connection.

UnifiedQA.analyze_image had three ways to fetch a remote image URL:

* the LiteLLM provider-manager and Paper-QA branches passed the URL to
  LiteLLM, which downloads it inside this process for Gemini and Anthropic
  with no address checks at all;
* the direct-Gemini fallback checked the address, then let requests resolve
  the name again to connect - a DNS-rebinding window.

Now every remote image is downloaded once, before any branch runs, by
url_safety.fetch_image_as_data_url (public-only resolver, redirect checks,
size and time caps, image/* only), and the branches only see a data: URL.

A local aiohttp server stands in for "the internal service"; DNS is faked.
"""

import base64
import socket
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models import unified_qa as unified_qa_module
from app.models.unified_qa import UnifiedQA
from app.utils import url_safety
from app.utils.url_safety import (
    ImageFetchError,
    UnsafeURLError,
    fetch_image_as_data_url,
)

# 1x1 transparent PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
GENERIC = (
    "Error analyzing image: unable to download it. The URL must be a public "
    "http(s) image."
)


@pytest.fixture
def server():
    """Local HTTP server on its own thread (so blocking clients, like the old
    requests-based download, can reach it too); records every request."""
    hits = []
    routes = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, body, ctype, delay = routes.get(
                self.path, (404, b"nope", "text/plain", 0)
            )
            if delay:
                time.sleep(delay)
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", body.decode())
                body = b""
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass  # client gave up (timeout tests)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield {"port": httpd.server_address[1], "hits": hits, "routes": routes}
    httpd.shutdown()
    httpd.server_close()


def _answer(ip, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]


@pytest.fixture
def rebinding_dns(monkeypatch):
    """rebind.example: public on the first lookup, loopback on every later one
    (a TTL-0 rebinding answer). Patches the process-wide resolver, which
    requests/urllib3 and aiohttp's ThreadedResolver both use."""
    lookups = []
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host != "rebind.example":
            return real(host, port, *a, **k)
        lookups.append(host)
        return _answer("93.184.216.34" if len(lookups) == 1 else "127.0.0.1", port)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return lookups


@pytest.fixture
def public_test_host(monkeypatch):
    """img.example passes the public-address checks but connects to the local
    server: how a genuinely public image host behaves."""
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host == "img.example":
            return _answer("93.184.216.34" if port is None else "127.0.0.1", port)
        return real(host, port, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    real_check = url_safety._is_disallowed_ip
    monkeypatch.setattr(
        url_safety,
        "_is_disallowed_ip",
        lambda ip: False if ip == "127.0.0.1" else real_check(ip),
    )


@pytest.fixture
def fake_gemini(monkeypatch):
    """Stub google.generativeai so the direct-Gemini branch runs offline."""
    calls = []

    class Model:
        def __init__(self, name):
            pass

        def generate_content(self, parts):
            calls.append(parts)
            return types.SimpleNamespace(text="a description")

    fake = types.SimpleNamespace(configure=lambda **k: None, GenerativeModel=Model)
    google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.generativeai", fake)
    monkeypatch.setattr(google, "generativeai", fake, raising=False)
    return calls


def _qa(llm_manager=None):
    qa = UnifiedQA.__new__(UnifiedQA)
    qa.llm_manager = llm_manager
    qa.qa_system = None
    return qa


# --------------------------------------------------------------------------- #
# The reported vulnerability: DNS rebinding in the direct-Gemini branch
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rebinding_image_url_never_reaches_internal_server(
    server, rebinding_dns, fake_gemini, monkeypatch
):
    monkeypatch.setattr(unified_qa_module, "GEMINI_API_KEY", "test-key")
    server["routes"]["/img.png"] = (200, PNG, "image/png", 0)

    result = await _qa().analyze_image(
        f"http://rebind.example:{server['port']}/img.png", "describe"
    )

    # The original code passed the check (first lookup: public), then let
    # requests connect after a second lookup (loopback): the request arrived
    # and the "internal" image was described.
    assert server["hits"] == []
    assert fake_gemini == []
    assert result == GENERIC
    assert "127.0.0.1" not in result


# --------------------------------------------------------------------------- #
# LiteLLM never sees a remote URL
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_llm_branch_gets_a_data_url_not_the_remote_url(server, public_test_host):
    server["routes"]["/fig.png"] = (200, PNG, "image/png", 0)
    manager = MagicMock()
    manager.analyze_image = AsyncMock(return_value="a figure")

    result = await _qa(manager).analyze_image(
        f"http://img.example:{server['port']}/fig.png", "describe"
    )

    assert result == "a figure"
    sent = manager.analyze_image.call_args.kwargs["image_url"]
    assert sent == "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert server["hits"] == ["/fig.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/iam/",
        "http://127.0.0.1:6379/",
        "http://10.0.0.5/internal.png",
        "file:///etc/passwd",
    ],
)
async def test_internal_or_non_http_url_is_refused_before_any_llm_call(url):
    manager = MagicMock()
    manager.analyze_image = AsyncMock(return_value="should not happen")
    result = await _qa(manager).analyze_image(url, "describe")
    manager.analyze_image.assert_not_called()
    assert result == GENERIC
    for detail in ("169.254", "127.0.0.1", "10.0.0.5", "passwd"):
        assert detail not in result


@pytest.mark.asyncio
async def test_data_urls_are_passed_through_unchanged():
    manager = MagicMock()
    manager.analyze_image = AsyncMock(return_value="ok")
    data_url = "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert await _qa(manager).analyze_image(data_url, "describe") == "ok"
    assert manager.analyze_image.call_args.kwargs["image_url"] == data_url


@pytest.mark.asyncio
async def test_provider_manager_refuses_internal_url_without_calling_litellm(
    monkeypatch,
):
    from app.models import llm_provider

    acompletion = AsyncMock()
    monkeypatch.setattr(llm_provider.litellm, "acompletion", acompletion)
    manager = llm_provider.LLMProviderManager.__new__(llm_provider.LLMProviderManager)
    manager.model = "gemini/gemini-2.0-flash"
    result = await manager.analyze_image(
        image_url="http://169.254.169.254/latest/", prompt="describe"
    )
    acompletion.assert_not_called()
    assert "169.254" not in result


# --------------------------------------------------------------------------- #
# fetch_image_as_data_url limits
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_redirect_to_internal_address_is_not_followed(server, public_test_host):
    server["routes"]["/hop.png"] = (
        302,
        b"http://169.254.169.254/latest/meta-data/",
        "text/plain",
        0,
    )
    with pytest.raises(UnsafeURLError):
        await fetch_image_as_data_url(f"http://img.example:{server['port']}/hop.png")
    assert server["hits"] == ["/hop.png"]


@pytest.mark.asyncio
async def test_oversized_image_is_refused(server, public_test_host):
    server["routes"]["/big.png"] = (200, PNG * 200, "image/png", 0)
    with pytest.raises(ImageFetchError):
        await fetch_image_as_data_url(
            f"http://img.example:{server['port']}/big.png", max_bytes=1000
        )


@pytest.mark.asyncio
async def test_slow_image_times_out(server, public_test_host):
    server["routes"]["/slow.png"] = (200, PNG, "image/png", 5)
    with pytest.raises(ImageFetchError, match="timed out"):
        await fetch_image_as_data_url(
            f"http://img.example:{server['port']}/slow.png", timeout=0.2
        )


@pytest.mark.asyncio
async def test_non_image_content_is_refused(server, public_test_host):
    server["routes"]["/page"] = (200, b"<html>secret</html>", "text/html", 0)
    with pytest.raises(ImageFetchError, match="not an image"):
        await fetch_image_as_data_url(f"http://img.example:{server['port']}/page")
