"""Study Analysis API Router for URL-based analysis."""

import asyncio
import logging
import shutil
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from typing import Dict, Optional

import aiohttp
from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel, HttpUrl
from app.utils.credential_masking import mask_exception_message, mask_string
from app.utils.url_safety import ResponseTooLargeError, UnsafeURLError

from app.services.web_scraper import WebScraperService
from app.services.image_processor import ImageProcessorService
from app.services.converter_service import ConverterService
from app.services.vector_store_service import VectorStoreService
from app.services.agent_orchestrator import AgentOrchestrator
from app.utils.chunking import ChunkingService
from app.models.extraction_schemas import StudyAnalysisResult
from app.models.unified_qa import UnifiedQA
from app.utils import config as app_config
from app.utils.config import GEMINI_API_KEY

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["Study Analysis"])

job_store = {}

# Tracks creation time per job_id so stale entries can be swept from job_store.
# Kept separate from job_store's values so the stored JobStatus shape is untouched.
_job_created_at: Dict[str, float] = {}
_JOB_TTL_SECONDS = 24 * 60 * 60  # 24 hours


_ACTIVE_STATUSES = frozenset({"pending", "processing"})


def _evict_stale_jobs(ttl_seconds: float = _JOB_TTL_SECONDS) -> None:
    """Remove jobs older than ``ttl_seconds`` from job_store to prevent unbounded growth.

    Also keeps at most URL_ANALYSIS_MAX_STORED_JOBS entries by dropping the
    oldest finished jobs: a URL that fails at once (e.g. an internal address)
    finishes in milliseconds, so the 24 h TTL alone let a client pile up
    hundreds of thousands of entries a day.
    """
    now = time.time()
    stale_job_ids = [
        job_id
        for job_id, created_at in _job_created_at.items()
        if now - created_at > ttl_seconds
    ]
    for job_id in stale_job_ids:
        job_store.pop(job_id, None)
        _job_created_at.pop(job_id, None)

    excess = len(job_store) - (app_config.URL_ANALYSIS_MAX_STORED_JOBS - 1)
    if excess > 0:
        finished = sorted(
            (
                job_id
                for job_id, job in job_store.items()
                if job.status not in _ACTIVE_STATUSES
            ),
            key=lambda job_id: _job_created_at.get(job_id, 0.0),
        )
        for job_id in finished[:excess]:
            job_store.pop(job_id, None)
            _job_created_at.pop(job_id, None)


def _active_job_count() -> int:
    return sum(1 for job in job_store.values() if job.status in _ACTIVE_STATUSES)


def _exception_chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _public_job_error(exc: BaseException, job_id: str) -> str:
    """The error text a caller sees for a failed job.

    Deliberately generic: exception text from the fetch layer names the
    address a host resolved to and whether a name resolves at all, which
    let a caller map internal DNS (seen live: "redis" -> 172.25.0.2). The
    full, masked exception is in the server log under the job id.
    """
    for cause in _exception_chain(exc):
        if isinstance(cause, UnsafeURLError) or "Refusing to fetch unsafe URL" in str(
            cause
        ):
            return (
                "The URL was rejected: it must be a public http(s) address that "
                "resolves to a public IP."
            )
        if isinstance(cause, ResponseTooLargeError):
            return (
                "The page is larger than this server's download limit "
                f"({app_config.URL_ANALYSIS_MAX_DOWNLOAD_MB} MB)."
            )
        if isinstance(cause, aiohttp.ClientResponseError):
            return f"Fetching the URL failed with HTTP {cause.status}."
        if isinstance(cause, (asyncio.TimeoutError, TimeoutError)):
            return "URL analysis timed out."
        if isinstance(cause, (aiohttp.ClientError, ConnectionError)):
            return "Could not fetch the URL."
    return f"URL analysis failed (job {job_id}); see the server log for details."


class AnalyzeURLRequest(BaseModel):
    """Request to analyze a URL."""

    url: HttpUrl
    embedding_model: Optional[str] = app_config.URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL
    llm_model: Optional[str] = app_config.URL_ANALYSIS_DEFAULT_LLM_MODEL


class JobStatus(BaseModel):
    """Job status response."""

    job_id: str
    status: str  # pending, processing, completed, failed
    progress: Optional[str] = None
    result: Optional[StudyAnalysisResult] = None
    error: Optional[str] = None


