"""Regression tests for fixes from the 2026-12-09 commit audit."""

import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from asyncpg import Connection

from config import config
from database.models import Jurisdiction
from database.repositories_async.pipeline_lifecycle import PipelineLifecycleRepository
from exceptions import TunnelDownError
from pipeline.conductor import Conductor
from pipeline.fetcher import Fetcher, SyncResult, SyncStatus, _defer_if_tunnel_down
from pipeline.orchestrators.meeting_sync import MeetingSyncOrchestrator
from pipeline.pulse import Probe, PulseWatcher
from vendors import network_routes
from vendors.adapters.base_adapter_async import FetchResult
from vendors.adapters.civicplus_adapter_async import AsyncCivicPlusAdapter
from vendors.adapters.municode_adapter_async import AsyncMunicodeAdapter
from vendors.adapters.visioninternet_adapter_async import AsyncVisionInternetAdapter


@pytest.mark.asyncio
async def test_record_meeting_ingest_audit_sql_is_clean_and_merges_both_guards():
    executed = []

    class Conn:
        async def execute(self, query, *args):
            executed.append((query, args))

    repo = PipelineLifecycleRepository(cast(Any, None))
    await repo.record_meeting_ingest_audit(
        meeting_id="m1",
        banana="alphaCA",
        vendor="civicplus",
        slug="alpha",
        audit={"source_path": "html", "item_count": 3, "attachment_count": 2},
        conn=cast(Connection, Conn()),
    )

    assert len(executed) == 1
    query, _ = executed[0]
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in query
    assert "source_path <> 'superseded_items'" in query
    assert "ORDER BY observed_at DESC, id DESC" in query
    assert "IS NOT DISTINCT FROM" in query


