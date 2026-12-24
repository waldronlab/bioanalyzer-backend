"""Image processor service for downloading and converting images for visual LLM processing."""

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import aiohttp

from app.utils.credential_masking import mask_exception_message
from app.utils.url_safety import (
    UnsafeURLError,
    assert_public_url,
    public_only_session,
    read_limited,
    safe_aiohttp_get,
)

logger = logging.getLogger(__name__)


@dataclass
class ProcessedImage:
    """Lightweight representation of a downloaded image."""

    path: Path
    index: int
    source_url: str
    mime_type: str = "image/png"
    info: dict = field(default_factory=dict)

    def to_image_url(self) -> str:
        """Return a RFC 2397 data URL for use with visual LLMs."""
        data = self.path.read_bytes()
        encoded = base64.b64encode(data).decode("utf-8")
        return f"data:{self.mime_type};base64,{encoded}"


class ImageProcessorService:
    """Image processor for downloading and caching images for visual LLM processing."""

    def __init__(self, cache_dir: str = "cache/images", max_image_size_mb: int = 10):
        """Initialize image processor."""
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_image_size = max_image_size_mb * 1024 * 1024

    async def process_image_url(
        self,
        image_url: str,
        index: int = 0,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Optional[ProcessedImage]:
        """Download image URL and prepare for processing.

        Args:
            image_url: URL of the image to download.
            index: Position of this image within its batch.
            session: Optional shared aiohttp session. Callers processing
                every image in a paper should create one session for the
                whole batch and pass it in here to avoid opening a new
                connection pool per image (see web_scraper.py's
                _download_files for the same pattern). When omitted, a
                session is created and closed locally for this call.
        """
        try:
            logger.info("Processing image: %s", image_url)
            download = await self._download_image(image_url, session=session)
            if not download:
                return None

            image_path, mime_type = download
            processed = ProcessedImage(
                path=image_path,
                index=index,
                source_url=image_url,
                mime_type=mime_type or "image/png",
            )
            processed.info["source_url"] = image_url
            return processed

        except Exception as exc:
            logger.error(
                "Error processing image %s: %s", image_url, mask_exception_message(exc)
            )
            return None

    async def _download_image(
        self,
        image_url: str,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Optional[tuple[Path, str]]:
        """Download image from URL to cache directory.

        Args:
            image_url: URL of the image to download.
            session: Optional shared aiohttp session (see
                process_image_url). When omitted, a session is created
                and closed locally for just this download.
        """
        try:
            await asyncio.to_thread(assert_public_url, image_url)
        except UnsafeURLError as e:
            logger.warning(
                "Skipping unsafe image URL %s: %s", image_url, mask_exception_message(e)
            )
            return None

        try:
            if session is not None:
                return await self._fetch_image(session, image_url)
            async with public_only_session() as local_session:
                return await self._fetch_image(local_session, image_url)

        except Exception as exc:
            logger.error(
                "Error downloading image %s: %s", image_url, mask_exception_message(exc)
            )
            return None

    async def _fetch_image(
        self, session: aiohttp.ClientSession, image_url: str
    ) -> Optional[tuple[Path, str]]:
        """GET *image_url* via *session* and cache it. Returns (path, mime_type)."""
        async with safe_aiohttp_get(session, image_url, timeout=30) as response:
            response.raise_for_status()

            content_length = response.headers.get("content-length")
            if (
                content_length
                and str(content_length).isdigit()
                and int(content_length) > self.max_image_size
            ):
                logger.warning(
                    "Skipping %s: image too large (%.2f MB)",
                    image_url,
                    int(content_length) / 1024 / 1024,
                )
                return None

            import hashlib

            # Use SHA-256 for non-cryptographic filename hashing
            url_hash = hashlib.sha256(image_url.encode()).hexdigest()[:16]
            mime_type = response.headers.get("content-type", "").lower()
            extension = self._get_image_extension(image_url, mime_type)

            filename = f"{url_hash}{extension}"
            image_path = self.cache_dir / filename

            if not image_path.exists():
                try:
                    content = await read_limited(response, self.max_image_size)
                except ValueError as e:
                    logger.warning(
                        "Skipping %s: %s", image_url, mask_exception_message(e)
                    )
                    return None
                image_path.write_bytes(content)
                logger.info("Downloaded image: %s", filename)
            else:
                logger.info("Using cached image: %s", filename)

            return image_path, self._infer_mime_type(extension, mime_type)

    def _infer_mime_type(self, extension: str, fallback: str) -> str:
        mapping = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".webp": "image/webp",
        }
        if extension in mapping:
            return mapping[extension]
        return fallback or "image/png"

    def _get_image_extension(self, url: str, content_type: str) -> str:
        """Determine image extension from URL or content-type."""
        from urllib.parse import urlparse

        parsed = urlparse(url)
        path = parsed.path.lower()

        for ext in [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"]:
            if path.endswith(ext):
                return ext

        content_type_map = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/gif": ".gif",
            "image/svg+xml": ".svg",
            "image/webp": ".webp",
        }

        return content_type_map.get(content_type.lower(), ".png")

    def get_image_url_for_llm(self, parsed_media: ProcessedImage) -> str:
        """Return a data URL suitable for visual LLM input."""
        return parsed_media.to_image_url()

    async def describe_image_with_llm(
        self, parsed_media: ProcessedImage, llm_service, prompt: Optional[str] = None
    ) -> str:
        """
        Generate description of image using a visual LLM.
        """
        if prompt is None:
            prompt = (
                "Describe this scientific figure or image in detail. "
                "Focus on:\n"
                "1. What type of figure it is (graph, diagram, microscopy, etc.)\n"
                "2. Key visual elements and data shown\n"
                "3. Any labels, legends, or annotations\n"
                "4. Scientific findings or patterns visible\n"
                "5. Experimental methods or conditions shown"
            )

        image_url = self.get_image_url_for_llm(parsed_media)

        try:
            description = await llm_service.analyze_image(image_url, prompt)
            parsed_media.info["enriched_description"] = description
            logger.info(
                "Generated description for image %s (%d chars)",
                parsed_media.index,
                len(description),
            )
            return description

        except Exception as exc:
            logger.error("Error describing image: %s", mask_exception_message(exc))
            return ""

    def cleanup_cache(self):
        """Clean up cached images."""
        import shutil

        if self.cache_dir.exists():
            shutil.rmtree(self.cache_dir)
            logger.info("Cleaned up image cache: %s", self.cache_dir)