def _reject_disallowed_models(request: "AnalyzeURLRequest") -> None:
    """422 if URL_ANALYSIS_ALLOWED_MODELS is set and the request picks another model.

    Without this, any caller can choose any LiteLLM model (and its cost).
    """
    allowed = app_config.URL_ANALYSIS_ALLOWED_MODELS
    if not allowed:
        return
    for field in ("llm_model", "embedding_model"):
        model = getattr(request, field)
        if model and model not in allowed:
            raise HTTPException(
                status_code=422,
                detail=f"{field} {model!r} is not allowed on this server.",
            )


@router.post("/analyze-url")
async def analyze_url(
    request: AnalyzeURLRequest, background_tasks: BackgroundTasks
) -> JobStatus:
    """Start analysis of a study URL. Returns job ID for tracking progress."""
    # An explicit null means "the default", not "whatever Paper-QA defaults
    # to" (which bypassed the allow-list).
    request.llm_model = request.llm_model or app_config.URL_ANALYSIS_DEFAULT_LLM_MODEL
    request.embedding_model = (
        request.embedding_model or app_config.URL_ANALYSIS_DEFAULT_EMBEDDING_MODEL
    )
    _reject_disallowed_models(request)

    # Sweep stale jobs before adding a new one so job_store doesn't grow unbounded.
    _evict_stale_jobs()

    # No await between this check and the insert below, so concurrent
    # requests on the event loop can't both slip under the limit.
    limit = app_config.URL_ANALYSIS_MAX_CONCURRENT_JOBS
    if _active_job_count() >= limit:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Too many URL analyses in progress (limit {limit}). "
                "Retry when one has finished."
            ),
            headers={"Retry-After": "60"},
        )
    job_id = str(uuid.uuid4())

    job_store[job_id] = JobStatus(
        job_id=job_id, status="pending", progress="Job queued"
    )
    _job_created_at[job_id] = time.time()

    background_tasks.add_task(
        process_url_analysis,
        job_id=job_id,
        url=str(request.url),
        embedding_model=request.embedding_model,
        llm_model=request.llm_model,
    )

    logger.info(f"Started analysis job {job_id} for URL: {request.url}")

    return job_store[job_id]


@router.get("/analysis-status/{job_id}")
async def get_analysis_status(job_id: str) -> JobStatus:
    """
    Get the status of an analysis job.

    Args:
        job_id: Job identifier

    Returns:
        Current job status
    """
    if job_id not in job_store:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    return job_store[job_id]


@router.get("/analysis-result/{job_id}")
async def get_analysis_result(job_id: str) -> StudyAnalysisResult:
    """
    Get the result of a completed analysis job.

    Args:
        job_id: Job identifier

    Returns:
        Analysis result
    """
    if job_id not in job_store:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    job = job_store[job_id]

    if job.status != "completed":
        raise HTTPException(
            status_code=400,
            detail=f"Job {job_id} is not completed (status: {job.status})",
        )

    if not job.result:
        raise HTTPException(
            status_code=500, detail=f"Job {job_id} completed but no result available"
        )

    return job.result


