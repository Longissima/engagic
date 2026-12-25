"""Pipeline Fetcher - City sync and vendor routing"""

import asyncio
import ctypes
import gc
import os
import sys
import time
import random
from datetime import datetime
from typing import Dict, List, Optional, Set, Tuple
from dataclasses import dataclass
from enum import Enum

import aiohttp
from asyncpg.exceptions import DeadlockDetectedError, SerializationError

from database.db_postgres import Database
from database.models import Jurisdiction
from database.repositories_async.jurisdictions import JurisdictionSyncStats
from exceptions import VendorBotWallError, VendorError
from vendors.adapters.base_adapter_async import FetchResult
from vendors.adapters.parsers.router import seed_city_hints
from vendors.factory import get_async_adapter, VENDOR_ADAPTERS
from vendors.network_routes import tunnel_listening
from vendors.rate_limiter_async import get_rate_limiter
from config import config, get_logger
from pipeline.protocols import MetricsCollector, NullMetrics
from pipeline.orchestrators import MeetingSyncOrchestrator
from pipeline.orchestrators.meeting_sync import meeting_has_incomplete_sources

logger = get_logger(__name__).bind(component="fetcher")

# Concurrent cities per vendor - balances throughput vs vendor politeness.
# Legistar dominates the long tail (~30 cities, 4 req/matter), so this is mainly
# its dial. 8 stays under the legistar rate limiter's 12 slots (rate_limiter_async.py).
CITY_SYNC_CONCURRENCY = max(1, int(os.getenv("ENGAGIC_CITY_SYNC_CONCURRENCY", "8")))

try:
    _LIBC = ctypes.CDLL("libc.so.6")
    _LIBC.malloc_trim(0)
except Exception:
    _LIBC = None


def _reclaim_process_memory() -> None:
    """Flush PyMuPDF's global C store and release freed glibc heap pages."""
    fitz_mod = sys.modules.get("fitz")
    if fitz_mod is not None:
        try:
            fitz_mod.TOOLS.store_shrink(100)
        except Exception:
            pass
    gc.collect()
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception:
            pass


# A targeted sync covers [start, end) midnight dates instead of the default
# window. Set by the pulse watcher when a change signal says which meeting
# dates moved; never used by the sweep.
DateRange = Tuple[datetime, datetime]


async def _fetch_for_sync(adapter, city: Jurisdiction, date_range: Optional[DateRange]) -> FetchResult:
    """Default window, or the targeted range when the adapter has verified
    explicit-range support (the originals-archive path); otherwise the
    default window, so a hint never narrows an adapter that would ignore it."""
    if date_range is not None and adapter.ORIGINALS_ARCHIVE_SUPPORTED:
        logger.info("targeted sync range", city=city.banana, vendor=adapter.vendor,
                    start=date_range[0].date().isoformat(), end=date_range[1].date().isoformat())
        return await adapter.fetch_meetings(start=date_range[0], end=date_range[1])
    return await adapter.fetch_meetings()


