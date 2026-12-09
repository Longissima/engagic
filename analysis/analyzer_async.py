"""
Async Analyzer - LLM analysis orchestration with concurrent processing

Async version of pipeline/analyzer.py with:
- Async PDF downloads (aiohttp)
- Concurrent PDF extraction (asyncio.to_thread for PyMuPDF)
- Concurrent batch processing

Coordinates:
- PDF extraction (parsing/)
- LLM summarization (analysis/llm/)
- Participation parsing (parsing/)
- Topic extraction (analysis/topics/)

Rate limiting is handled by the summarizer via Gemini's retry instructions.
"""

import asyncio
import os
import tempfile
import threading
import time
from typing import AsyncIterator, List, Dict, Any, Optional, Tuple, cast
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp

from corpus.store import get_corpus
from exceptions import DocumentDownloadError, ExtractionError, LLMAccountError, LLMError
from parsing.memory_budget import ReservedBytes, reserve_memory_async
from parsing.pdf import PdfExtractor, extract_document_file, pdf_page_count
from parsing.subprocess_guard import (
    GuardCrashed, GuardTaskError, GuardTimeout, run_guarded, run_guarded_thread,
)
from parsing.participation import parse_participation_info
from analysis.llm.summarizer import GeminiSummarizer, run_llm_call
from analysis.llm.input_budget import (
    limit_item_title,
    limit_shared_context,
)
from pipeline.protocols import MetricsCollector, NullMetrics
from pipeline.document_acquisition import DocumentResponse, DocumentSourceAcquirer
from pipeline.document_artifacts import (
    DocumentArtifact,
    DocumentFormat,
    make_artifact,
    text_for_analysis,
    extract_document_links,
    rewrite_s3_virtual_host,
    sanitize_html_text,
    verify_tls_for_url,
)
from pipeline.utils import attachment_identity
from vendors.rate_limiter_async import get_rate_limiter, vendor_for_url
from vendors.network_routes import routes_via_tunnel
from vendors.session_manager_async import AsyncSessionManager

from config import config, get_logger

logger = get_logger(__name__).bind(component="pipeline")

# Extraction time scales with pages, and since OCR streams in bounded chunks
# an 889-page scan is a normal document rather than a crash (measured 514s,
# ~0.58s/page). The guard therefore scales too: a floor for small files, a
# per-page allowance with ~2.5x headroom over the measured rate, and a hard
# ceiling that still fits under the job timeout. Page count is inspected in
# a separate guarded child: even reading a trailer can invoke native repair.
DOCUMENT_EXTRACTION_TIMEOUT_SECONDS = 600
DOCUMENT_EXTRACTION_SECONDS_PER_PAGE = 1.5
DOCUMENT_EXTRACTION_BASE_SECONDS = 300
DOCUMENT_EXTRACTION_MAX_SECONDS = 2400
DOCUMENT_INSPECTION_TIMEOUT_SECONDS = 30


def extraction_timeout_for(document_path: str, *, cancel_event=None) -> float:
    """Size the deadline through guarded inspection; call from a worker thread."""
    if not document_path.lower().endswith(".pdf"):
        return DOCUMENT_EXTRACTION_TIMEOUT_SECONDS
    pages = run_guarded(
        pdf_page_count, (document_path,),
        timeout=DOCUMENT_INSPECTION_TIMEOUT_SECONDS,
        rlimit_bytes=512 * 1024 * 1024,
        cancel_event=cancel_event,
    )
    scaled = DOCUMENT_EXTRACTION_BASE_SECONDS + DOCUMENT_EXTRACTION_SECONDS_PER_PAGE * pages
    return float(min(DOCUMENT_EXTRACTION_MAX_SECONDS, max(DOCUMENT_EXTRACTION_TIMEOUT_SECONDS, scaled)))


def _unwrap_google_viewer(url: str) -> Optional[str]:
    """The wrapped document URL for a docs.google.com viewer/gview page, else None."""
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return None
    if parsed.netloc != "docs.google.com" or not parsed.path.rstrip("/").endswith(("/gview", "/viewer")):
        return None
    inner = parse_qs(parsed.query).get("url", [None])[0]
    if not inner or not inner.lower().startswith(("http://", "https://")):
        return None
    return inner