async def process_url_analysis(
    job_id: str, url: str, embedding_model: str, llm_model: str
):
    """
    Background task to process URL analysis.

    This implements the complete 7-step workflow, bounded by
    URL_ANALYSIS_JOB_TIMEOUT_SECONDS. Each job downloads into its own
    temporary directory, removed when the job ends however it ends: the
    services' shared default directories ("downloads", "cache/images") were
    wiped by whichever job finished first, deleting files another job was
    still reading, and a failed job left its downloads behind.
    """
    services: Dict[str, object] = {}
    job_dir: Optional[Path] = None
    try:
        job_dir = Path(tempfile.mkdtemp(prefix="bioanalyzer_url_job_"))
        await asyncio.wait_for(
            _run_url_analysis(
                job_id, url, embedding_model, llm_model, job_dir, services
            ),
            timeout=app_config.URL_ANALYSIS_JOB_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error(
            "Job %s: Failed with error:\n%s",
            job_id,
            mask_string(traceback.format_exc()),
        )
        if isinstance(e, asyncio.TimeoutError):
            logger.error(
                "Job %s: exceeded URL_ANALYSIS_JOB_TIMEOUT_SECONDS=%s",
                job_id,
                app_config.URL_ANALYSIS_JOB_TIMEOUT_SECONDS,
            )
        job = job_store.get(job_id)
        if job is not None:
            job.status = "failed"
            job.error = mask_string(_public_job_error(e, job_id))
    finally:
        _cleanup_job_files(job_id, job_dir, services)


def _cleanup_job_files(
    job_id: str, job_dir: Optional[Path], services: Dict[str, object]
) -> None:
    """Remove one job's downloads; never raises (it runs after the job ended)."""
    for name, method in (("scraper", "cleanup_downloads"), ("images", "cleanup_cache")):
        service = services.get(name)
        if service is None:
            continue
        try:
            getattr(service, method)()
        except Exception as e:
            logger.warning(
                "Job %s: %s cleanup failed: %s", job_id, name, mask_exception_message(e)
            )
    if job_dir is not None:
        shutil.rmtree(job_dir, ignore_errors=True)


async def _run_url_analysis(
    job_id: str,
    url: str,
    embedding_model: str,
    llm_model: str,
    job_dir: Path,
    services: Dict[str, object],
) -> None:
    """The workflow itself; process_url_analysis handles timeout/errors/cleanup."""
    # Update status
    job_store[job_id].status = "processing"
    job_store[job_id].progress = "Step 1/7: Scraping URL"

    # Step 1 & 2: Scrape URL
    scraper = WebScraperService(
        download_dir=str(job_dir / "downloads"),
        max_file_size_mb=app_config.URL_ANALYSIS_MAX_DOWNLOAD_MB,
        timeout=app_config.URL_ANALYSIS_REQUEST_TIMEOUT_SECONDS,
        max_total_download_mb=app_config.URL_ANALYSIS_MAX_TOTAL_DOWNLOAD_MB,
    )
    services["scraper"] = scraper
    scrape_result = await scraper.scrape_url_to_markdown(url)
    logger.info(f"Job {job_id}: Scraped {len(scrape_result['markdown'])} chars")

    # Step 3: Process images
    job_store[job_id].progress = "Step 3/7: Processing images"
    image_processor = ImageProcessorService(cache_dir=str(job_dir / "images"))
    services["images"] = image_processor
    visual_llm = None
    if GEMINI_API_KEY:
        try:
            visual_llm = UnifiedQA(use_gemini=True, gemini_api_key=GEMINI_API_KEY)
        except Exception as e:
            safe_error = mask_exception_message(e)
            logger.warning(
                f"Job {job_id}: Unable to initialize visual LLM: {safe_error}"
            )

    image_descriptions = []

    for i, img_url in enumerate(scrape_result["images"][:10]):  # Limit to 10 images
        parsed_media = await image_processor.process_image_url(img_url, index=i)
        if parsed_media:
            description = f"Image {i+1} from study"
            if visual_llm:
                generated_description = await image_processor.describe_image_with_llm(
                    parsed_media=parsed_media, llm_service=visual_llm
                )
                if generated_description:
                    description = generated_description
            else:
                description = (
                    f"Image {i+1} - visual description unavailable "
                    f"(configure GEMINI_API_KEY for vision support)."
                )
            image_descriptions.append({"url": img_url, "description": description})

    logger.info(f"Job {job_id}: Processed {len(image_descriptions)} images")

    # Step 4: Convert and merge
    job_store[job_id].progress = "Step 4/7: Creating enhanced markdown"
    converter = ConverterService()
    enhanced_md = await converter.create_enhanced_markdown(
        base_markdown=scrape_result["markdown"],
        image_descriptions=image_descriptions,
        downloaded_files=scrape_result["files"],
        source_url=url,
    )

    logger.info(f"Job {job_id}: Created enhanced markdown ({len(enhanced_md)} chars)")

    # Step 5: Chunk and vectorize
    job_store[job_id].progress = "Step 5/7: Chunking and vectorizing"
    chunker = ChunkingService(chunk_chars=3000, overlap=100)
    chunks = await chunker.chunk_markdown(
        markdown=enhanced_md, doc_name=f"study_{job_id[:8]}", doc_key=job_id
    )

    vector_store = VectorStoreService(
        store_type="numpy", embedding_model=embedding_model
    )
    await vector_store.add_texts(chunks)

    logger.info(f"Job {job_id}: Vectorized {len(chunks)} chunks")

    # Step 6: Extract experiments and signatures
    job_store[job_id].progress = "Step 6/7: Extracting experiments and signatures"
    orchestrator = AgentOrchestrator(
        llm_model=llm_model, embedding_model=embedding_model
    )

    result = await orchestrator.analyze_study(
        chunks=chunks, study_id=job_id, source_url=url
    )

    logger.info(
        f"Job {job_id}: Extracted {len(result.experiments)} experiments, "
        f"{result.total_signatures} signatures"
    )

    # Step 7: Complete
    job_store[job_id].status = "completed"
    job_store[job_id].progress = "Analysis complete"
    job_store[job_id].result = result

    logger.info(f"Job {job_id}: Completed successfully")