class SyncStatus(Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    # The transport it needed (the residential tunnel) was down: nothing is known about
    # the jurisdiction, so it is retried when the transport returns and never backs off.
    DEFERRED = "deferred"


# A deferred jurisdiction keeps its failure count and is retried on this fixed delay by
# pulse and the sweep; the tunnel probe (vendors/network_routes.tunnel_listening) decides
# whether the next attempt runs or defers again.
DEFERRED_RETRY_SECONDS = 300


async def _defer_if_tunnel_down(result: "SyncResult", adapter) -> "SyncResult":
    """A failed sync whose adapter needed the residential tunnel, while the tunnel is
    down, says nothing about the jurisdiction: defer it. Judged from the tunnel itself,
    not the error text, since adapters wrap connection failures in their own errors
    (CivicPlus reports 'agenda discovery failed transiently'). Until 2026-12-09 each
    outage pushed every tunneled jurisdiction toward the 6h retry ceiling."""
    if result.status is SyncStatus.FAILED and adapter.used_tunnel and not await tunnel_listening(force=True):
        result.status = SyncStatus.DEFERRED
        logger.warning("sync deferred: residential tunnel down", city=result.city_banana)
    return result


@dataclass
class SyncResult:
    city_banana: str
    status: SyncStatus
    meetings_found: int = 0
    meetings_processed: int = 0
    meetings_skipped: int = 0
    items_stored: int = 0
    duration_seconds: float = 0.0
    error_message: Optional[str] = None


# Terminal-status precedence when merging primary + extra vendor passes.
# COMPLETED wins over SKIPPED (extras missing adapter shouldn't mask a good primary);
# FAILED is sticky (any failed pass degrades the aggregate). PENDING/IN_PROGRESS
# shouldn't appear in merged results but rank lowest for safety.
_STATUS_SEVERITY = {
    SyncStatus.CANCELLED: 5,
    SyncStatus.FAILED: 4,
    SyncStatus.DEFERRED: 3,
    SyncStatus.COMPLETED: 2,
    SyncStatus.SKIPPED: 1,
    SyncStatus.IN_PROGRESS: 0,
    SyncStatus.PENDING: 0,
}


def _merge_sync_results(primary: SyncResult, extra: SyncResult) -> SyncResult:
    """Sum counts across two passes for the same banana; pick worst status."""
    winner = extra if _STATUS_SEVERITY[extra.status] > _STATUS_SEVERITY[primary.status] else primary
    return SyncResult(
        city_banana=primary.city_banana,
        status=winner.status,
        meetings_found=primary.meetings_found + extra.meetings_found,
        meetings_processed=primary.meetings_processed + extra.meetings_processed,
        meetings_skipped=primary.meetings_skipped + extra.meetings_skipped,
        items_stored=primary.items_stored + extra.items_stored,
        duration_seconds=primary.duration_seconds + extra.duration_seconds,
        error_message=winner.error_message,
    )


class Fetcher:
    """City sync and meeting fetching orchestrator"""

    def __init__(self, db: Database, metrics: Optional[MetricsCollector] = None):
        self.db = db
        self.metrics = metrics or NullMetrics()
        # Shared with adapter `_request` -- per-vendor delays are enforced once
        # per request, not once per city, so the same limiter coordinates both.
        self.rate_limiter = get_rate_limiter()
        self.failed_cities: Set[str] = set()
        # Use asyncio.Event for proper async-safe shutdown signaling
        self._shutdown_event = asyncio.Event()
        self._running = True
        self.meeting_sync = MeetingSyncOrchestrator(db)
        self._chunker_hints_seeded = False
        self._chunker_hints_lock = asyncio.Lock()

    async def _ensure_chunker_hints(self) -> None:
        """Seed the router's sticky per-city rungs from persisted audits.

        Once per Fetcher lifetime on success; a failed read retries on the
        next sync run instead of leaving hints cold until restart. Guarded by
        an asyncio.Lock so parallel vendor lanes do not thundering-herd the
        600MB queue table simultaneously at startup.
        """
        if self._chunker_hints_seeded:
            return
        async with self._chunker_hints_lock:
            if self._chunker_hints_seeded:
                return
            try:
                rows = await self.db.queue.get_chunker_hints()
                count = seed_city_hints(rows)
                self._chunker_hints_seeded = True
                if count:
                    logger.info("seeded chunker routing hints", count=count)
            except Exception as e:
                logger.warning("chunker hint seeding failed, will retry next sync", error=str(e))

    @property
    def is_running(self) -> bool:
        """Thread-safe running state check"""
        return self._running and not self._shutdown_event.is_set()

    @is_running.setter
    def is_running(self, value: bool):
        """Set running state (triggers shutdown event if False)"""
        self._running = value
        if not value:
            self._shutdown_event.set()
        else:
            self._shutdown_event.clear()

    async def sync_cities(
        self,
        city_bananas: List[str],
        *,
        ranges: Optional[Dict[str, DateRange]] = None,
        vendor_filter: Optional[str] = None,
    ) -> List[SyncResult]:
        """Canonical sync path. Sync the given jurisdictions.

        Vendor-grouped parallel: each vendor's cities run with
        CITY_SYNC_CONCURRENCY parallelism; vendor batches themselves run in
        parallel since the per-vendor rate limiter already serializes traffic
        to each vendor's infra. Within a vendor, high-activity / stale cities
        sync first so partial runs prioritize useful work.

        Result order is NOT preserved.
        """
        start_time = time.time()
        self.failed_cities.clear()
        await self._ensure_chunker_hints()

        city_map = await self.db.jurisdictions.get_cities_by_bananas(
            list(dict.fromkeys(city_bananas))
        )
        cities: List[Jurisdiction] = []
        results: List[SyncResult] = []
        for banana in dict.fromkeys(city_bananas):
            city = city_map.get(banana)
            if not city:
                logger.warning("city not found", banana=banana)
                results.append(SyncResult(city_banana=banana, status=SyncStatus.FAILED, error_message="City not found in database"))
                continue
            cities.append(city)

        by_vendor: Dict[str, List[Jurisdiction]] = {}
        for city in cities:
            lane_vendor = vendor_filter or city.vendor
            if lane_vendor not in VENDOR_ADAPTERS:
                logger.debug(
                    "skipping city - no adapter",
                    banana=city.banana,
                    vendor=lane_vendor,
                )
                results.append(SyncResult(city_banana=city.banana, status=SyncStatus.SKIPPED, error_message=f"No adapter for vendor {lane_vendor}"))
                continue
            by_vendor.setdefault(lane_vendor, []).append(city)

        sync_stats = await self.db.jurisdictions.get_city_sync_stats(
            list(dict.fromkeys(city.banana for city in cities))
        )

        total_supported = sum(len(v) for v in by_vendor.values())
        logger.info(
            "vendor-parallel sync",
            vendor_count=len(by_vendor),
            cities=total_supported,
            concurrency_per_vendor=CITY_SYNC_CONCURRENCY,
        )

        async def sync_vendor_batch(vendor: str, vendor_cities: List[Jurisdiction]) -> List[SyncResult]:
            sorted_cities = await self._prioritize_cities(
                vendor_cities, sync_stats
            )
            sem = asyncio.Semaphore(CITY_SYNC_CONCURRENCY)

            async def sync_one(city: Jurisdiction) -> Optional[SyncResult]:
                if not self.is_running:
                    return None
                async with sem:
                    if not self.is_running:
                        return None
                    city_start = time.time()
                    try:
                        result = await self._sync_city_with_retry(
                            city,
                            date_range=(ranges or {}).get(city.banana),
                            vendor_filter=vendor_filter,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # A database/integration bug used to be returned by
                        # gather as a bare exception, logged, and omitted from
                        # results entirely. Preserve one terminal result per
                        # attempted city so operators can reconcile a run.
                        result = SyncResult(
                            city_banana=city.banana,
                            status=SyncStatus.FAILED,
                            duration_seconds=time.time() - city_start,
                            error_message=(
                                f"Unexpected {type(e).__name__}: {e}"
                            ),
                        )
                        self.metrics.vendor_requests.labels(
                            vendor=vendor, status="unexpected_error"
                        ).inc()
                        self.metrics.record_error("fetcher", e)
                        logger.exception(
                            "unexpected sync exception",
                            vendor=vendor,
                            city=city.banana,
                            error=str(e),
                        )
                    logger.info("sync completed", city=city.banana, status=result.status.value)
                    if result.status == SyncStatus.FAILED:
                        self.failed_cities.add(city.banana)
                    return result

            raw = await asyncio.gather(*[sync_one(c) for c in sorted_cities])
            return [result for result in raw if result is not None]

        vendor_batches = await asyncio.gather(
            *[sync_vendor_batch(v, cs) for v, cs in by_vendor.items()],
        )
        for batch in vendor_batches:
            results.extend(batch)

        total_meetings = sum(r.meetings_found for r in results)
        total_processed = sum(r.meetings_processed for r in results)
        duration = time.time() - start_time
        logger.info(
            "sync complete",
            duration_seconds=round(duration, 1),
            meetings_found=total_meetings,
            meetings_processed=total_processed,
            cities_failed=len(self.failed_cities),
        )
        if self.failed_cities:
            logger.warning("cities failed during sync", failed_cities=sorted(self.failed_cities))

        _reclaim_process_memory()
        return results

    async def sync_city(self, city_banana: str) -> SyncResult:
        """Sync a single city by city_banana."""
        city = await self.db.jurisdictions.get_city(banana=city_banana)
        if not city:
            return SyncResult(city_banana=city_banana, status=SyncStatus.FAILED, error_message="City not found")
        return await self._sync_city_with_retry(city)

    async def _sync_city(
        self,
        city: Jurisdiction,
        *,
        max_retries: int = 3,
        date_range: Optional[DateRange] = None,
        vendor_filter: Optional[str] = None,
    ) -> SyncResult:
        """Sync a city across its primary vendor and any extra_vendors.

        When `vendor_filter` is set (by a per-vendor sweep lane), only matching
        vendor streams run so each lane stays independent without double-syncing.
        Primary runs first; extras run sequentially afterward (rate-limited per vendor).
        All streams key off the same banana, so meetings/matters/items merge naturally.
        The aggregate SyncResult sums counts; status degrades to FAILED if any pass failed
        and primary succeeded (full failure keeps FAILED from primary)."""
        if vendor_filter is not None:
            streams: List[Tuple[str, str]] = []
            if city.vendor == vendor_filter and city.slug:
                streams.append((city.vendor, city.slug))
            for extra in city.extra_vendors or []:
                ev_vendor, ev_slug = extra.get("vendor"), extra.get("slug")
                if ev_vendor == vendor_filter and ev_slug:
                    streams.append((ev_vendor, ev_slug))
            if not streams:
                return SyncResult(
                    city_banana=city.banana,
                    status=SyncStatus.SKIPPED,
                    error_message=f"No configured stream for vendor {vendor_filter}",
                )
            aggregate: Optional[SyncResult] = None
            for stream_vendor, stream_slug in streams:
                if not self.is_running:
                    return SyncResult(
                        city_banana=city.banana,
                        status=SyncStatus.CANCELLED,
                        error_message="Sync interrupted before all vendor streams completed",
                    )
                res = await self._sync_vendor_with_retry(
                    city,
                    stream_vendor,
                    stream_slug,
                    max_retries=max_retries,
                    date_range=date_range if stream_vendor == city.vendor else None,
                )
                aggregate = res if aggregate is None else _merge_sync_results(aggregate, res)
            assert aggregate is not None
            return aggregate

        if not city.vendor:
            return SyncResult(city_banana=city.banana, status=SyncStatus.SKIPPED,
                              error_message="No vendor configured")

        aggregate = await self._sync_vendor_with_retry(
            city,
            city.vendor,
            city.slug,
            max_retries=max_retries,
            date_range=date_range,
        )

        # A targeted sync answers a primary-vendor signal; extra vendor
        # streams keep their own cadence through the sweep.
        extras = city.extra_vendors or []
        if not extras or date_range is not None:
            return aggregate

        for extra in extras:
            if not self.is_running:
                aggregate.status = SyncStatus.CANCELLED
                aggregate.error_message = (
                    "Sync interrupted before all vendor streams completed"
                )
                return aggregate
            vendor, slug = extra.get("vendor"), extra.get("slug")
            if not vendor or not slug:
                logger.warning("malformed extra_vendor", city=city.banana, extra=extra)
                continue

            # Per-request gating in adapter `_request` handles vendor delay
            extra_result = await self._sync_vendor_with_retry(
                city,
                vendor,
                slug,
                max_retries=max_retries,
            )
            aggregate = _merge_sync_results(aggregate, extra_result)

        return aggregate

    async def _sync_with_vendor(
        self,
        city: Jurisdiction,
        vendor: str,
        slug: str,
        *,
        date_range: Optional[DateRange] = None,
    ) -> SyncResult:
        """Single-vendor sync pass for a city. One adapter, one fetch, store all meetings."""
        result = SyncResult(city_banana=city.banana, status=SyncStatus.PENDING)
        start_time = time.time()

        kwargs = {}
        if vendor == "legistar" and slug == "nyc":
            kwargs["api_token"] = config.NYC_LEGISTAR_TOKEN

        try:
            adapter = get_async_adapter(vendor, slug, **kwargs)
            # Corpus provenance: adapters only know (vendor, slug); stamp the
            # jurisdiction so archived bytes record which government they're from.
            adapter.banana = city.banana
            if hasattr(adapter, "bind_dockets_repo"):
                adapter.bind_dockets_repo(self.db.dockets)
        except (VendorError, ValueError) as e:
            result.status = SyncStatus.SKIPPED
            result.error_message = str(e)
            logger.warning("adapter init failed", city=city.banana, vendor=vendor, slug=slug, error=str(e))
            self.metrics.record_error("vendor", e)
            return result

        try:
            logger.info("starting sync", city=city.banana, vendor=vendor, slug=slug)
            result.status = SyncStatus.IN_PROGRESS
            if adapter.LISTING_FINGERPRINT_VERSION is not None:
                adapter.known_listings = await self.db.meetings.listing_fingerprints(city.banana)

            try:
                fetch_result: FetchResult = await _fetch_for_sync(adapter, city, date_range)
            except (VendorError, ValueError, KeyError) as e:
                logger.error("error fetching meetings", city=city.banana, vendor=vendor, error=str(e))
                result.status = SyncStatus.FAILED
                result.error_message = str(e)
                self.metrics.vendor_requests.labels(vendor=vendor, status='error').inc()
                self.metrics.record_error('vendor', e)
                return await _defer_if_tunnel_down(result, adapter)

            if not fetch_result.success:
                logger.error(
                    "adapter fetch failed",
                    city=city.banana,
                    vendor=vendor,
                    error=fetch_result.error,
                    error_type=fetch_result.error_type
                )
                if fetch_result.error_type == VendorBotWallError.__name__:
                    # Surface the bot wall to the retry loop, which must not retry it.
                    raise VendorBotWallError(fetch_result.error or "bot wall", vendor=vendor,
                                             city_slug=city.slug)
                result.status = SyncStatus.FAILED
                result.error_message = f"Adapter failed: {fetch_result.error}"
                self.metrics.vendor_requests.labels(vendor=vendor, status='adapter_error').inc()
                return await _defer_if_tunnel_down(result, adapter)

            all_meetings = fetch_result.meetings
            activation_pending = bool(all_meetings) and not (
                await self.db.meetings.has_meetings_for_city(city.banana)
            )
            total_items = sum(len(m.get("items", [])) for m in all_meetings)
            total_matters = sum(1 for m in all_meetings for item in m.get("items", []) if item.get("matter_file") or item.get("matter_id"))

            result.meetings_found = len(all_meetings)
            logger.info("found meetings for city", city=city.banana, vendor=vendor, meeting_count=len(all_meetings), total_items=total_items, matters_with_tracking=total_matters)

            processed_count = 0
            items_stored_count = 0
            matters_tracked_count = 0
            matters_duplicate_count = 0
            skipped_meetings = 0
            unchanged_meetings = 0
            interrupted = False
            stored_meeting_ids: List[str] = []
            settled_candidates: List[Tuple[str, str, Dict]] = []

            logger.info("storing meetings", city=city.banana, vendor=vendor, meeting_count=len(all_meetings))
            for i, meeting_dict in enumerate(all_meetings):
                if (i + 1) % 10 == 0:
                    logger.info("storage progress", city=city.banana, progress=i + 1, total=len(all_meetings))

                if not self.is_running:
                    logger.warning("processing stopped - is_running flag is false")
                    interrupted = True
                    break

                if meeting_dict.get("listing_unchanged"):
                    # Its listing is exactly what a clean sync stored: the
                    # adapter skipped enrichment, so there is nothing to write.
                    unchanged_meetings += 1
                    continue

                stored_meeting, storage_stats = await self.meeting_sync.sync_meeting(
                    meeting_dict,
                    city,
                    check_city_activation=activation_pending,
                    source_pages=adapter.source_pages,
                )
                if storage_stats.get("activation_checked"):
                    activation_pending = False
                if not stored_meeting:
                    if storage_stats.get('meetings_skipped', 0):
                        skipped_meetings += 1
                        logger.warning("skipped meeting", meeting_title=storage_stats.get('skipped_title') or meeting_dict.get("title", "Unknown"), reason=storage_stats.get('skip_reason') or 'unknown')
                    continue

                processed_count += 1
                stored_meeting_ids.append(stored_meeting.id)
                if meeting_dict.get("listing_fingerprint"):
                    settled_candidates.append((stored_meeting.id, meeting_dict["listing_fingerprint"], meeting_dict))
                items_stored_count += storage_stats.get('items_stored', 0)
                matters_tracked_count += storage_stats.get('matters_tracked', 0)
                matters_duplicate_count += storage_stats.get('matters_duplicate', 0)

            if not interrupted:
                # Stage 1: the original of everything these meetings name,
                # through this adapter's rate-limited transport. A passenger:
                # archival trouble never changes the sync's outcome, but
                # meetings whose originals hit budget or failed transiently
                # stay unfingerprinted so the next sync drains/retries them.
                incomplete_archive_ids: Set[str] = set()
                archival_ok = False
                try:
                    await self.meeting_sync.archive_sources(
                        [m for m in all_meetings if not m.get("listing_unchanged")],
                        city,
                        adapter,
                        incomplete_identities=incomplete_archive_ids,
                    )
                    # What was just archived now resolves for these meetings' items.
                    await self.db.document_blobs.refresh_meeting_documents(stored_meeting_ids)
                    archival_ok = True
                except Exception as e:
                    logger.warning("sync archival failed", city=city.banana, vendor=vendor,
                                   error=str(e), error_type=type(e).__name__)
                if archival_ok:
                    settled_listings = [
                        (meeting_id, fingerprint)
                        for meeting_id, fingerprint, meeting_dict in settled_candidates
                        if not meeting_has_incomplete_sources(meeting_dict, incomplete_archive_ids)
                    ]
                    await self.db.meetings.set_listing_fingerprints(settled_listings)

            if interrupted:
                result.meetings_processed = processed_count
                result.meetings_skipped = skipped_meetings
                result.items_stored = items_stored_count
                result.status = SyncStatus.CANCELLED
                result.error_message = "Sync interrupted before all meetings were stored"
                result.duration_seconds = time.time() - start_time
                self.metrics.vendor_requests.labels(
                    vendor=vendor, status="interrupted"
                ).inc()
                return result

            result.meetings_processed = processed_count
            result.meetings_skipped = skipped_meetings
            result.items_stored = items_stored_count
            result.status = SyncStatus.COMPLETED
            result.duration_seconds = time.time() - start_time

            self.metrics.vendor_requests.labels(vendor=vendor, status='success').inc()
            self.metrics.meetings_synced.labels(city=city.banana, vendor=vendor).inc(processed_count)
            self.metrics.items_extracted.labels(city=city.banana, vendor=vendor).inc(items_stored_count)
            self.metrics.matters_tracked.labels(city=city.banana).inc(matters_tracked_count)

            logger.info("sync complete", city=city.banana, vendor=vendor, meetings=processed_count, skipped_meetings=skipped_meetings, unchanged_meetings=unchanged_meetings, items=items_stored_count, new_matters=matters_tracked_count, duplicate_matters=matters_duplicate_count, duration_seconds=round(result.duration_seconds, 1))

        except (VendorError, asyncio.TimeoutError, aiohttp.ClientError) as e:
            result.status = SyncStatus.FAILED
            result.error_message = str(e)
            result.duration_seconds = time.time() - start_time
            self.metrics.vendor_requests.labels(vendor=vendor, status='error').inc()
            self.metrics.record_error(component="fetcher", error=e)
            logger.error("sync failed", city=city.banana, vendor=vendor, duration_seconds=round(result.duration_seconds, 1), error=str(e))
        return await _defer_if_tunnel_down(result, adapter)

    async def _sync_vendor_with_retry(
        self,
        city: Jurisdiction,
        vendor: str,
        slug: str,
        *,
        max_retries: int = 3,
        date_range: Optional[DateRange] = None,
    ) -> SyncResult:
        """Retry one vendor pass without replaying successful sibling passes.

        max_retries=3 yields up to 2 backoff attempts after the initial try
        (waits 5s then 20s before each retry). Bumped from 1 on 2026-05-20 after
        single TCP resets and rate-limit blips were wiping whole-city syncs
        (Miami/iqm2, Brighton/legistar).
        """
        wait_times = [5, 20]
        last_error = "Unknown retry error"
        last_result: Optional[SyncResult] = None

        for attempt in range(max_retries):
            try:
                result = await self._sync_with_vendor(city, vendor, slug, date_range=date_range)
                last_result = result
                if result.status == SyncStatus.COMPLETED:
                    return result
                if result.status == SyncStatus.SKIPPED:
                    return result
                if result.status in (SyncStatus.CANCELLED, SyncStatus.DEFERRED):
                    return result
                last_error = result.error_message or "Sync failed"
            except VendorBotWallError as e:
                # Retrying into a WAF challenge only deepens the block.
                logger.warning("vendor bot wall, not retrying", city=city.name, vendor=vendor, error=str(e))
                return SyncResult(city_banana=city.banana, status=SyncStatus.FAILED, error_message=str(e))
            except (
                VendorError,
                asyncio.TimeoutError,
                aiohttp.ClientError,
                DeadlockDetectedError,
                SerializationError,
            ) as e:
                last_error = str(e)

            if attempt >= max_retries - 1:
                logger.error(
                    "final vendor sync failure after retries",
                    city=city.name,
                    vendor=vendor,
                    attempts=max_retries,
                    error=last_error,
                )
                if last_result:
                    last_result.status = SyncStatus.FAILED
                    last_result.error_message = last_error
                    return last_result
                return SyncResult(city_banana=city.banana, status=SyncStatus.FAILED, error_message=last_error)

            wait_time = wait_times[attempt] + random.uniform(0, 2)
            logger.warning(
                "vendor sync failed - retrying",
                city=city.name,
                vendor=vendor,
                attempt=attempt + 1,
                max_retries=max_retries,
                wait_seconds=round(wait_time, 1),
                error=last_error,
            )
            await asyncio.sleep(wait_time)

        if last_result:
            last_result.status = SyncStatus.FAILED
            last_result.error_message = last_error
            return last_result
        return SyncResult(city_banana=city.banana, status=SyncStatus.FAILED, error_message=last_error)

    async def _sync_city_with_retry(
        self,
        city: Jurisdiction,
        max_retries: int = 3,
        *,
        date_range: Optional[DateRange] = None,
        vendor_filter: Optional[str] = None,
    ) -> SyncResult:
        """Run independently retried vendor passes, then checkpoint the city.

        A targeted (date_range) sync or an extra-vendor-only pass does not
        checkpoint primary `last_synced_at`: that timestamp belongs to the
        primary vendor's full window, and the sweep relies on it."""
        result = await self._sync_city(
            city, max_retries=max_retries, date_range=date_range, vendor_filter=vendor_filter
        )
        if result.status != SyncStatus.COMPLETED or date_range is not None:
            return result
        if vendor_filter is not None and vendor_filter != city.vendor:
            return result

        try:
            checkpointed = await self.db.jurisdictions.mark_city_synced(city.banana)
            if not checkpointed:
                raise RuntimeError("jurisdiction disappeared before sync checkpoint")
        except Exception as e:
            # Meeting writes are already durable, but without this checkpoint
            # the scheduler must regard the city as due. Do not refetch data to
            # retry an independent lifecycle write.
            result.status = SyncStatus.FAILED
            result.error_message = (
                "Sync completed but lifecycle checkpoint failed: "
                f"{type(e).__name__}: {e}"
            )
            self.metrics.vendor_requests.labels(
                vendor=city.vendor, status="checkpoint_error"
            ).inc()
            self.metrics.record_error("fetcher", e)
            logger.exception(
                "sync checkpoint failed",
                city=city.banana,
                error=str(e),
            )
        return result

    async def _prioritize_cities(
        self,
        cities: List[Jurisdiction],
        sync_stats: Optional[Dict[str, JurisdictionSyncStats]] = None,
    ) -> List[Jurisdiction]:
        """Sort cities by sync priority (high activity first)."""
        if sync_stats is None:
            sync_stats = await self.db.jurisdictions.get_city_sync_stats(
                [city.banana for city in cities]
            )
        now = datetime.now()

        def get_priority(city: Jurisdiction) -> float:
            try:
                stats = sync_stats.get(city.banana, JurisdictionSyncStats())
                recent_meetings = stats.recent_meetings
                last_sync = stats.last_synced_at
                if not last_sync:
                    return 1000
                hours_since_sync = (now - last_sync).total_seconds() / 3600
                return recent_meetings * 10 + min(hours_since_sync / 24, 10)
            except (AttributeError, TypeError) as e:
                logger.warning("failed to calculate priority", city=city.banana, error=str(e))
                return 100

        priorities = [(get_priority(city), city) for city in cities]
        priorities.sort(key=lambda x: x[0], reverse=True)
        return [city for _, city in priorities]
