"""/api/v1/analyze-url safeguards: download caps, job limits, DNS rebinding,
error text that doesn't map internal DNS, per-job files and the model
allow-list.

DNS is faked through socket.getaddrinfo (for assert_public_url) and the
aiohttp resolver; the only real sockets are to a local test server.
"""

import asyncio
import socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web

from app.api.routers import study_analysis
from app.api.routers.study_analysis import JobStatus, process_url_analysis
from app.services.web_scraper import WebScraperService
from app.utils import config, url_safety
from app.utils.url_safety import (
    PublicOnlyResolver,
    ResponseTooLargeError,
    UnsafeURLError,
    read_limited,
)

# `client` fixture comes from tests/conftest.py.

FAKE_DNS = {
    "public.example": "93.184.216.34",
    "redis": "172.25.0.2",  # what leaked from the live stack
    "metadata.internal": "169.254.169.254",
}


@pytest.fixture
def fake_dns(monkeypatch):
    def fake_getaddrinfo(host, *_args, **_kwargs):
        if host not in FAKE_DNS:
            raise socket.gaierror(f"[Errno -2] Name or service not known: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (FAKE_DNS[host], 0))]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture(autouse=True)
def _clean_jobs():
    study_analysis.job_store.clear()
    study_analysis._job_created_at.clear()
    yield
    study_analysis.job_store.clear()
    study_analysis._job_created_at.clear()


# --------------------------------------------------------------------------- #
# read_limited
# --------------------------------------------------------------------------- #


class _Stream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.served = 0

    async def iter_chunked(self, _n):
        for chunk in self.chunks:
            self.served += 1
            yield chunk


class _Resp:
    def __init__(self, chunks, headers=None):
        self.content = _Stream(chunks)
        self.headers = headers or {}


@pytest.mark.asyncio
async def test_read_limited_refuses_declared_oversize_without_reading():
    resp = _Resp([b"x" * 10], {"Content-Length": "1000"})
    with pytest.raises(ResponseTooLargeError):
        await read_limited(resp, 100)
    assert resp.content.served == 0


@pytest.mark.asyncio
async def test_read_limited_stops_streaming_body_without_content_length():
    # 1000 chunks of 10 bytes, no Content-Length: stop right after passing 100.
    resp = _Resp([b"x" * 10] * 1000)
    with pytest.raises(ResponseTooLargeError):
        await read_limited(resp, 100)
    assert resp.content.served == 11


@pytest.mark.asyncio
async def test_read_limited_ignores_a_lying_content_length():
    resp = _Resp([b"x" * 60, b"x" * 60], {"Content-Length": "10"})
    with pytest.raises(ResponseTooLargeError):
        await read_limited(resp, 100)


@pytest.mark.asyncio
async def test_read_limited_returns_body_within_limit():
    assert await read_limited(_Resp([b"ab", b"cd"]), 100) == b"abcd"


# --------------------------------------------------------------------------- #
# Real HTTP: a local server stands in for "a public site"
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def site():
    """Local aiohttp server; records every request path it receives."""
    hits = []
    pages = {}

    async def handler(request):
        hits.append(request.path)
        body, chunked = pages.get(request.path, (b"not found", False))
        if chunked:  # no Content-Length
            resp = web.StreamResponse()
            await resp.prepare(request)
            for i in range(0, len(body), 4096):
                await resp.write(body[i : i + 4096])
            await resp.write_eof()
            return resp
        return web.Response(body=body, content_type="text/html")

    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    port = tcp._server.sockets[0].getsockname()[1]
    yield {"port": port, "hits": hits, "pages": pages}
    await runner.cleanup()


@pytest.fixture
def public_site(site, monkeypatch):
    """Make "public.example" pass the public-address check but connect to the
    local test server, i.e. what a page on a real public host looks like."""

    def fake_getaddrinfo(host, *_a, **_k):
        if host != "public.example":
            raise socket.gaierror("unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", fake_getaddrinfo)

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
        ]

    # The resolver's inner lookup answers with the test server's address;
    # PublicOnlyResolver's own check is what the rebinding test exercises.
    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)
    monkeypatch.setattr(url_safety, "_is_disallowed_ip", lambda ip: False)
    return site


@pytest.mark.asyncio
async def test_page_larger_than_limit_is_refused_mid_stream(public_site, tmp_path):
    public_site["pages"]["/big"] = (b"<p>" + b"x" * 300_000 + b"</p>", True)
    scraper = WebScraperService(download_dir=str(tmp_path), max_file_size_mb=1)
    scraper.max_file_size = 100_000
    with pytest.raises(RuntimeError) as err:
        await scraper._fetch_html(f"http://public.example:{public_site['port']}/big")
    assert isinstance(err.value.__cause__, ResponseTooLargeError)


