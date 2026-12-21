"""Web scraper service using html2text for converting web pages to markdown."""

import asyncio
import logging
import os
import re
import tempfile
import traceback
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from html2text import html2text

from app.utils.credential_masking import mask_exception_message, mask_string
from app.utils.url_safety import (
    UnsafeURLError,
    assert_public_url,
    public_only_session,
    read_limited,
    safe_aiohttp_get,
)

logger = logging.getLogger(__name__)

# Browser-like User-Agent shared by both HTML page fetches and file
# downloads, so requests aren't trivially blocked by servers that reject
# non-browser User-Agents. The rest of the headers differ intentionally
# between the two use cases (e.g. Accept is HTML-specific for page fetches
# vs "*/*" for arbitrary file downloads), so only the duplicated literal is
# factored out here.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class WebScraperService:
    """Web scraper service that converts web pages to markdown."""

    def __init__(
        self,
        download_dir: str = "downloads",
        max_file_size_mb: int = 50,
        timeout: int = 30,
        max_total_download_mb: Optional[int] = None,
    ):
        """Initialize web scraper.

        ``max_file_size_mb`` caps the page itself and each linked file;
        ``max_total_download_mb`` (None = no cap) caps all linked files
        together, so a page linking thousands of files can't fill the disk.
        """
        self.download_dir = self._ensure_writable_directory(download_dir)
        self.max_file_size = max_file_size_mb * 1024 * 1024
        self.timeout = timeout
        self.max_total_bytes = (
            None
            if max_total_download_mb is None
            else max_total_download_mb * 1024 * 1024
        )

        self.downloadable_extensions = {
            ".pdf",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".svg",
            ".xlsx",
            ".xls",
            ".csv",
            ".zip",
            ".tar",
            ".gz",
        }

        self.image_extensions = {".png", ".jpg", ".jpeg", ".gif", ".svg"}

    def _ensure_writable_directory(self, download_dir: str) -> Path:
        """
        Ensure the download directory exists and is writable.

        If the specified directory cannot be created or is not writable,
        falls back to a temporary directory.

        Args:
            download_dir: Desired download directory path

        Returns:
            Path to a writable download directory
        """
        download_path = Path(download_dir)

        try:
            # Try to create the directory if it doesn't exist
            if not download_path.exists():
                download_path.mkdir(parents=True, exist_ok=True)

            # Check if the directory is writable by trying to create a test file
            test_file = download_path / ".write_test"
            try:
                test_file.write_text("test")
                test_file.unlink()  # Clean up test file
                logger.info(f"Using download directory: {download_path.absolute()}")
                return download_path
            except (OSError, PermissionError) as e:
                logger.warning(
                    "Download directory '%s' is not writable: %s. "
                    "Falling back to temporary directory.",
                    download_path,
                    mask_exception_message(e),
                )
        except (OSError, PermissionError) as e:
            logger.warning(
                "Cannot create download directory '%s': %s. "
                "Falling back to temporary directory.",
                download_path,
                mask_exception_message(e),
            )

        # Fall back to a temporary directory
        temp_dir = Path(tempfile.gettempdir()) / "bioanalyzer_downloads"
        try:
            temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            # mkdir's mode= only applies on creation; chmod explicitly so a
            # pre-existing directory from an earlier run is restricted too.
            os.chmod(temp_dir, 0o700)
            logger.info(f"Using temporary download directory: {temp_dir.absolute()}")
            return temp_dir
        except Exception as e:
            # Last resort: use system temp directory directly
            logger.error(
                "Cannot create temporary download directory: %s. "
                "Using system temp directory.",
                mask_exception_message(e),
            )
            return Path(tempfile.gettempdir())

    async def scrape_url_to_markdown(self, url: str) -> dict:
        """Scrape URL and convert to markdown."""
        try:
            # Remove URL fragment (everything after #) as it's not needed for scraping
            clean_url = url.split("#")[0]
            logger.info(f"Scraping URL: {clean_url}")

            html_content = await self._fetch_html(clean_url)
            # Parsing is pure CPU work (seconds to minutes for a large page)
            # and blocked the event loop: every other request, /health
            # included, waited for it. Same calls, run in a worker thread.
            links, markdown = await asyncio.to_thread(
                self._parse_page, html_content, clean_url
            )

            # Extract and categorize links
            image_urls = [link for link in links if self._is_image_url(link)]
            file_urls = [link for link in links if self._is_downloadable_file(link)]

            # Download files
            downloaded_files = await self._download_files(file_urls, clean_url)

            logger.info(
                f"Scraping complete: {len(markdown)} chars, "
                f"{len(image_urls)} images, {len(downloaded_files)} files"
            )

            return {
                "markdown": markdown,
                "images": image_urls,
                "files": downloaded_files,
                "links": links,
                "source_url": clean_url,
            }

        except Exception as e:
            logger.error(
                "Error scraping URL %s:\n%s", url, mask_string(traceback.format_exc())
            )
            raise

    async def _fetch_html(self, url: str) -> str:
        """Fetch HTML content from URL with proper headers."""
        try:
            await asyncio.to_thread(assert_public_url, url)
        except UnsafeURLError as e:
            raise ValueError(f"Refusing to fetch unsafe URL: {e}") from e

        # Set headers to mimic a real browser request
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

        try:
            async with public_only_session(headers=headers) as session:
                async with safe_aiohttp_get(
                    session, url, timeout=aiohttp.ClientTimeout(total=self.timeout)
                ) as response:
                    response.raise_for_status()
                    # Capped read: response.text() buffered any size of page.
                    body = await read_limited(response, self.max_file_size)
                    charset = getattr(response, "charset", None) or "utf-8"
                    try:
                        return body.decode(charset, errors="replace")
                    except LookupError:  # unknown charset name
                        return body.decode("utf-8", errors="replace")
        except asyncio.TimeoutError as e:
            raise TimeoutError(
                f"Request to {url} timed out after {self.timeout} seconds"
            ) from e
        except aiohttp.ClientError as e:
            raise ConnectionError(f"Failed to fetch {url}: {str(e)}") from e
        except Exception as e:
            raise RuntimeError(
                f"Error fetching {url}: {str(e) if str(e) else type(e).__name__}"
            ) from e

    def _parse_page(self, html_content: str, base_url: str) -> tuple[list[str], str]:
        """(links, markdown) for a page: link extraction, then html2text."""
        soup = BeautifulSoup(html_content, "html.parser")
        links = self._extract_links(soup, base_url)
        # Convert to markdown using html2text (Paper-QA pattern)
        return links, html2text(html_content)

    def _extract_links(self, soup: BeautifulSoup, base_url: str) -> list[str]:
        """Extract all links from HTML."""
        links = []

        # Extract from <a> tags
        for tag in soup.find_all("a", href=True):
            href = tag["href"]
            absolute_url = urljoin(base_url, href)
            links.append(absolute_url)

        # Extract from <img> tags
        for tag in soup.find_all("img", src=True):
            src = tag["src"]
            absolute_url = urljoin(base_url, src)
            links.append(absolute_url)

        # Extract from <link> tags (stylesheets, etc.)
        for tag in soup.find_all("link", href=True):
            href = tag["href"]
            absolute_url = urljoin(base_url, href)
            links.append(absolute_url)

        return list(set(links))

    def _is_image_url(self, url: str) -> bool:
        """Check if URL points to an image."""
        parsed = urlparse(url)
        path = parsed.path.lower()
        return any(path.endswith(ext) for ext in self.image_extensions)

    def _is_downloadable_file(self, url: str) -> bool:
        """Check if URL points to a downloadable file."""
        parsed = urlparse(url)
        path = parsed.path.lower()
        return any(path.endswith(ext) for ext in self.downloadable_extensions)

    async def _download_files(self, file_urls: list[str], base_url: str) -> list[dict]:
        """
        Download files from URLs.

        Returns:
            List of dictionaries with file info:
                - url: Original URL
                - path: Local file path
                - size: File size in bytes
                - type: File extension
        """
        downloaded = []

        # Use same headers as HTML fetching
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.5",
            "Connection": "keep-alive",
        }

        total_bytes = 0
        async with public_only_session(headers=headers) as session:
            for url in file_urls:
                if self.max_total_bytes is not None:
                    remaining = self.max_total_bytes - total_bytes
                    if remaining <= 0:
                        logger.warning(
                            "Download budget of %d bytes used up; skipping "
                            "the remaining %d file link(s)",
                            self.max_total_bytes,
                            len(file_urls) - len(downloaded),
                        )
                        break
                else:
                    remaining = None
                try:
                    downloaded_file = await self._download_single_file(
                        session, url, base_url, max_bytes=remaining
                    )
                    if downloaded_file:
                        downloaded.append(downloaded_file)
                        total_bytes += downloaded_file["size"]
                except Exception as e:
                    logger.warning(
                        "Failed to download %s: %s", url, mask_exception_message(e)
                    )
                    continue

        return downloaded

    async def _download_single_file(
        self,
        session: aiohttp.ClientSession,
        url: str,
        base_url: str,
        max_bytes: Optional[int] = None,
    ) -> Optional[dict]:
        """Download a single file (at most ``max_bytes``, else ``max_file_size``)."""
        limit = (
            self.max_file_size
            if max_bytes is None
            else min(self.max_file_size, max_bytes)
        )
        try:
            await asyncio.to_thread(assert_public_url, url)
        except UnsafeURLError as e:
            logger.warning(
                "Skipping unsafe download URL %s: %s", url, mask_exception_message(e)
            )
            return None

        try:
            async with safe_aiohttp_get(
                session, url, timeout=aiohttp.ClientTimeout(total=self.timeout)
            ) as response:
                response.raise_for_status()

                # Check file size
                content_length = response.headers.get("content-length")
                if (
                    content_length
                    and str(content_length).isdigit()
                    and int(content_length) > limit
                ):
                    logger.warning(
                        f"Skipping {url}: file too large "
                        f"({int(content_length) / 1024 / 1024:.2f} MB)"
                    )
                    return None

                # Generate filename
                filename = self._generate_filename(url)
                file_path = self.download_dir / filename
                if file_path.exists():
                    # Two links with the same file name (e.g. supplement.pdf
                    # from two sites) must not overwrite each other.
                    import hashlib

                    url_hash = hashlib.sha256(url.encode()).hexdigest()[:8]
                    filename = f"{file_path.stem}_{url_hash}{file_path.suffix}"
                    file_path = self.download_dir / filename

                # Ensure parent directory exists and is writable
                try:
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                except (OSError, PermissionError) as e:
                    logger.error(
                        "Cannot create directory for %s: %s. "
                        "Download directory may not be writable.",
                        filename,
                        mask_exception_message(e),
                    )
                    return None

                # Download file (streamed and capped; Content-Length can be
                # missing or wrong)
                try:
                    content = await read_limited(response, limit)
                except ValueError as e:
                    logger.warning("Skipping %s: %s", url, mask_exception_message(e))
                    return None
                try:
                    file_path.write_bytes(content)
                except (OSError, PermissionError) as e:
                    logger.error(
                        "Cannot write file %s: %s. "
                        "Download directory may not be writable.",
                        filename,
                        mask_exception_message(e),
                    )
                    return None

                logger.info(f"Downloaded: {filename} ({len(content)} bytes)")

                return {
                    "url": url,
                    "path": str(file_path),
                    "size": len(content),
                    "type": file_path.suffix,
                    "filename": filename,
                }

        except Exception as e:
            logger.error("Error downloading %s: %s", url, mask_exception_message(e))
            return None

    def _generate_filename(self, url: str) -> str:
        """Generate a safe filename from URL."""
        parsed = urlparse(url)
        path = parsed.path

        filename = Path(path).name

        if not filename or "." not in filename:
            # Use hash of URL as filename (non-cryptographic)
            import hashlib

            url_hash = hashlib.sha256(url.encode()).hexdigest()[:8]
            filename = f"file_{url_hash}.bin"

        # Sanitize filename
        filename = re.sub(r"[^\w\-_\.]", "_", filename)

        return filename

    def cleanup_downloads(self):
        """Clean up downloaded files."""
        import shutil

        if not self.download_dir.exists():
            return

        # Don't delete the system temp directory itself, only our subdirectory
        system_temp = Path(tempfile.gettempdir())
        if self.download_dir == system_temp:
            logger.warning(
                "Skipping cleanup: download directory is system temp directory. "
                "Individual files will be cleaned up by the system."
            )
            return

        try:
            # Only delete files in the directory, not the directory itself if it's a shared temp dir
            if "bioanalyzer_downloads" in str(self.download_dir):
                # It's our temp directory, safe to delete
                shutil.rmtree(self.download_dir)
                logger.info(f"Cleaned up download directory: {self.download_dir}")
            else:
                # It's a custom directory, just clean up files
                for file_path in self.download_dir.iterdir():
                    if file_path.is_file():
                        file_path.unlink()
                logger.info(
                    f"Cleaned up files in download directory: {self.download_dir}"
                )
        except (OSError, PermissionError) as e:
            logger.warning(
                "Could not clean up download directory %s: %s",
                self.download_dir,
                mask_exception_message(e),
            )