@pytest.mark.asyncio
async def test_tunnel_listening_force_bypasses_stale_positive_cache(monkeypatch):
    monkeypatch.setattr(config, "RESIDENTIAL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setattr(network_routes, "_tunnel_state", (True, time.monotonic() + 60.0))

    async def refuse(_host, _port):
        raise ConnectionRefusedError("tunnel closed")

    monkeypatch.setattr(network_routes.asyncio, "open_connection", refuse)

    # Cached positive without force; live probe with force=True detects outage.
    assert await network_routes.tunnel_listening() is True
    assert await network_routes.tunnel_listening(force=True) is False
    # Subsequent cached read now knows the tunnel is down.
    assert await network_routes.tunnel_listening() is False


@pytest.mark.asyncio
async def test_defer_if_tunnel_down_forces_live_probe_on_mid_flight_drop(monkeypatch):
    monkeypatch.setattr(config, "RESIDENTIAL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setattr(network_routes, "_tunnel_state", (True, time.monotonic() + 60.0))

    async def refuse(_host, _port):
        raise ConnectionRefusedError("laptop slept")

    monkeypatch.setattr(network_routes.asyncio, "open_connection", refuse)

    adapter = SimpleNamespace(used_tunnel=True)
    result = SyncResult(city_banana="alphaCA", status=SyncStatus.FAILED, error_message="boom")
    deferred = await _defer_if_tunnel_down(result, adapter)
    assert deferred.status is SyncStatus.DEFERRED


@pytest.mark.asyncio
async def test_tunnel_listening_handles_empty_proxy(monkeypatch):
    monkeypatch.setattr(config, "RESIDENTIAL_PROXY", "")
    monkeypatch.setattr(network_routes, "_tunnel_state", (True, 0.0))
    assert await network_routes.tunnel_listening() is False


@pytest.mark.asyncio
async def test_visioninternet_propagates_tunnel_down_instead_of_completing_empty(monkeypatch):
    adapter = AsyncVisionInternetAdapter.__new__(AsyncVisionInternetAdapter)
    adapter.slug = "alpha"
    adapter.vendor = "visioninternet"
    adapter._proxy = "socks5h://127.0.0.1:1080"
    adapter._tunnel_down = False
    adapter.used_tunnel = False
    adapter.calendar_paths = [{"path": "/calendar", "body": "Council"}]
    adapter._minutes_discovery_only = False
    adapter._originals_only = False
    adapter._explicit_range = None
    adapter._enrichment_gaps = set()
    adapter._chunk_audits = {}
    adapter._html_audits = {}
    adapter.source_pages = {}
    adapter.base_url = "https://example.gov"

    async def fake_listening(*, force=False):
        del force
        return False

    monkeypatch.setattr("vendors.adapters.visioninternet_adapter_async.tunnel_listening", fake_listening)

    fetch_result = await adapter._fetch_validated_meetings(7, 30)
    assert fetch_result.success is False
    assert fetch_result.error_type == "TunnelDownError"
    assert adapter.used_tunnel is True


@pytest.mark.asyncio
async def test_municode_drupal_and_publish_page_propagate_tunnel_down(monkeypatch):
    async def fake_listening(*, force=False):
        del force
        return False

    monkeypatch.setattr("vendors.adapters.municode_adapter_async.tunnel_listening", fake_listening)

    for is_drupal, is_publish_page in [(True, False), (False, True)]:
        adapter = AsyncMunicodeAdapter.__new__(AsyncMunicodeAdapter)
        adapter.slug = "alpha"
        adapter.vendor = "municode"
        adapter._city_code_override = "ALPHA"
        adapter._discovered_city_code = None
        adapter.base_url = "https://meetings.municode.com"
        adapter._drupal_url = "https://alpha.gov"
        adapter._is_drupal = is_drupal
        adapter._is_publish_page = is_publish_page
        adapter._site_config = {"ppid": "0"}
        adapter._proxy = "socks5h://127.0.0.1:1080"
        adapter._tunnel_down = False
        adapter.used_tunnel = False
        adapter._minutes_discovery_only = False
        adapter._originals_only = False
        adapter._explicit_range = None
        adapter._enrichment_gaps = set()
        adapter._chunk_audits = {}
        adapter._html_audits = {}
        adapter.source_pages = {}

        fetch_result = await adapter._fetch_validated_meetings(7, 30)
        assert fetch_result.success is False
        assert fetch_result.error_type == "TunnelDownError"
        assert adapter.used_tunnel is True


@pytest.mark.asyncio
async def test_civicplus_mid_sync_html_enrichment_propagates_tunnel_down():
    adapter = AsyncCivicPlusAdapter.__new__(AsyncCivicPlusAdapter)
    adapter.slug = "alpha"
    adapter.vendor = "civicplus"
    adapter.base_url = "https://alpha.gov"
    adapter._originals_only = False
    adapter._enrichment_gaps = set()

    async def raise_tunnel_down(_url):
        raise TunnelDownError("Residential tunnel is down", vendor="civicplus", city_slug="alpha")

    adapter._get = raise_tunnel_down
    with pytest.raises(TunnelDownError):
        await adapter._try_html_agenda("https://alpha.gov/AgendaCenter/ViewFile/Agenda/_01012026-1", "civic_1")


@pytest.mark.asyncio
async def test_pulse_watcher_defers_tunneled_probe_without_failure_backoff(monkeypatch):
    failures_recorded = []

    class PulseRepo:
        async def record_failure(self, *args, **kwargs):
            failures_recorded.append((args, kwargs))

        async def load_states(self, _bananas):
            return {}

        async def get_database_now(self):
            return datetime.now()

    watcher = PulseWatcher(
        cast(Any, SimpleNamespace(pulse=PulseRepo())),
        conductor=SimpleNamespace(),
        vendors=frozenset({"civicplus"}),
    )
    probe = Probe(banana="alphaCA", vendor="civicplus", signal="civicplus", urls=("https://alpha.gov/AgendaCenter",))
    watcher._roster = [probe]
    watcher._roster_built_at = time.monotonic()

    async def raise_tunnel(_probe, _state):
        raise TunnelDownError("Residential tunnel is down", vendor="civicplus")

    monkeypatch.setattr("pipeline.pulse.read_signal", raise_tunnel)

    outcome = await watcher.probe_one(probe, None)
    assert outcome == "deferred"
    assert failures_recorded == []
    assert "alphaCA" in watcher.probe_deferred

    # Deferred probe is skipped by launch_due until retry time passes.
    launched = await watcher.launch_due()
    assert launched == []


@pytest.mark.asyncio
async def test_conductor_records_deferred_separately_from_skipped():
    finished_stage = {}

    class Lifecycle:
        async def start_run(self, *_args, **_kwargs):
            return {"id": 99}

        async def start_stage(self, **_kwargs):
            return 100

        async def finish_stage(self, stage_id, **kwargs):
            finished_stage["id"] = stage_id
            finished_stage["kwargs"] = kwargs

        async def finish_run(self, *_args, **_kwargs):
            return None

        async def heartbeat_run(self, *_args, **_kwargs):
            return None

    class FakeFetcher:
        async def sync_cities(self, bananas, *, ranges=None):
            del bananas, ranges
            return [
                SyncResult(city_banana="aCA", status=SyncStatus.COMPLETED),
                SyncResult(city_banana="bCA", status=SyncStatus.DEFERRED),
                SyncResult(city_banana="cCA", status=SyncStatus.SKIPPED),
            ]

    class FakeProcessor:
        async def publish_due_outbox(self, _bananas):
            return 0

    conductor = Conductor.__new__(Conductor)
    conductor._analyzed_at = 0.0
    conductor.db = SimpleNamespace(pipeline_lifecycle=Lifecycle())
    conductor.fetcher = FakeFetcher()
    conductor.processor = FakeProcessor()

    await conductor.run_sync_cycle(["aCA", "bCA", "cCA"], command="sweep")

    metrics = finished_stage["kwargs"]["metrics"]
    assert metrics["succeeded"] == 1
    assert metrics["deferred"] == 1
    assert metrics["skipped"] == 1
    assert metrics["failed"] == 0


@pytest.mark.asyncio
async def test_listing_fingerprint_not_stamped_for_meetings_with_incomplete_archival(monkeypatch):
    monkeypatch.setattr(config, "SYNC_ARCHIVE_BUDGET", 1)
    monkeypatch.setattr(config, "SYNC_ARCHIVE_CONCURRENCY", 1)
    monkeypatch.setattr("pipeline.orchestrators.meeting_sync.get_corpus", lambda: object())

    stamped = []

    class MeetingsRepo:
        async def listing_fingerprints(self, _banana):
            return frozenset()

        async def has_meetings_for_city(self, _banana):
            return True

        async def set_listing_fingerprints(self, settled):
            stamped.extend(settled)

    class BlobsRepo:
        async def archived_identities(self, _urls):
            return set()

        async def deferred_download_identities(self, _urls, _version):
            return set()

        async def refresh_meeting_documents(self, _meeting_ids):
            return None

    class FakeAcquirer:
        async def archive(self, url, **_kwargs):
            if "transient-fail" in url:
                raise aiohttp.ClientConnectionError("reset")

    class FakeAdapter:
        LISTING_FINGERPRINT_VERSION = "1"
        ORIGINALS_ARCHIVE_SUPPORTED = False
        vendor = "civicplus"
        used_tunnel = False
        source_pages: dict = {}

        def __init__(self):
            self.known_listings = frozenset()
            self._document_acquirer = FakeAcquirer()

        async def fetch_meetings(self):
            return FetchResult(
                success=True,
                meetings=[
                    {
                        "vendor_id": "m-newest-ok",
                        "title": "Newest OK",
                        "start": "2026-12-09T18:00:00",
                        "packet_url": "https://example.gov/ok.pdf",
                        "listing_fingerprint": "fp-ok",
                    },
                    {
                        "vendor_id": "m-over-budget",
                        "title": "Older Over Budget",
                        "start": "2026-12-01T18:00:00",
                        "packet_url": "https://example.gov/over-budget.pdf",
                        "listing_fingerprint": "fp-over-budget",
                    },
                ],
            )

    db = SimpleNamespace(meetings=MeetingsRepo(), document_blobs=BlobsRepo())
    fetcher = Fetcher(cast(Any, db))
    orchestrator = MeetingSyncOrchestrator(cast(Any, db))

    async def fake_sync_meeting(meeting_dict, _city, **_kwargs):
        return SimpleNamespace(id=meeting_dict["vendor_id"]), {"items_stored": 0}

    orchestrator.sync_meeting = fake_sync_meeting  # type: ignore[method-assign]
    fetcher.meeting_sync = orchestrator

    monkeypatch.setattr("pipeline.fetcher.get_async_adapter", lambda *_args, **_kwargs: FakeAdapter())

    city = Jurisdiction(banana="alphaCA", name="Alpha", state="CA", vendor="civicplus", slug="alpha")
    result = await fetcher._sync_with_vendor(city, "civicplus", "alpha")

    assert result.status is SyncStatus.COMPLETED
    # Only the meeting whose original actually archived gets its fingerprint saved;
    # the over-budget meeting remains unfingerprinted so the next sync drains it.
    assert stamped == [("m-newest-ok", "fp-ok")]

    # Transient download failure also prevents stamping the fingerprint.
    monkeypatch.setattr(config, "SYNC_ARCHIVE_BUDGET", 10)
    stamped.clear()

    class TransientFailAdapter(FakeAdapter):
        async def fetch_meetings(self):
            return FetchResult(
                success=True,
                meetings=[
                    {
                        "vendor_id": "m-transient",
                        "title": "Transient Fail",
                        "start": "2026-12-09T18:00:00",
                        "packet_url": "https://example.gov/transient-fail.pdf",
                        "listing_fingerprint": "fp-transient",
                    }
                ],
            )

    monkeypatch.setattr("pipeline.fetcher.get_async_adapter", lambda *_args, **_kwargs: TransientFailAdapter())
    result2 = await fetcher._sync_with_vendor(city, "civicplus", "alpha")
    assert result2.status is SyncStatus.COMPLETED
    assert stamped == []


def test_civicplus_fingerprint_changes_on_supplemental_docs_and_merged_minutes():
    adapter = AsyncCivicPlusAdapter.__new__(AsyncCivicPlusAdapter)
    adapter.vendor = "civicplus"
    adapter.slug = "alpha"
    adapter._originals_only = False

    base_fp = adapter.listing_fingerprint("row-1")
    parent_plain = {
        "vendor_id": "civic_1",
        "title": "City Council Regular Meeting",
        "start": "2026-12-09T00:00:00",
        "body_name": "City Council",
        "packet_url": "https://alpha.gov/ViewFile/Agenda/_12092026-1",
        "listing_fingerprint": base_fp,
    }
    # Single meeting with no supplemental docs keeps exact base fingerprint.
    plain_out = adapter._dedupe_by_date([dict(parent_plain)])
    assert plain_out[0]["listing_fingerprint"] == base_fp

    # Adding a supplemental item row changes the parent's fingerprint.
    supplement = {
        "vendor_id": "civic_2",
        "title": "City Council Regular Meeting (Item 5A - Staff Report)",
        "start": "2026-12-09T00:00:00",
        "body_name": "City Council",
        "packet_url": "https://alpha.gov/ViewFile/Agenda/_12092026-2",
        "listing_fingerprint": adapter.listing_fingerprint("row-2"),
    }
    supp_out = adapter._dedupe_by_date([dict(parent_plain), supplement])
    assert len(supp_out) == 1
    assert supp_out[0]["listing_fingerprint"] != base_fp

    # Merging minutes_url from a duplicate row also changes the winner's fingerprint.
    dup_with_minutes = {
        "vendor_id": "civic_1",
        "title": "Council",
        "start": "2026-12-09T00:00:00",
        "body_name": "City Council",
        "packet_url": "https://alpha.gov/ViewFile/Agenda/_12092026-1",
        "minutes_url": "https://alpha.gov/ViewFile/Minutes/_12092026-1",
        "listing_fingerprint": adapter.listing_fingerprint("row-dup"),
    }
    minutes_out = adapter._dedupe_by_date([dict(parent_plain), dup_with_minutes])
    assert len(minutes_out) == 1
    assert minutes_out[0]["minutes_url"] == "https://alpha.gov/ViewFile/Minutes/_12092026-1"
    assert minutes_out[0]["listing_fingerprint"] != base_fp


def test_schema_postgres_includes_migration_070_indexes_and_autovacuum():
    schema = Path("database/schema_postgres.sql").read_text()
    assert "idx_city_matters_summarized" in schema
    assert "idx_items_summarized_meeting_matter" in schema
    assert "autovacuum_vacuum_scale_factor = 0.02" in schema
    assert "ALTER TABLE city_matters SET (autovacuum_vacuum_scale_factor = 0.02);" in schema