@pytest.mark.asyncio
async def test_page_within_limit_is_fetched(public_site, tmp_path):
    public_site["pages"]["/ok"] = ("<p>café</p>".encode(), False)
    scraper = WebScraperService(download_dir=str(tmp_path))
    html = await scraper._fetch_html(f"http://public.example:{public_site['port']}/ok")
    assert "café" in html


@pytest.mark.asyncio
async def test_linked_files_stop_at_the_per_job_budget(public_site, tmp_path):
    port = public_site["port"]
    for name in ("a.csv", "b.csv", "c.csv"):
        public_site["pages"][f"/{name}"] = (b"y" * 400, False)
    scraper = WebScraperService(download_dir=str(tmp_path))
    scraper.max_total_bytes = 1000  # room for two 400-byte files
    urls = [f"http://public.example:{port}/{n}" for n in ("a.csv", "b.csv", "c.csv")]
    files = await scraper._download_files(urls, urls[0])
    assert [Path(f["path"]).name for f in files] == ["a.csv", "b.csv"]
    # The third would have pushed the job over its budget: not written.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.csv", "b.csv"]


@pytest.mark.asyncio
async def test_same_file_name_from_two_links_does_not_overwrite(public_site, tmp_path):
    port = public_site["port"]
    public_site["pages"]["/one/supplement.csv"] = (b"first", False)
    public_site["pages"]["/two/supplement.csv"] = (b"second", False)
    scraper = WebScraperService(download_dir=str(tmp_path))
    urls = [
        f"http://public.example:{port}/one/supplement.csv",
        f"http://public.example:{port}/two/supplement.csv",
    ]
    files = await scraper._download_files(urls, urls[0])
    assert sorted(Path(f["path"]).read_bytes() for f in files) == [b"first", b"second"]


# --------------------------------------------------------------------------- #
# DNS rebinding
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_public_only_resolver_rejects_private_answers(monkeypatch):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "10.0.0.5", "port": port}]

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)
    resolver = PublicOnlyResolver()
    with pytest.raises(UnsafeURLError):
        await resolver.resolve("rebind.example", 80)