def _extract_best_pdf_link(html_bytes: bytes, base_url: str) -> Optional[str]:
    """Compatibility wrapper for the former PDF-only HTML resolver."""
    links = extract_document_links(html_bytes, base_url)
    return links[0] if links else None


def _extract_pdf_in_subprocess(
    document_path, ocr_threshold, ocr_dpi, detect_legislative_formatting,
    max_ocr_workers, ocr_enabled=True, *, cancel_event: Optional[threading.Event] = None,
):
    """Inspect and extract behind the guard with one shared wall-clock budget.

    Admission and the optional crash recovery consume the same deadline.
    The async owner signals cancellation and waits for this thread to reap
    its child before releasing its tempfile or concurrency slot.
    """
    started = time.monotonic()
    try:
        timeout_seconds = extraction_timeout_for(document_path, cancel_event=cancel_event)
    except (GuardTimeout, GuardCrashed, GuardTaskError) as exc:
        raise ExtractionError(f"Document inspection failed: {exc}") from exc
    deadline = started + timeout_seconds
    formatting = detect_legislative_formatting
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExtractionError("Document extraction exhausted its shared deadline")
        try:
            return run_guarded(
                extract_document_file,
                (document_path, ocr_threshold, ocr_dpi, formatting, max_ocr_workers, ocr_enabled),
                timeout=remaining,
                rlimit_bytes=int(1.5 * 1024 * 1024 * 1024),
                cancel_event=cancel_event,
            )
        except GuardTimeout as exc:
            raise ExtractionError(
                f"Document extraction exhausted its {timeout_seconds:.0f}s "
                f"admission/execution budget: {exc}"
            ) from exc
        except GuardCrashed as exc:
            if attempt == 0 and formatting and document_path.lower().endswith(".pdf"):
                logger.warning(
                    "guarded PDF extraction crashed; retrying without legislative geometry",
                    exit_code=exc.exitcode,
                    remaining_timeout=max(0, deadline - time.monotonic()),
                )
                formatting = False
                continue
            raise ExtractionError(f"Document extraction subprocess crashed: {exc}") from exc
        except GuardTaskError as exc:
            raise ExtractionError(f"Document extraction failed: {exc} ({exc.error_type})") from exc


class AnalysisError(Exception):
    """Base exception for analysis errors"""
    pass


