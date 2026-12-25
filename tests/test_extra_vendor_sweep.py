"""Unit tests for decoupled extra_vendors sweeping and Fetcher vendor_filter isolation."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.models import Jurisdiction
from pipeline.fetcher import Fetcher, SyncResult, SyncStatus
from pipeline.sweep import SWEEP_FLOOR_SECONDS, Sweeper


@pytest.mark.asyncio
async def test_sweeper_includes_extra_vendors_on_six_hour_floor_and_isolates_failures():
    """A vendor lane sweeps both primary due rows and extra_vendors targets,
    passes vendor_filter=vendor, and respects the 6-hour floor per (banana, vendor)."""
    db = SimpleNamespace(
        pulse=SimpleNamespace(
            list_sweep_due=AsyncMock(return_value=["nypscNY"]),
            list_extra_sweep_targets=AsyncMock(return_value=["puctTX", "utcWA"]),
        )
    )
    sync_calls = []

    async def fake_run_sync_cycle(bananas, *, command, vendor_filter=None):
        sync_calls.append((list(bananas), command, vendor_filter))
        return [
            SyncResult(city_banana="nypscNY", status=SyncStatus.COMPLETED, meetings_found=1, items_stored=2),
            SyncResult(city_banana="puctTX", status=SyncStatus.COMPLETED, meetings_found=3, items_stored=5),
            SyncResult(city_banana="utcWA", status=SyncStatus.FAILED, error_message="timeout"),
        ]

    conductor = SimpleNamespace(run_sync_cycle=fake_run_sync_cycle)
    sweeper = Sweeper(db=db, conductor=conductor)

    count = await sweeper.run_lane_once("dockets")
    assert count == 3
    assert sync_calls == [(["nypscNY", "puctTX", "utcWA"], "sweep", "dockets")]

    # puctTX completed as an extra_vendor -> throttled for SWEEP_FLOOR_SECONDS.
    # utcWA failed on dockets -> backed off only on dockets, not on selfhosted.
    assert ("puctTX", "dockets") in sweeper.extra_synced
    assert ("nypscNY", "dockets") not in sweeper.extra_synced
    assert sweeper.backed_off("dockets") == ["utcWA"]
    assert sweeper.backed_off("selfhosted") == []

    # Second run immediately after: primary due empty, puctTX still within 6h floor,
    # utcWA excluded via backed_off -> 0 targets synced.
    db.pulse.list_sweep_due.return_value = []
    db.pulse.list_extra_sweep_targets.return_value = ["puctTX"]
    count2 = await sweeper.run_lane_once("dockets")
    assert count2 == 0
    assert len(sync_calls) == 1

    # Advance puctTX past the 6-hour floor -> picked up again.
    sweeper.extra_synced[("puctTX", "dockets")] -= SWEEP_FLOOR_SECONDS + 1
    count3 = await sweeper.run_lane_once("dockets")
    assert count3 == 1
    assert sync_calls[-1] == (["puctTX"], "sweep", "dockets")


@pytest.mark.asyncio
async def test_fetcher_vendor_filter_runs_only_matching_stream_and_preserves_primary_checkpoint():
    """When vendor_filter targets an extra_vendor, Fetcher must not run the primary
    vendor or overwrite jurisdictions.last_synced_at for the primary vendor."""
    city = Jurisdiction(
        banana="puctTX",
        slug="puct",
        name="Public Utility Commission of Texas",
        state="TX",
        vendor="selfhosted",
        vendor_slug="puct",
        extra_vendors=[{"vendor": "dockets", "slug": "txpuc"}],
        last_synced_at=datetime(2026, 12, 17, 0, 0, 0),
    )
    db = SimpleNamespace(
        jurisdictions=SimpleNamespace(mark_city_synced=AsyncMock()),
    )
    fetcher = Fetcher(db=db)
    called_streams = []

    async def fake_sync_with_vendor(c, vendor, slug, *, date_range=None):
        called_streams.append((c.banana, vendor, slug))
        return SyncResult(city_banana=c.banana, status=SyncStatus.COMPLETED, meetings_found=2, items_stored=4)

    fetcher._sync_with_vendor = fake_sync_with_vendor

    # Filtered to dockets: runs ONLY extra dockets stream, does NOT mark primary synced.
    res = await fetcher._sync_city_with_retry(city, vendor_filter="dockets")
    assert res.status is SyncStatus.COMPLETED
    assert called_streams == [("puctTX", "dockets", "txpuc")]
    db.jurisdictions.mark_city_synced.assert_not_called()

    # Filtered to primary selfhosted: runs ONLY primary stream, DOES mark primary synced.
    called_streams.clear()
    res_primary = await fetcher._sync_city_with_retry(city, vendor_filter="selfhosted")
    assert res_primary.status is SyncStatus.COMPLETED
    assert called_streams == [("puctTX", "selfhosted", "puct")]
    db.jurisdictions.mark_city_synced.assert_awaited_once_with("puctTX")

    # Unfiltered (ad-hoc/pulse): runs BOTH primary and extra, and marks primary synced.
    called_streams.clear()
    db.jurisdictions.mark_city_synced.reset_mock()
    res_all = await fetcher._sync_city_with_retry(city, vendor_filter=None)
    assert res_all.status is SyncStatus.COMPLETED
    assert called_streams == [("puctTX", "selfhosted", "puct"), ("puctTX", "dockets", "txpuc")]
    db.jurisdictions.mark_city_synced.assert_awaited_once_with("puctTX")