@pytest.mark.asyncio
async def test_rebinding_host_never_reaches_internal_server(
    site, monkeypatch, tmp_path
):
    """The check's lookup says public; the connection's lookup says loopback
    (where the "internal service" listens). The request must not arrive."""

    def check_lookup(host, *_a, **_k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    async def connect_lookup(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
        ]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", check_lookup)
    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", connect_lookup)
    site["pages"]["/admin"] = (b"internal secrets", False)

    scraper = WebScraperService(download_dir=str(tmp_path))
    with pytest.raises(RuntimeError) as err:
        await scraper._fetch_html(f"http://rebind.example:{site['port']}/admin")
    assert "non-public address" in str(err.value)
    assert site["hits"] == []


# --------------------------------------------------------------------------- #
# Job errors don't map internal DNS
# --------------------------------------------------------------------------- #


async def _run_job(url, job_id="job-x"):
    study_analysis.job_store[job_id] = JobStatus(job_id=job_id, status="pending")
    await process_url_analysis(
        job_id=job_id,
        url=url,
        embedding_model="gemini/text-embedding-004",
        llm_model="gemini/gemini-2.0-flash",
    )
    return study_analysis.job_store[job_id]


@pytest.mark.asyncio
async def test_internal_host_error_does_not_reveal_its_address(fake_dns):
    job = await _run_job("http://redis:6379/")
    assert job.status == "failed"
    assert "172.25" not in job.error
    assert "redis" not in job.error


@pytest.mark.asyncio
async def test_internal_and_unresolvable_hosts_get_the_same_error(fake_dns):
    internal = await _run_job("http://redis:6379/", "job-internal")
    missing = await _run_job("http://no-such-host/", "job-missing")
    metadata = await _run_job("http://metadata.internal/latest/", "job-meta")
    # Otherwise the difference tells a caller which internal names exist.
    assert internal.error == missing.error == metadata.error
    assert "Errno" not in missing.error


@pytest.mark.asyncio
async def test_unexpected_failure_error_is_generic_and_names_the_job(monkeypatch):
    scraper = MagicMock()
    scraper.scrape_url_to_markdown = AsyncMock(
        side_effect=RuntimeError("Cannot connect to host 10.1.2.3:8080")
    )
    monkeypatch.setattr(study_analysis, "WebScraperService", lambda **kw: scraper)
    job = await _run_job("https://public.example/x", "job-generic")
    assert "10.1.2.3" not in job.error
    assert "job-generic" in job.error


# --------------------------------------------------------------------------- #
# Job lifecycle: timeout, per-job files, cleanup after failure
# --------------------------------------------------------------------------- #


class _FileWritingScraper:
    """Writes a file into the download dir it was given, like the real one."""

    instances = []

    def __init__(self, download_dir, **_kw):
        self.download_dir = Path(download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.file = self.download_dir / "supplement.csv"
        self.cleaned = False
        _FileWritingScraper.instances.append(self)

    async def scrape_url_to_markdown(self, url):
        self.file.write_text(url)
        if "fail" in url:
            raise RuntimeError("boom")
        await asyncio.sleep(0.2)  # still "reading" its file
        assert self.file.read_text() == url, "another job touched this file"
        raise RuntimeError("stop after scraping")

    def cleanup_downloads(self):
        self.cleaned = True


@pytest.mark.asyncio
async def test_concurrent_jobs_keep_separate_files_and_clean_up(monkeypatch):
    _FileWritingScraper.instances.clear()
    monkeypatch.setattr(study_analysis, "WebScraperService", _FileWritingScraper)
    slow = asyncio.create_task(_run_job("https://public.example/slow", "job-slow"))
    await asyncio.sleep(0.05)
    failing = await _run_job("https://public.example/fail", "job-fail")
    assert failing.status == "failed"
    slow_job = await slow
    # The slow job failed only where we told it to, not on a missing file.
    assert slow_job.status == "failed"
    a, b = _FileWritingScraper.instances
    assert a.download_dir != b.download_dir
    for scraper in (a, b):
        assert scraper.cleaned
        assert not scraper.download_dir.parent.exists()  # job dir removed


@pytest.mark.asyncio
async def test_job_timeout_fails_the_job_and_cleans_up(monkeypatch):
    _FileWritingScraper.instances.clear()

    class Hanging(_FileWritingScraper):
        async def scrape_url_to_markdown(self, url):
            self.file.write_text("x")
            await asyncio.sleep(30)

    monkeypatch.setattr(study_analysis, "WebScraperService", Hanging)
    monkeypatch.setattr(config, "URL_ANALYSIS_JOB_TIMEOUT_SECONDS", 0.1)
    job = await _run_job("https://public.example/slow", "job-timeout")
    assert job.status == "failed"
    assert job.error == "URL analysis timed out."
    assert not _FileWritingScraper.instances[0].download_dir.parent.exists()


# --------------------------------------------------------------------------- #
# Concurrency and stored-job limits
# --------------------------------------------------------------------------- #


@pytest.fixture
def no_background_job():
    with patch.object(study_analysis, "process_url_analysis", AsyncMock()) as m:
        yield m


def test_concurrent_job_limit_returns_429(client, monkeypatch, no_background_job):
    monkeypatch.setattr(config, "URL_ANALYSIS_MAX_CONCURRENT_JOBS", 2)
    body = {"url": "https://example.org/paper"}
    first = client.post("/api/v1/analyze-url", json=body)
    second = client.post("/api/v1/analyze-url", json=body)
    assert first.status_code == second.status_code == 200
    third = client.post("/api/v1/analyze-url", json=body)
    assert third.status_code == 429
    assert third.headers["Retry-After"] == "60"
    assert len(study_analysis.job_store) == 2

    # Once a job finishes, a new one is accepted.
    study_analysis.job_store[first.json()["job_id"]].status = "completed"
    assert client.post("/api/v1/analyze-url", json=body).status_code == 200


def test_stored_jobs_are_capped_oldest_finished_first(
    client, monkeypatch, no_background_job
):
    import time

    monkeypatch.setattr(config, "URL_ANALYSIS_MAX_STORED_JOBS", 3)
    now = time.time()
    for i in range(3):
        study_analysis.job_store[f"old-{i}"] = JobStatus(
            job_id=f"old-{i}", status="failed"
        )
        study_analysis._job_created_at[f"old-{i}"] = now - 100 + i  # old-0 oldest
    resp = client.post("/api/v1/analyze-url", json={"url": "https://example.org/p"})
    assert resp.status_code == 200
    assert len(study_analysis.job_store) == 3
    assert "old-0" not in study_analysis.job_store


# --------------------------------------------------------------------------- #
# Model allow-list
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, {"gemini/gemini-2.0-flash", "gemini/text-embedding-004"}),
        ("", {"gemini/gemini-2.0-flash", "gemini/text-embedding-004"}),
        ("*", set()),  # empty set = any model
        ("openai/gpt-4o-mini, gemini/text-embedding-004", None),
    ],
)
def test_allowed_models_setting(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("URL_ANALYSIS_ALLOWED_MODELS", raising=False)
    else:
        monkeypatch.setenv("URL_ANALYSIS_ALLOWED_MODELS", value)
    allowed = config._url_analysis_allowed_models()
    if expected is None:
        assert allowed == {"openai/gpt-4o-mini", "gemini/text-embedding-004"}
    else:
        assert allowed == expected


def test_request_defaults_are_in_the_default_allow_list():
    fields = study_analysis.AnalyzeURLRequest.model_fields
    defaults = {fields["llm_model"].default, fields["embedding_model"].default}
    assert defaults == {
        config.URL_ANALYSIS_DEFAULT_LLM_MODEL,
        config.URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL,
    }


@pytest.fixture
def default_allow_list(monkeypatch):
    monkeypatch.delenv("URL_ANALYSIS_ALLOWED_MODELS", raising=False)
    monkeypatch.setattr(
        config, "URL_ANALYSIS_ALLOWED_MODELS", config._url_analysis_allowed_models()
    )


def test_default_allow_list_rejects_other_models(
    client, default_allow_list, no_background_job
):
    resp = client.post(
        "/api/v1/analyze-url",
        json={"url": "https://example.org", "llm_model": "anthropic/claude-big"},
    )
    assert resp.status_code == 422
    no_background_job.assert_not_called()


def test_default_allow_list_accepts_defaults(
    client, default_allow_list, no_background_job
):
    resp = client.post("/api/v1/analyze-url", json={"url": "https://example.org"})
    assert resp.status_code == 200


def test_null_model_means_the_default_not_any_model(
    client, default_allow_list, no_background_job
):
    resp = client.post(
        "/api/v1/analyze-url",
        json={"url": "https://example.org", "llm_model": None, "embedding_model": None},
    )
    assert resp.status_code == 200
    kwargs = no_background_job.call_args.kwargs
    assert kwargs["llm_model"] == config.URL_ANALYSIS_DEFAULT_LLM_MODEL
    assert kwargs["embedding_model"] == config.URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL


# --------------------------------------------------------------------------- #
# Page parsing doesn't block the event loop (round 4)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_page_parsing_does_not_block_other_requests(monkeypatch, tmp_path):
    """BeautifulSoup + html2text on a large page used to run on the event
    loop, stalling every other request (including /health) until done."""
    import time

    para = (
        '<p>Fecal samples from 120 patients (16S rRNA). <a href="/s.pdf">S1</a></p>\n'
    )
    page = "<html><body>" + para * 15000 + "</body></html>"  # ~1 MB
    scraper = WebScraperService(download_dir=str(tmp_path))
    monkeypatch.setattr(scraper, "_fetch_html", AsyncMock(return_value=page))
    monkeypatch.setattr(scraper, "_download_files", AsyncMock(return_value=[]))

    gaps = []

    async def heartbeat(stop):
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    stop = asyncio.Event()
    beat = asyncio.create_task(heartbeat(stop))
    started = time.monotonic()
    result = await scraper.scrape_url_to_markdown("https://public.example/big")
    parse_seconds = time.monotonic() - started
    stop.set()
    await beat

    assert "Fecal samples" in result["markdown"]
    assert "https://public.example/s.pdf" in result["links"]
    # The loop kept running while the page was parsed (the old code froze it
    # for the whole parse_seconds).
    assert parse_seconds > 0.3, "page too small to show anything"
    assert gaps, "the event loop never ran while the page was parsed"
    assert max(gaps) < parse_seconds / 2


@pytest.mark.asyncio
async def test_page_parsing_output_is_unchanged(tmp_path):
    """Same links and markdown as calling the parsers inline."""
    from bs4 import BeautifulSoup
    from html2text import html2text

    page = '<html><body><h1>T</h1><a href="/a.pdf">a</a><img src="b.png"></body></html>'
    scraper = WebScraperService(download_dir=str(tmp_path))
    links, markdown = scraper._parse_page(page, "https://public.example/x/")
    expected_links = scraper._extract_links(
        BeautifulSoup(page, "html.parser"), "https://public.example/x/"
    )
    assert sorted(links) == sorted(expected_links)
    assert markdown == html2text(page)