class AsyncAnalyzer:
    """
    Async LLM analysis orchestrator.

    Key Features:
    - Async PDF downloads (aiohttp, concurrent)
    - CPU-bound extraction in thread pool (non-blocking)
    - Concurrent batch processing

    Rate limiting is handled reactively by the summarizer via Gemini's retry instructions.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        metrics: Optional[MetricsCollector] = None,
        *,
        enable_llm: bool = True,
    ):
        """Initialize the async analyzer

        Args:
            api_key: Gemini API key (or uses environment variables)
            metrics: Metrics collector for LLM call tracking (uses NullMetrics if not provided)
            enable_llm: Construct the Gemini client. Extraction-only jobs set
                this false so they do not require an API key.
        """
        self.metrics = cast(MetricsCollector, metrics or NullMetrics())
        self.pdf_extractor = PdfExtractor(ocr_dpi=150)  # 150 DPI sufficient for meeting agendas
        self.summarizer = (
            GeminiSummarizer(api_key=api_key, metrics=self.metrics)
            if enable_llm
            else None
        )
        self.http_session: Optional[aiohttp.ClientSession] = None
        self._request_count = 0
        self._recycle_after = 100  # Recycle session after N requests to prevent memory accumulation
        self._recycle_lock = asyncio.Lock()  # Serialize recycle checks
        self._session_in_flight: Dict[aiohttp.ClientSession, int] = {}
        self._retired_sessions: set[aiohttp.ClientSession] = set()
        self._source_acquirer = DocumentSourceAcquirer(
            self._download_url_bytes,
            fetch_errors=(DocumentDownloadError,),
            corpus_getter=lambda: get_corpus(),
            metrics=self.metrics,
            metric_component="processor",
        )
        logger.info(
            "async analyzer initialized",
            pdf_extractor="pymupdf",
            summarizer="gemini" if enable_llm else "disabled"
        )

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session (lazy initialization)"""
        if self.http_session is None or self.http_session.closed:
            timeout = aiohttp.ClientTimeout(total=300, connect=30)  # 5min total, 30s connect
            self.http_session = aiohttp.ClientSession(
                timeout=timeout,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/pdf,application/octet-stream,*/*"
                }
            )
        return self.http_session

    async def close(self):
        """Close HTTP session (cleanup)"""
        async with self._recycle_lock:
            sessions = set(self._retired_sessions)
            sessions.update(self._session_in_flight)
            if self.http_session is not None:
                sessions.add(self.http_session)
            self.http_session = None
            self._retired_sessions.clear()
            self._session_in_flight.clear()
        for session in sessions:
            if not session.closed:
                await session.close()
        if sessions:
            logger.debug("http sessions closed", count=len(sessions))

    async def __aenter__(self):
        """Async context manager entry"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - ensures cleanup even on exception"""
        await self.close()
        return False  # Don't suppress exceptions

    async def _session_for_download(self) -> aiohttp.ClientSession:
        """Lease a session; retired sessions close after their final request."""
        close_after_unlock: Optional[aiohttp.ClientSession] = None
        async with self._recycle_lock:
            self._request_count += 1
            if self._request_count >= self._recycle_after:
                old_session = self.http_session
                self.http_session = None
                self._request_count = 0
                logger.info("http session rotating", after_requests=self._recycle_after)
                if old_session and not old_session.closed:
                    if self._session_in_flight.get(old_session, 0):
                        self._retired_sessions.add(old_session)
                    else:
                        close_after_unlock = old_session
            session = await self._get_session()
            self._session_in_flight[session] = (
                self._session_in_flight.get(session, 0) + 1
            )
        if close_after_unlock is not None:
            await close_after_unlock.close()
        return session

    async def _release_download_session(
        self, session: aiohttp.ClientSession
    ) -> None:
        close_after_unlock = False
        async with self._recycle_lock:
            remaining = self._session_in_flight.get(session, 0) - 1
            if remaining > 0:
                self._session_in_flight[session] = remaining
            else:
                self._session_in_flight.pop(session, None)
                if session in self._retired_sessions:
                    self._retired_sessions.remove(session)
                    close_after_unlock = True
        if close_after_unlock and not session.closed:
            await session.close()
            logger.debug("retired http session closed after final request")

    async def _sleep_download_retry(self, attempt: int, retry_after: Optional[float]) -> None:
        delay = min(30.0, retry_after if retry_after is not None else 2.0 ** attempt)
        await asyncio.sleep(max(0.0, delay))

    @staticmethod
    def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
        if not value:
            return None
        try:
            return max(0.0, min(float(value), 120.0))
        except (TypeError, ValueError):
            return None

    async def _get_following_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        request_kwargs: Dict[str, Any],
        max_hops: int = 6,
    ) -> aiohttp.ClientResponse:
        """GET with redirects followed here rather than by aiohttp.

        Each hop gets its own TLS decision and S3 virtual-host buckets with
        underscores are rewritten to path-style before we connect; aiohttp
        would otherwise carry the first hop's settings into a host it cannot
        verify (Granicus AgendaViewer -> granicus_production_attachments).
        """
        current = rewrite_s3_virtual_host(url)
        for _ in range(max_hops):
            kwargs = dict(request_kwargs, ssl=verify_tls_for_url(current), allow_redirects=False)
            resp = await session.get(current, **kwargs)
            location = resp.headers.get("Location")
            if resp.status in (301, 302, 303, 307, 308) and location:
                resp.release()
                current = rewrite_s3_virtual_host(urljoin(current, location))
                continue
            return resp
        safe_url = attachment_identity(url)
        raise DocumentDownloadError(
            f"Too many redirects downloading document from {safe_url}",
            document_url=safe_url,
        )

    async def _download_url_bytes(
        self,
        url: str,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> DocumentResponse:
        """Fetch or conditionally validate one URL with bounded retries."""
        safe_url = attachment_identity(url)
        # A host on a network that blocks the VPS downloads through the
        # residential tunnel's shared session, not this rotating direct one.
        tunneled = await routes_via_tunnel(url)
        session = (
            await AsyncSessionManager.get_session("documents", timeout_total=300, url=url)
            if tunneled
            else await self._session_for_download()
        )
        vendor = vendor_for_url(url)
        attempts = 3
        conditional_headers = {
            key: value
            for key, value in (
                ("If-None-Match", etag),
                ("If-Modified-Since", last_modified),
            )
            if value
        }
        try:
            for attempt in range(attempts):
                await get_rate_limiter().wait_if_needed(vendor, url)
                try:
                    request_kwargs: Dict[str, Any] = {}
                    if conditional_headers:
                        request_kwargs["headers"] = conditional_headers
                    resp = await self._get_following_redirects(
                        session, url, request_kwargs
                    )
                    async with resp:
                        response_url = str(getattr(resp, "url", url))
                        response_etag = resp.headers.get("ETag")
                        response_last_modified = resp.headers.get("Last-Modified")
                        if resp.status == 304 and conditional_headers:
                            return DocumentResponse(
                                data=None,
                                content_type=resp.headers.get("Content-Type", ""),
                                response_url=response_url,
                                etag=response_etag or etag,
                                last_modified=response_last_modified or last_modified,
                            )
                        if resp.status == 412 and conditional_headers:
                            # A validator can become invalid independently of
                            # the content. Retry once as a normal GET rather
                            # than treating the cached revision as authoritative.
                            conditional_headers = {}
                            logger.info(
                                "document validator rejected, retrying unconditionally",
                                url=safe_url[:120],
                            )
                            continue
                        if resp.status != 200:
                            error = DocumentDownloadError(
                                f"HTTP {resp.status} downloading document from {safe_url}",
                                document_url=safe_url,
                                status_code=resp.status,
                            )
                            if error.is_retryable and attempt < attempts - 1:
                                retry_after = self._retry_after_seconds(
                                    resp.headers.get("Retry-After")
                                )
                                logger.warning(
                                    "transient document response, retrying",
                                    url=safe_url[:120],
                                    status=resp.status,
                                    attempt=attempt + 1,
                                )
                                await self._sleep_download_retry(attempt, retry_after)
                                continue
                            raise error
                        content_length = int(resp.headers.get("Content-Length") or 0)
                        reservation = None
                        if content_length > config.DOWNLOAD_MEMORY_GATE_BYTES:
                            reservation = await reserve_memory_async(content_length * 2)
                        try:
                            raw_bytes = await resp.read()
                            if reservation is not None:
                                raw_bytes = ReservedBytes(raw_bytes, reservation)
                        except BaseException:
                            if reservation is not None:
                                reservation.release()
                            raise
                        content_type = resp.headers.get("Content-Type", "")
                        return DocumentResponse(
                            data=raw_bytes,
                            content_type=content_type,
                            response_url=response_url,
                            etag=response_etag,
                            last_modified=response_last_modified,
                        )
                except (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as e:
                    raise DocumentDownloadError(
                        f"TLS verification failed downloading document from {safe_url}",
                        document_url=safe_url,
                        retryable=False,
                        original_error=e,
                    ) from e
                except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError) as e:
                    if attempt < attempts - 1:
                        logger.warning(
                            "transient document download failure, retrying",
                            url=safe_url[:120],
                            error_type=type(e).__name__,
                            attempt=attempt + 1,
                        )
                        await self._sleep_download_retry(attempt, None)
                        continue
                    raise DocumentDownloadError(
                        f"Failed to download document from {safe_url}: {type(e).__name__}",
                        document_url=safe_url,
                        original_error=e,
                    ) from e
                except aiohttp.ClientError as e:
                    raise DocumentDownloadError(
                        f"Failed to download document from {safe_url}: {type(e).__name__}",
                        document_url=safe_url,
                        retryable=False,
                        original_error=e,
                    ) from e
        finally:
            if not tunneled:
                await self._release_download_session(session)
        raise DocumentDownloadError(
            f"Failed to download document from {safe_url}",
            document_url=safe_url,
        )

    async def _acquire_document_async(
        self,
        requested_url: str,
        source_url: str,
        banana: Optional[str],
        depth: int,
    ) -> DocumentArtifact:
        artifact = await self._source_acquirer.acquire(
            source_url,
            requested_url=requested_url,
            banana=banana,
        )

        if artifact.document_format is not DocumentFormat.HTML or depth >= 2:
            return artifact

        candidates = extract_document_links(artifact.data, artifact.source_url)
        # Some cities (seen on Granicus MinutesViewer for danville-ca and
        # sanleandro, not vendor-wide: bocaraton on the same product redirects
        # straight to the PDF) redirect to a Google Docs embed,
        # docs.google.com/gview?url=<pdf>. The embed page is a script shell
        # with no text or links; the document is the url param.
        embedded = _unwrap_google_viewer(artifact.source_url)
        if embedded and embedded not in candidates:
            candidates.insert(0, embedded)
        onbase_alt = None
        if "/Documents/ViewDocument/" in source_url:
            onbase_alt = source_url.replace(
                "/Documents/ViewDocument/", "/Documents/DownloadFileBytes/"
            )
        elif "/Documents/DownloadFileBytes/" in source_url:
            onbase_alt = source_url.replace(
                "/Documents/DownloadFileBytes/", "/Documents/ViewDocument/"
            )
        if onbase_alt and onbase_alt not in candidates:
            candidates.append(onbase_alt)

        transient_error: Optional[DocumentDownloadError] = None
        for candidate in candidates[:3]:
            try:
                resolved = await self._acquire_document_async(
                    requested_url, candidate, banana, depth + 1
                )
                if resolved.document_format is not DocumentFormat.HTML:
                    logger.info(
                        "html attachment page resolved to document",
                        original_url=attachment_identity(source_url)[:120],
                        resolved_url=resolved.source_identity[:120],
                        document_format=resolved.document_format.value,
                    )
                    return resolved
            except DocumentDownloadError as e:
                if e.is_retryable:
                    transient_error = e
                else:
                    logger.debug(
                        "document link was unavailable",
                        url=attachment_identity(candidate)[:120],
                        status=e.status_code,
                    )
        if transient_error is not None:
            raise transient_error
        return artifact

    async def acquire_document_async(
        self, url: str, banana: Optional[str] = None
    ) -> DocumentArtifact:
        """Acquire a typed artifact through the shared source boundary."""
        return await self._acquire_document_async(url, url, banana, 0)

    async def download_pdf_async(self, url: str, _depth: int = 0) -> bytes:
        """Compatibility byte download for document-only consumers."""
        artifact = (
            await self.acquire_document_async(url)
            if _depth == 0
            else await self._acquire_document_async(url, url, None, _depth)
        )
        if artifact.document_format is DocumentFormat.HTML:
            safe_url = attachment_identity(url)
            raise DocumentDownloadError(
                f"Attachment page contained no downloadable document: {safe_url[:120]}",
                document_url=safe_url,
                retryable=False,
            )
        return artifact.data

    async def extract_document_async(
        self, url: str, banana: Optional[str] = None, *, retry_incomplete: bool = False
    ) -> Dict[str, Any]:
        """Read available text; retry_incomplete explicitly retries partial OCR."""
        safe_url = attachment_identity(url)
        artifact = await self.acquire_document_async(url, banana=banana)
        corpus_store = get_corpus()

        if corpus_store:
            cached = await corpus_store.lookup_extraction(artifact.content_sha256)
            if retry_incomplete and cached and cached.get("extraction_incomplete"):
                cached = None
            if cached:
                await corpus_store.record_sighting(
                    artifact.content_sha256, artifact.source_url, banana
                )
                logger.info(
                    "extraction served from corpus",
                    url=safe_url[:100],
                    sha=artifact.content_sha256[:16],
                    chars=len(cached.get("text") or ""),
                )
                cached.update(
                    content_sha256=artifact.content_sha256,
                    corpus_persisted=True,
                    document_format=artifact.document_format.value,
                    source_url=artifact.source_identity,
                    from_corpus=True,
                )
                return cached

        # Hand the artifact over through a holder so this frame drops its
        # reference before the guarded child runs (see _extract_artifact).
        holder = [artifact]
        del artifact
        return await self._extract_artifact(holder, safe_url)

    async def extract_archived_async(self, source_url: str, *, ocr_enabled: bool = True) -> Dict[str, Any]:
        """Extract text for an archived original without contacting its origin.

        Acquisition revalidates stale originals against the government host;
        a text-only pass over bytes the corpus already holds has no reason to.
        ocr_enabled=False persists the text layer and records scanned pages as
        ocr_pending, leaving them to the OCR-owning path.
        """
        safe_url = attachment_identity(source_url)
        corpus_store = get_corpus()
        if corpus_store is None:
            raise ExtractionError("corpus unavailable", document_url=safe_url)
        original = await corpus_store.get_original_artifact_by_identity(source_url)
        if original is None:
            raise ExtractionError("no archived original", document_url=safe_url)
        holder = [make_artifact(
            requested_url=source_url,
            source_url=source_url,
            data=original.data,
            content_sha256=original.content_sha256,
            content_type=original.content_type,
            from_corpus=True,
            corpus_persisted=True,
        )]
        del original
        return await self._extract_artifact(holder, safe_url, ocr_enabled=ocr_enabled)

    async def _extract_artifact(
        self, holder: List[DocumentArtifact], safe_url: str, *, ocr_enabled: bool = True
    ) -> Dict[str, Any]:
        """Extract and persist one acquired artifact, taking ownership of its bytes."""
        artifact = holder.pop()
        corpus_store = get_corpus()
        content_sha256 = artifact.content_sha256
        document_format = artifact.document_format
        source_identity = artifact.source_identity
        temporary_suffix = artifact.suffix

        if document_format is DocumentFormat.HTML:
            html_bytes = artifact.data
            del artifact
            text = await asyncio.to_thread(sanitize_html_text, html_bytes)
            del html_bytes
            if not text:
                raise ExtractionError(
                    f"HTML attachment page contained no usable text: {safe_url[:100]}",
                    document_url=safe_url,
                    document_type="html",
                )
            result: Dict[str, Any] = {
                "success": True,
                "text": text,
                "method": "html_sanitized",
                "page_count": 0,
                "ocr_pages": 0,
                "extraction_time": 0.0,
            }
        else:
            fd, document_path = tempfile.mkstemp(suffix=temporary_suffix)
            try:
                with os.fdopen(fd, "wb") as temporary:
                    temporary.write(artifact.data)
                # The guarded child reopens the tempfile. Retaining the immutable
                # artifact here would keep a second full document copy resident
                # in the parent for the child's entire lifetime.
                del artifact
                result = await run_guarded_thread(
                    _extract_pdf_in_subprocess,
                    document_path,
                    self.pdf_extractor.ocr_threshold,
                    self.pdf_extractor.ocr_dpi,
                    self.pdf_extractor.detect_legislative_formatting,
                    self.pdf_extractor.max_ocr_workers,
                    ocr_enabled,
                )
            finally:
                try:
                    os.unlink(document_path)
                except OSError:
                    pass

        if not result.get("success"):
            raise ExtractionError(
                f"Document extraction failed: {result.get('error', 'Unknown error')}"
            )

        corpus_persisted = False
        if corpus_store:
            corpus_persisted = await corpus_store.persist_extraction(
                content_sha256, result
            )
        result["extraction_incomplete"] = bool(
            result.get("ocr_pending") or result.get("ocr_pending_pages")
            or str(result.get("method") or "").endswith("-partial")
        )
        result.update(
            content_sha256=content_sha256,
            corpus_persisted=corpus_persisted,
            document_format=document_format.value,
            source_url=source_identity,
        )
        logger.debug(
            "document extracted",
            url=safe_url,
            document_format=document_format.value,
            pages=result.get("page_count", 0),
        )
        return result

    async def extract_pdf_async(self, url: str, banana: Optional[str] = None) -> Dict[str, Any]:
        """Compatibility adapter for callers migrating to typed artifacts."""
        return await self.extract_document_async(url, banana=banana)

    async def process_agenda_with_cache_async(self, meeting_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Main entry point - process agenda with caching (async version).

        Args:
            meeting_data: Dictionary with packet_url, city_banana, etc.

        Returns:
            Dictionary with summary, processing_time, cached flag, etc.
        """
        packet_url = meeting_data.get("packet_url")
        if not packet_url:
            return {"success": False, "error": "No packet_url provided"}

        city_banana = meeting_data.get("city_banana", "unknown")

        # Process with Gemini
        logger.info("processing meeting", city=city_banana)
        start_time = time.time()

        try:
            # Process the agenda (returns summary, method, participation)
            summary, method, participation = await self.process_agenda_async(
                packet_url, banana=meeting_data.get("city_banana"),
                civic_context_text=meeting_data.get("civic_context", "")
            )

            processing_time = time.time() - start_time
            meeting_id = meeting_data.get("meeting_id")

            logger.info("processing success", city=city_banana, duration_seconds=round(processing_time, 1))

            return {
                "success": True,
                "summary": summary,
                "processing_time": processing_time,
                "processing_method": method,
                "participation": participation,
                "cached": False,
                "meeting_id": meeting_id,
            }

        except LLMAccountError:
            raise
        except Exception as e:
            processing_time = time.time() - start_time
            logger.error(
                "processing failed",
                city=city_banana,
                error=str(e),
                error_type=type(e).__name__,
                duration_seconds=round(processing_time, 1)
            )
            return {
                "success": False,
                "error": str(e),
                "processing_time": processing_time,
                "cached": False,
            }

    async def process_agenda_async(self, url: str, banana: Optional[str] = None, civic_context_text: str = "") -> Tuple[str, str, Optional[Dict[str, Any]]]:
        """
        Process agenda using PyMuPDF + Gemini (async, fail fast approach).

        Args:
            url: PDF URL
            banana: Jurisdiction for corpus provenance

        Returns:
            Tuple of (summary, method_used, participation_info)

        Raises:
            AnalysisError: If processing fails
        """
        summarizer = self.summarizer
        if summarizer is None:
            raise AnalysisError("LLM processing is disabled for this analyzer")

        try:
            # Extract PDF text (async download + thread pool extraction)
            result = await self.extract_document_async(url, banana=banana)

            if result.get("success") and result.get("text"):
                extracted_text = text_for_analysis(result)

                # Parse participation info BEFORE AI summarization
                participation = parse_participation_info(extracted_text)
                if participation:
                    logger.debug("extracted participation info", fields=list(participation.model_dump(exclude_none=True).keys()))

                prepared = await summarizer.prepare_document_input(
                    kind="meeting",
                    text=civic_context_text + "\n\n" + extracted_text,
                    documents=[
                        {"name": "Application context", "text": civic_context_text, "document_format": "text"},
                        {
                            "name": result.get("source_url") or url,
                            "text": extracted_text,
                            "content_sha256": result.get("content_sha256"),
                            "source_url": result.get("source_url") or url,
                            "page_count": result.get("page_count"),
                            "document_format": result.get("document_format"),
                        }
                    ],
                    request_id=url,
                )
                preflight_failure = prepared.get("_batch_preflight_failure")
                if preflight_failure:
                    raise LLMError(
                        str(preflight_failure.get("error") or "Document input preflight failed"),
                        model=summarizer.primary_model,
                        prompt_type="meeting_fallback",
                    )
                model_text = prepared["_model_text"]

                # Summarize meeting (Gemini SDK is sync, run in thread pool)
                # Rate limiting handled reactively by summarizer via Gemini's retry instructions
                # 5 min timeout - summarizer has internal 3 min retry budget
                try:
                    summary = await asyncio.wait_for(
                        run_llm_call(
                            summarizer.summarize_meeting,
                            model_text,
                        ),
                        timeout=300
                    )
                except asyncio.TimeoutError:
                    logger.error("LLM summarization timed out after 5 minutes", url=url[:100])
                    raise LLMError("LLM summarization timed out after 5 minutes", model="gemini", prompt_type="meeting")

                logger.info("agenda processing success", url=url)

                participation_dict = participation.model_dump() if participation else None
                return summary, "pymupdf_gemini", participation_dict
            else:
                logger.warning("no text extracted or poor quality", url=url)

        except LLMAccountError:
            raise
        except (ExtractionError, LLMError, OSError, IOError) as e:
            logger.warning("processing failed", url=url, error=str(e), error_type=type(e).__name__)

        # Fail fast
        logger.error("analysis rejected", url=url)
        raise AnalysisError(
            "Document analysis failed. "
            "This PDF may be scanned or have complex formatting."
        )

    async def process_batch_items_async(
        self,
        item_requests: List[Dict[str, Any]],
        shared_context: Optional[str] = None,
        meeting_id: Optional[str] = None
    ) -> AsyncIterator[List[Dict[str, Any]]]:
        """
        Process multiple agenda items concurrently, yielding each result as it
        completes (streaming).

        Items run through an LLM_CONCURRENCY-bounded semaphore; each finished
        item is yielded immediately rather than waiting for the slowest sibling.
        Callers see steady DB writes instead of a final bulk dump, and a slow
        Gemini call only delays its own item -- siblings keep flowing.

        Args:
            item_requests: List of dicts with structure:
                [{
                    'item_id': str,
                    'title': str,
                    'text': str,
                    'sequence': int,
                    'page_count': int or None
                }, ...]
            shared_context: Optional meeting-level shared document context
            meeting_id: Optional meeting ID (for cache naming)

        Yields:
            Single-item chunks [{...}] as each item finishes, in completion
            order (NOT input order). Each item dict has:
                'item_id': str
                'success': bool
                'summary': str (if success)
                'topics': List[str] (if success)
                'error': str (if not success)
        """
        if not item_requests:
            return

        summarizer = self.summarizer
        if summarizer is None:
            raise AnalysisError("LLM processing is disabled for this analyzer")

        shared_context = limit_shared_context(shared_context)

        logger.info(
            "processing batch items async",
            count=len(item_requests),
            concurrent=True,
        )

        async def process_item(item: Dict[str, Any]) -> Dict[str, Any]:
            """Process single item with timeout."""
            try:
                title = limit_item_title(item.get("title", ""))
                page_count = item.get("page_count")

                prepared = await summarizer.prepare_document_input(
                    kind="item",
                    title=title,
                    text=item.get("text", ""),
                    documents=item.get("documents") or [],
                    shared_context=shared_context,
                    request_id=str(item.get("item_id") or ""),
                )
                preflight_failure = prepared.get("_batch_preflight_failure")
                if preflight_failure:
                    raise LLMError(
                        str(preflight_failure.get("error") or "Document input preflight failed"),
                        model=summarizer.primary_model,
                        prompt_type="item_unified",
                    )
                text = prepared["_model_text"]

                # Summarize item (Gemini SDK is sync, run in thread pool).
                # SDK now has its own 300s http timeout matching this wait_for,
                # so a real stall cancels the socket and frees the thread
                # instead of leaking it past the async-layer cancellation.
                summary, topics = await asyncio.wait_for(
                    run_llm_call(
                        summarizer.summarize_item,
                        title,
                        text,
                        page_count,
                    ),
                    timeout=300,
                )

                return {
                    "item_id": item["item_id"],
                    "success": True,
                    "summary": summary,
                    "topics": topics,
                }

            except asyncio.TimeoutError:
                logger.error(
                    "item summarization timed out after 5 minutes",
                    item_id=item.get("item_id"),
                    title=item.get("title", "")[:50],
                )
                return {
                    "item_id": item["item_id"],
                    "success": False,
                    "error": "LLM summarization timed out after 5 minutes",
                }

            except LLMAccountError:
                raise
            except Exception as e:
                logger.error(
                    "item processing failed",
                    item_id=item.get("item_id"),
                    error=str(e),
                    error_type=type(e).__name__,
                )
                return {
                    "item_id": item["item_id"],
                    "success": False,
                    "error": str(e),
                }

        concurrency = config.LLM_CONCURRENCY
        semaphore = asyncio.Semaphore(concurrency)

        async def process_with_limit(item: Dict[str, Any]) -> Dict[str, Any]:
            async with semaphore:
                return await process_item(item)

        # Fan out all tasks up-front; semaphore caps in-flight at LLM_CONCURRENCY.
        # asyncio.as_completed yields each task's result the moment it lands,
        # giving the caller a steady stream of completions to write to the DB.
        tasks = [asyncio.create_task(process_with_limit(item)) for item in item_requests]
        success_count = 0
        try:
            for finished in asyncio.as_completed(tasks):
                try:
                    result = await finished
                except LLMAccountError:
                    raise
                except Exception as e:
                    # process_item already swallows expected exceptions; this
                    # only catches truly unexpected ones (e.g., CancelledError
                    # bubbling up). Yield a synthetic failure rather than
                    # losing the item silently.
                    logger.error("unexpected task exception", error=str(e), error_type=type(e).__name__)
                    yield [{"item_id": "unknown", "success": False, "error": str(e)}]
                    continue
                if result["success"]:
                    success_count += 1
                yield [result]
        finally:
            # If the consumer breaks out (e.g., shutdown), make sure no tasks
            # keep running in the background holding semaphore slots or LLM
            # connections.
            for t in tasks:
                if not t.done():
                    t.cancel()

        logger.info(
            "batch processing complete",
            success=success_count,
            total=len(item_requests),
            concurrency=concurrency,
        )
