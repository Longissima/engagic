"""Sweep: continuous full sync of every active jurisdiction, no summaries.

Pulse owns the leading edge for jurisdictions with a working change signal.
Everything else (BoardBook, self-hosted sites, NovusAgenda, OnBase, dead or
blocked signals) used to wait for one daily cron pass that finished in ~2h
and then sat idle for 22. The sweep replaces that cron and the weekly knowns
pass: it re-syncs each jurisdiction as soon as it is due, forever.

One lane per vendor, so a slow vendor (self-hosted sites, ~4 min each) never
holds up a fast one. Each lane takes the stalest due jurisdictions in small
batches through the canonical run_sync_cycle; the per-vendor rate limiter
paces the traffic. Sync stores and chunks; summaries stay with the processor.

State is jurisdictions.last_synced_at, so a restart resumes where it left
off. A failed sync does not checkpoint, so without backoff it would sit at
the front of its lane forever; failures back off in memory instead (a
restart is exactly when a retry should happen).
"""

import asyncio
import random
import time
from typing import Any, Dict, Optional, Tuple

from config import get_logger
from database.db_postgres import Database
from pipeline.fetcher import CITY_SYNC_CONCURRENCY, DEFERRED_RETRY_SECONDS, SyncStatus
from vendors.factory import VENDOR_ADAPTERS

logger = get_logger(__name__).bind(component="sweep")

# An unwatched jurisdiction is re-synced at most this often. Derived from when
# agendas appear (meetings created Oct-Dec 2026): median 3.5-5.5 days before the
# meeting, 10th percentile 1.3 days on BoardBook. Six hours keeps nearly every
# agenda visible a full day ahead; hourly bought nothing and multiplied crawl
# and write load by six. Revisit if the lead-time distribution shortens.
SWEEP_FLOOR_SECONDS = 6 * 3600
# A jurisdiction pulse watches cleanly still gets a full sync this often, as
# the safety net for anything its signal cannot see (the old weekly cron).
WATCHED_SAFETY_SECONDS = 7 * 24 * 3600
# Several rounds of the fetcher's per-vendor concurrency per cycle: the batch
# waits on its slowest member, so bigger batches waste less of the lane on
# stragglers while each cycle still checkpoints in minutes.
BATCH_SIZE = CITY_SYNC_CONCURRENCY * 4
IDLE_SECONDS = 300
VENDOR_REFRESH_SECONDS = 900
RETRY_FLOOR_SECONDS = 1800
# Matches pulse's missing-signal recheck: a vendor-wide outage (Legistar went
# dark 2026-12-06 in a Granicus security incident) backs every one of its
# jurisdictions off together, and recovery should land within hours, not a day.
RETRY_CEILING_SECONDS = 6 * 3600


class Sweeper:
    def __init__(self, db: Database, conductor: Any):
        self.db = db
        self.conductor = conductor
        self.shutdown = asyncio.Event()
        self.failures: Dict[str, Tuple[int, float]] = {}  # banana -> (failures, retry at, monotonic)
        self.lanes: Dict[str, asyncio.Task] = {}

    def backed_off(self) -> list:
        now = time.monotonic()
        return [banana for banana, (_, retry_at) in self.failures.items() if retry_at > now]

    def record(self, results) -> None:
        now = time.monotonic()
        for result in results:
            if result.status is SyncStatus.COMPLETED:
                self.failures.pop(result.city_banana, None)
                continue
            if result.status is SyncStatus.DEFERRED:
                # A tunnel outage is no fact about the jurisdiction: its count stands.
                count = self.failures.get(result.city_banana, (0, 0.0))[0]
                self.failures[result.city_banana] = (count, now + DEFERRED_RETRY_SECONDS * random.uniform(0.9, 1.1))
                continue
            # SKIPPED (no view_id, NEEDS_FIX slug) backs off like a failure: it is
            # config, and an hourly retry cannot fix it.
            count = self.failures.get(result.city_banana, (0, 0.0))[0] + 1
            delay = min(RETRY_CEILING_SECONDS, RETRY_FLOOR_SECONDS * 2 ** (count - 1))
            self.failures[result.city_banana] = (count, now + delay * random.uniform(0.9, 1.1))

    async def run_lane_once(self, vendor: str) -> int:
        bananas = await self.db.pulse.list_sweep_due(
            vendor,
            floor_seconds=SWEEP_FLOOR_SECONDS,
            watched_seconds=WATCHED_SAFETY_SECONDS,
            exclude=self.backed_off(),
            limit=BATCH_SIZE,
        )
        if not bananas:
            return 0
        started = time.monotonic()
        results = await self.conductor.run_sync_cycle(bananas, command="sweep")
        self.record(results)
        logger.info(
            "sweep cycle",
            vendor=vendor,
            jurisdictions=len(bananas),
            completed=sum(r.status is SyncStatus.COMPLETED for r in results),
            failed=sum(r.status is SyncStatus.FAILED for r in results),
            skipped=sum(r.status is SyncStatus.SKIPPED for r in results),
            deferred=sum(r.status is SyncStatus.DEFERRED for r in results),
            meetings_found=sum(r.meetings_found for r in results),
            items_stored=sum(r.items_stored for r in results),
            backed_off=len(self.failures),
            duration_seconds=round(time.monotonic() - started, 1),
        )
        return len(bananas)

    async def lane(self, vendor: str) -> None:
        while not self.shutdown.is_set():
            try:
                synced = await self.run_lane_once(vendor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Intentionally broad: one lane must not stop the others
                logger.exception("sweep lane cycle failed", vendor=vendor, error=str(exc))
                synced = 0
            if not synced:
                await self._sleep(IDLE_SECONDS)

    async def refresh_lanes(self) -> None:
        added = [
            vendor for vendor in await self.db.pulse.list_sweep_vendors()
            if vendor in VENDOR_ADAPTERS and vendor not in self.lanes
        ]
        for vendor in added:
            self.lanes[vendor] = asyncio.create_task(self.lane(vendor))
        if added:
            logger.info("sweep lanes started", added=sorted(added), lanes=len(self.lanes))

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.shutdown.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run_forever(self, vendors: Optional[frozenset] = None) -> None:
        # Shutdown cancels in-flight syncs: an interrupted jurisdiction never
        # checkpointed, so it is first in its lane on restart.
        try:
            while not self.shutdown.is_set():
                if vendors:
                    for vendor in vendors - self.lanes.keys():
                        self.lanes[vendor] = asyncio.create_task(self.lane(vendor))
                else:
                    await self.refresh_lanes()
                await self._sleep(VENDOR_REFRESH_SECONDS)
        finally:
            for task in self.lanes.values():
                task.cancel()
            await asyncio.gather(*self.lanes.values(), return_exceptions=True)
