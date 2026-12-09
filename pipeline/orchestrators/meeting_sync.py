"""Meeting Sync Orchestrator - Coordinates meeting storage workflow."""

import asyncio
import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, TypedDict

from asyncpg import Connection

from config import config, get_logger
from corpus.store import EXTRACT_VERSION, get_corpus, sha256_hex
from database.id_generation import (
    generate_meeting_id,
    generate_matter_id,
    generate_item_id,
    normalize_sponsor_name,
    validate_matter_id,
)
from database.models import AgendaItem, AttachmentInfo, Jurisdiction, Matter, MatterMetadata, Meeting
from database.repositories_async.helpers import deserialize_attachments
from exceptions import DatabaseError, ValidationError
from parsing.identifiers import (
    SIBLING_WINDOW_DAYS,
    Identifier,
    canonical_matter_file,
    extract_identifier,
    numbering_period,
)
from pipeline.utils import (
    MatterNoWorkReason,
    MatterWorkSnapshot,
    attachment_identity,
    matter_no_work_version,
    meeting_work_version,
)
from pipeline.document_acquisition import ArchiveDocumentUnavailable
from pipeline.orchestrators.matter_filter import MatterFilter
from pipeline.orchestrators.enqueue_decider import EnqueueDecider, MatterEnqueueDecider
from pipeline.orchestrators.vote_processor import VoteProcessor
from pipeline.filters import (
    ATTACHMENT_FILTER_VERSION,
    get_attachment_filter_decision,
)
from vendors.adapters.parsers.quality import classify_title

logger = get_logger(__name__).bind(component="meeting_sync")

# Transient archive failures (Granicus answers 204 under load, dropped
# connections, R2 hiccups) retry in place. The checkpoint's deferred retry only
# runs after every source's new windows, which on a multi-day run is too late.
ARCHIVE_INLINE_RETRY_DELAYS = (15, 60)


def _source_audit(meeting_dict: Mapping[str, Any]) -> Dict[str, Any]:
    items = meeting_dict.get("items") or []
    chunk = meeting_dict.get("chunk_audit")
    html = meeting_dict.get("html_audit")
    if chunk:
        source_path = "chunked_pdf"
        parser = chunk.get("parse_method") or chunk.get("winning_rung")
    elif html:
        source_path = "html"
        parser = html.get("pattern")
    elif items:
        source_path = "adapter_items"
        parser = None
    elif meeting_dict.get("packet_url") or meeting_dict.get("agenda_url"):
        source_path = "monolith_document"
        parser = None
    else:
        source_path = "metadata_only"
        parser = None

    attachments = [
        attachment
        for item in items
        for attachment in (item.get("attachments") or [])
        if isinstance(attachment, Mapping)
    ]
    decisions = [
        decision
        for attachment in attachments
        if (
            decision := get_attachment_filter_decision(
                str(attachment.get("name") or "")
            )
        )
    ]
    return {
        "version": "sp1",
        "source_path": source_path,
        "parser": parser,
        "item_count": len(items),
        "attachment_count": len(attachments),
        "attachment_filter": {
            "version": ATTACHMENT_FILTER_VERSION,
            "excluded": len(decisions),
            "reason_counts": dict(Counter(d.reason for d in decisions)),
            "rule_counts": dict(Counter(d.rule_id for d in decisions)),
        },
    }


def _meeting_sources(meeting_dict: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Every document a vendor meeting names: agenda, packet(s), minutes,
    listed documents, and each item's attachments."""
    sources: List[Dict[str, Any]] = []
    for role in ("agenda_url", "packet_url", "minutes_url"):
        value = meeting_dict.get(role)
        for url in [value] if isinstance(value, str) else (value or []):
            if url:
                sources.append({"url": url, "role": role})
    sources.extend(meeting_dict.get("agenda_sources") or [])
    sources.extend(meeting_dict.get("archive_documents") or [])
    for item in meeting_dict.get("items") or []:
        for att in item.get("attachments") or []:
            sources.append({**att, "role": "attachment",
                            "vendor_item_id": item.get("vendor_item_id")})
    return sources


def meeting_has_incomplete_sources(
    meeting_dict: Mapping[str, Any],
    incomplete_identities: set[str],
) -> bool:
    """True when any HTTP(S) source named by this meeting was not archived."""
    if not incomplete_identities:
        return False
    for source in _meeting_sources(meeting_dict):
        url = source.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            if attachment_identity(url) in incomplete_identities:
                return True
    return False


def _body_source(value: Any) -> Optional[List[Dict[str, Any]]]:
    """Normalize an adapter's body_source to [{url, pages?, content_sha256?}].

    Adapter output is untrusted shape: an entry without an http(s) URL, or
    with a malformed page span, is dropped rather than stored as provenance.
    """
    entries: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, Mapping):
            continue
        url = str(raw.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        entry: Dict[str, Any] = {"url": url}
        pages = raw.get("pages")
        if pages is not None:
            try:
                first, last = (int(page) for page in pages)
            except (TypeError, ValueError):
                continue
            if not 1 <= first <= last:
                continue
            entry["pages"] = [first, last]
        sha = raw.get("content_sha256")
        if isinstance(sha, str) and len(sha) == 64:
            entry["content_sha256"] = sha
        key = json.dumps(entry, sort_keys=True)
        if key not in seen:
            seen.add(key)
            entries.append(entry)
    return entries or None


def _document_spans(documents: List[Mapping[str, Any]]) -> tuple[List[AttachmentInfo], bool]:
    """Page-span attachments for a chunked item's documents.

    Returns the spans and whether every document became one; a document the
    producer could not stamp with its source URL leaves its text in body_text.
    """
    spans: List[AttachmentInfo] = []
    seen: set[tuple[str, int, int]] = set()
    all_spanned = True
    for document in documents:
        url = str(document.get("url") or "")
        try:
            first = int(document["page_start"])
            last = int(document.get("page_end") or first)
        except (KeyError, TypeError, ValueError):
            all_spanned = False
            continue
        if not url or not 1 <= first <= last:
            all_spanned = False
            continue
        if (url, first, last) in seen:
            continue
        seen.add((url, first, last))
        spans.append(AttachmentInfo(
            name=str(document.get("name") or "Agenda packet")[:200],
            url=url,
            type="pdf",
            pages=[first, last],
        ))
    return spans, all_spanned


def _normalize_item_identity_text(value: Any) -> str:
    """Normalize semantic item labels without depending on agenda position."""
    folded = str(value or "").casefold()
    return " ".join(
        "".join(character if character.isalnum() else " " for character in folded).split()
    )


def _item_identity_section(item: Mapping[str, Any]) -> str:
    metadata = item.get("metadata") or {}
    return _normalize_item_identity_text(
        item.get("section")
        or metadata.get("section")
        or metadata.get("section_path")
        or metadata.get("parent_section")
    )


def _item_identity_core(item: Mapping[str, Any]) -> str:
    """Stable semantic identity for section-local vendor identifiers."""
    return "\x1f".join(
        (
            _item_identity_section(item),
            _normalize_item_identity_text(item.get("agenda_number")),
            _normalize_item_identity_text(item.get("title")),
            _normalize_item_identity_text(item.get("matter_file")),
            _normalize_item_identity_text(item.get("matter_id")),
        )
    )


def _stable_item_id_plan(
    meeting_id: str,
    items: List[Mapping[str, Any]],
) -> List[Optional[str]]:
    """Plan deterministic IDs, hashing semantics only for colliding base IDs.

    Unique vendor identifiers retain their historical IDs.  When a vendor
    reuses a section-local label (``A``, ``1``) or resets sequence numbering,
    every member of that collision group receives a semantic suffix.  Exact
    duplicate records collapse to one item instead of gaining order-dependent
    ``_dupN`` suffixes.
    """
    bases = [
        generate_item_id(
            meeting_id,
            int(item.get("sequence") or (idx + 1)),
            item.get("vendor_item_id"),
        )
        for idx, item in enumerate(items)
    ]
    groups: Dict[str, List[int]] = {}
    for idx, base in enumerate(bases):
        groups.setdefault(base, []).append(idx)

    planned: List[Optional[str]] = list(bases)
    for base, indexes in groups.items():
        if len(indexes) == 1:
            continue

        seen_semantics: set[str] = set()
        for idx in indexes:
            semantic = _item_identity_core(items[idx])
            if semantic in seen_semantics:
                planned[idx] = None
                continue
            seen_semantics.add(semantic)
            digest = hashlib.sha256(semantic.encode("utf-8")).hexdigest()[:16]
            planned[idx] = f"{base}_local_{digest}"

    return planned


class MeetingStoreStats(TypedDict, total=False):
    items_stored: int
    items_skipped_procedural: int
    matters_tracked: int
    matters_duplicate: int
    meetings_skipped: int
    appearances_created: int
    skip_reason: Optional[str]
    skipped_title: Optional[str]
    activation_checked: bool
    activation_notifications: int
    meeting_id_resolved: bool


@dataclass(frozen=True, slots=True)
class _MatterSyncSnapshot:
    """Set-wise read model held under one meeting transaction."""

    matters: Mapping[str, Matter]
    prior_appearances: Mapping[str, List[AgendaItem]]


class MeetingSyncOrchestrator:
    """Single entry point for all meeting sync operations."""

    def __init__(self, db):
        self.db = db
        self.matter_filter = MatterFilter()
        self.enqueue_decider = EnqueueDecider()
        self.matter_enqueue_decider = MatterEnqueueDecider()
        self.vote_processor = VoteProcessor()

    async def archive_meeting(self, meeting_dict, city, adapter, *, max_bytes=2 * 1024**3, document_semaphore=None, document_checkpoint=None):
        """Persist stage-one originals and a replayable meeting manifest.

        Uses the same adapter transport/acquirer and corpus as ordinary sync.
        The manifest retains native items; domain rows, summaries, matter
        tracking, activation and processing queues are deliberately untouched.
        """
        corpus = get_corpus()
        if corpus is None:
            raise RuntimeError("Archival requires the corpus")
        meeting_id = generate_meeting_id(
            banana=city.banana, vendor_id=str(meeting_dict["vendor_id"]),
            date=self._parse_meeting_date(meeting_dict),
            title=meeting_dict.get("title") or "Meeting",
        )
        sources = _meeting_sources(meeting_dict)
        if adapter.vendor == "civicclerk":
            from pipeline.url_refresh import refresh_attachment_urls

            refresh_targets = {}
            for source in sources:
                url = source.get("url")
                if not url or not source.get("cc_agenda_id"):
                    continue
                identity = attachment_identity(url)
                if identity in refresh_targets:
                    continue
                blob = await corpus.blobs.get_blob_for_identity(identity)
                if blob and blob.get("original_key"):
                    continue
                # Path matching preserves the requested native format. Passing
                # an attachment ID would select the normal PDF-preferred variant.
                refresh_targets[identity] = AttachmentInfo(
                    name=source.get("name") or "Attachment", url=url, type="unknown",
                    cc_agenda_id=int(source["cc_agenda_id"]),
                )
            if refresh_targets:
                await refresh_attachment_urls(adapter.vendor, adapter.slug, refresh_targets.values())
                sources = [
                    {**source, "url": refresh_targets[attachment_identity(source["url"])].url}
                    if source.get("url") and attachment_identity(source["url"]) in refresh_targets
                    else source for source in sources
                ]
        # One shared semaphore can bound downloads across all source workers.
        # Striped locks prevent simultaneous acquisition of the same identity
        # across meetings without retaining an ever-growing URL lock cache.
        # A stripe is held for the whole download+upload, so unrelated URLs
        # sharing a stripe serialize; 1024 keeps that rare at ~24 transfers.
        semaphore = document_semaphore or asyncio.Semaphore(1)
        if not hasattr(self, "_archive_locks"):
            self._archive_locks = [asyncio.Lock() for _ in range(1024)]
        urls = {attachment_identity(source["url"]): source["url"]
                for source in sources if source.get("url")}

        async def archive_one(identity, url):
            async with self._archive_locks[hash(identity) % 1024]:
                prior = document_checkpoint.get(city.banana, url) if document_checkpoint else None
                if prior is not None:
                    return identity, prior
                for delay in (*ARCHIVE_INLINE_RETRY_DELAYS, None):
                    try:
                        receipt = await adapter._document_acquirer.archive(
                            url, banana=city.banana, max_bytes=max_bytes,
                            document_semaphore=semaphore)
                        outcome = {"url": url, "status": "archived", **receipt}
                        break
                    except ArchiveDocumentUnavailable as exc:
                        outcome = {"url": url, "status": "unavailable",
                                   "http_status": exc.status_code, "error": str(exc)}
                        break
                    except Exception as exc:
                        outcome = {"url": url, "status": "failed",
                                   "error": str(exc), "error_type": type(exc).__name__}
                        # ValueError is a verdict on the bytes (HTML viewer,
                        # over allowance, empty body); refetching cannot change it.
                        if delay is None or isinstance(exc, ValueError):
                            logger.warning("original archival failed", banana=city.banana,
                                           meeting_id=meeting_id, url=url[:160], error=str(exc),
                                           error_type=type(exc).__name__)
                            break
                    # Sleeps outside the transfer semaphore (taken inside
                    # archive()), so a waiting retry holds no download slot.
                    await asyncio.sleep(delay)
                if document_checkpoint:
                    document_checkpoint.record(city.banana, url, outcome)
                return identity, outcome

        receipts = dict(await asyncio.gather(
            *(archive_one(identity, url) for identity, url in urls.items())))
        manifest = {
            "version": 1, "meeting_id": meeting_id, "banana": city.banana,
            "vendor": adapter.vendor, "slug": adapter.slug,
            "meeting": meeting_dict, "documents": receipts,
        }
        payload = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()
        sha = hashlib.sha256(payload).hexdigest()
        source_url = f"engagic://meeting-archive/{adapter.vendor}/{adapter.slug}/{meeting_id}"
        if not await corpus.archive_original(
            sha, byte_count=len(payload), data=payload, source_url=source_url,
            banana=city.banana, content_type="application/json",
        ):
            raise RuntimeError("Meeting manifest could not be archived")
        failed = sum(d["status"] == "failed" for d in receipts.values())
        return {
            "meeting_id": meeting_id, "manifest_sha256": sha,
            "manifest_source": source_url, "documents": len(receipts),
            "archived": sum(d["status"] == "archived" for d in receipts.values()),
            "unavailable": sum(d["status"] == "unavailable" for d in receipts.values()),
            "failed": failed, "no_documents": not receipts,
            "success": failed == 0,
            "bytes": sum(d.get("bytes", 0) for d in receipts.values()),
            "reused": sum(d.get("reused", False) for d in receipts.values()),
        }

    async def archive_sources(
        self,
        meetings,
        city,
        adapter,
        *,
        incomplete_identities: Optional[set[str]] = None,
    ) -> Dict[str, int]:
        """Stage 1 at sync: archive the original of every document the synced
        meetings name, so R2 holds every source whether or not anything reads
        it yet. Text extraction stays with the corpus window and the processor.

        Bytes only, through the adapter's own transport and rate limits. An
        identity already archived costs one batched lookup and no request; a
        download the ledger deferred is skipped. New downloads are capped per
        city per sync (upcoming and recent meetings first), so a backlog drains
        across syncs instead of landing on a vendor host at once. A store
        failure is a passenger: it is counted and logged, never raised.
        """
        stats = {"sources": 0, "already_archived": 0, "deferred": 0,
                 "archived": 0, "unavailable": 0, "failed": 0, "over_budget": 0}
        budget = config.SYNC_ARCHIVE_BUDGET
        if get_corpus() is None or budget <= 0:
            return stats
        started = time.monotonic()
        urls: Dict[str, str] = {}
        for meeting in sorted(meetings, key=lambda m: str(m.get("start") or ""), reverse=True):
            for source in _meeting_sources(meeting):
                url = source.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    urls.setdefault(attachment_identity(url), url)
        stats["sources"] = len(urls)
        if not urls:
            return stats

        archived = await self.db.document_blobs.archived_identities(urls)
        deferred = await self.db.document_blobs.deferred_download_identities(
            set(urls) - archived, EXTRACT_VERSION
        )
        pending = [(identity, url) for identity, url in urls.items()
                   if identity not in archived and identity not in deferred]
        stats.update(already_archived=len(archived), deferred=len(deferred),
                     over_budget=max(0, len(pending) - budget))

        if incomplete_identities is not None:
            incomplete_identities.update(identity for identity, _ in pending[budget:])
        todo = iter(pending[:budget])

        async def worker() -> None:
            for identity, url in todo:
                try:
                    await adapter._document_acquirer.archive(
                        url, banana=city.banana, max_bytes=config.CORPUS_MAX_ORIGINAL_BYTES
                    )
                    stats["archived"] += 1
                except (ArchiveDocumentUnavailable, ValueError) as exc:
                    # 403/404/410, or a verdict on the bytes (viewer shell,
                    # oversize, empty): refetching next sync cannot help.
                    stats["unavailable" if isinstance(exc, ArchiveDocumentUnavailable) else "failed"] += 1
                    await self._record_download_failure(identity, city.banana, exc)
                except Exception as exc:
                    # Transient: left unrecorded so the next sync retries it.
                    stats["failed"] += 1
                    if incomplete_identities is not None:
                        incomplete_identities.add(identity)
                    logger.debug("sync archival failed", banana=city.banana,
                                 url=identity[:120], error=str(exc), error_type=type(exc).__name__)

        await asyncio.gather(*(worker() for _ in range(max(1, config.SYNC_ARCHIVE_CONCURRENCY))))
        logger.info("archived sync sources", banana=city.banana, vendor=adapter.vendor,
                    duration_seconds=round(time.monotonic() - started, 1), **stats)
        return stats

    async def _pinned_body_source(
        self,
        item_data: Mapping[str, Any],
        body_text: Optional[str],
        existing: Optional[AgendaItem],
        source_pages: Optional[Mapping[str, tuple[bytes, str]]],
        banana: str,
    ) -> Optional[List[Dict[str, Any]]]:
        """Where body_text was cut from, with each scraped page archived.

        A page is archived only when this text is new or changed. Unchanged
        text keeps the pointer it already has, so a page that differs every
        fetch (session tokens, timestamps) adds no revision until its items
        do. A failed archive leaves a URL-only pointer, never a sha that R2
        does not hold.
        """
        if not body_text:
            return None
        entries = _body_source(item_data.get("body_source"))
        if not entries:
            return None
        if existing is not None and existing.body_source and existing.body_text == body_text:
            return existing.body_source
        corpus = get_corpus()
        if corpus is None or not source_pages:
            return entries
        for entry in entries:
            page = source_pages.get(entry["url"])
            if "content_sha256" in entry or page is None:
                continue
            data, content_type = page
            sha = await asyncio.to_thread(sha256_hex, data)
            if await corpus.archive_original(
                sha, byte_count=len(data), data=data, source_url=entry["url"],
                banana=banana, content_type=content_type or None,
            ):
                entry["content_sha256"] = sha
        return entries

    async def _record_download_failure(self, identity: str, banana: str, error: Exception) -> None:
        try:
            await self.db.document_blobs.record_ingest_failure(
                source_identity=identity,
                extract_version=EXTRACT_VERSION,
                banana=banana,
                stage="download",
                error_text=f"{type(error).__name__}: {error}",
                permanent=False,
                max_failures=3,
                retry_days=7,
            )
        except Exception as ledger_error:
            logger.warning("could not record archival failure", url=identity[:120],
                           error=str(ledger_error))

    async def sync_meeting(
        self,
        meeting_dict: Dict[str, Any],
        city: Jurisdiction,
        *,
        check_city_activation: bool = False,
        source_pages: Optional[Mapping[str, tuple[bytes, str]]] = None,
    ) -> tuple[Optional[Meeting], MeetingStoreStats]:
        """Transform vendor meeting dict, store meeting and items, enqueue for processing."""
        stats: MeetingStoreStats = {
            "items_stored": 0,
            "items_skipped_procedural": 0,
            "matters_tracked": 0,
            "matters_duplicate": 0,
            "meetings_skipped": 0,
            "appearances_created": 0,
            "skip_reason": None,
            "skipped_title": None,
            "activation_checked": False,
            "activation_notifications": 0,
        }

        try:
            meeting_date = self._parse_meeting_date(meeting_dict)
            title = meeting_dict.get("title") or "Meeting"

            vendor_id = meeting_dict.get("vendor_id")

            if not vendor_id:
                logger.error(
                    "adapter returned meeting without vendor_id - check adapter output schema",
                    city=city.banana,
                    meeting_title=title,
                )
                stats["meetings_skipped"] = 1
                stats["skip_reason"] = "missing_vendor_id"
                stats["skipped_title"] = title
                return None, stats

            meeting_id = generate_meeting_id(
                banana=city.banana,
                vendor_id=str(vendor_id),
                date=meeting_date,
                title=title,
            )

            # A vendor id is only unique within the id space that produced it.
            # Legistar's adapter falls back from API to HTML on transient
            # health, and the two spaces number the same meeting differently,
            # so an unrecognised id may still be a meeting we already store.
            # Resolve on what every path agrees about before minting a second
            # aggregate; see find_meeting_id_by_natural_key for the evidence.
            if not await self.db.meetings.get_meeting(meeting_id):
                resolved_id = await self.db.meetings.find_meeting_id_by_natural_key(
                    city.banana, meeting_date, title,
                )
                if resolved_id and resolved_id != meeting_id:
                    logger.info(
                        "resolved meeting to existing aggregate",
                        banana=city.banana, minted=meeting_id,
                        resolved=resolved_id, vendor_id=str(vendor_id),
                    )
                    stats["meeting_id_resolved"] = True
                    meeting_id = resolved_id

            committee_id = await self._lookup_committee_id(city.banana, meeting_dict)

            meeting_obj = Meeting(
                id=meeting_id,
                banana=city.banana,
                title=title,
                date=meeting_date,
                agenda_url=meeting_dict.get("agenda_url"),
                agenda_sources=meeting_dict.get("agenda_sources"),
                packet_url=meeting_dict.get("packet_url"),
                minutes_url=meeting_dict.get("minutes_url"),
                summary=None,
                participation=meeting_dict.get("participation"),
                status=meeting_dict.get("meeting_status"),
                processing_status="pending",
                committee_id=committee_id,
            )

            existing_meeting = await self.db.meetings.get_meeting(meeting_obj.id)
            if existing_meeting:
                # Always preserve processing state (prevents failed->pending downgrade on resync)
                meeting_obj.processing_status = existing_meeting.processing_status
                meeting_obj.processing_method = existing_meeting.processing_method
                meeting_obj.processing_time = existing_meeting.processing_time
                # Only preserve outputs if processing completed
                if existing_meeting.summary:
                    meeting_obj.summary = existing_meeting.summary
                    meeting_obj.topics = existing_meeting.topics
                    logger.debug("preserved existing summary", title=meeting_obj.title)

            agenda_items = []
            items_data = meeting_dict.get("items")
            if items_data:
                agenda_items = await self._process_agenda_items(
                    items_data, meeting_obj, stats,
                    prefer_native_ids=meeting_dict.get("authoritative_item_source") == "civicclerk_api",
                    source_pages=source_pages,
                )

                # Dedupe items by matter_id early - before any DB operations that use item IDs
                # This prevents FK violations when multiple items reference the same matter
                agenda_items = self.db.items.dedupe_items_by_matter(agenda_items)

            matters_stats: Dict[str, Any] = {}
            source_audit = _source_audit(meeting_dict)
            async with self.db.pool.acquire() as conn:
                async with conn.transaction():
                    is_first_meeting = False
                    if check_city_activation:
                        is_first_meeting = await self._claim_city_activation(
                            city.banana,
                            conn,
                        )
                        stats["activation_checked"] = True
                    await self.db.meetings.store_meeting(meeting_obj, conn=conn)
                    record_ingest = getattr(
                        getattr(self.db, "pipeline_lifecycle", None),
                        "record_meeting_ingest_audit",
                        None,
                    )
                    if record_ingest:
                        await record_ingest(
                            meeting_id=meeting_obj.id,
                            banana=meeting_obj.banana,
                            vendor=getattr(city, "vendor", None),
                            slug=getattr(city, "slug", None),
                            audit=source_audit,
                            conn=conn,
                        )

                    if agenda_items:
                        # store_meeting owns the meeting row lock. Discover old
                        # links without item locks, then lock the sorted old+new
                        # matter union before any item row. This prevents
                        # concurrent A -> B / B -> A relinks from inverting.
                        locked_meeting = await self.db.meetings.get_meeting(
                            meeting_obj.id,
                            conn=conn,
                            lock_for_update=True,
                        )
                        if locked_meeting is None:
                            raise DatabaseError(
                                "meeting disappeared before item persistence: "
                                f"{meeting_obj.id}"
                            )
                        pre_upsert_links = await self.db.items.get_item_matter_links(
                            meeting_obj.id,
                            conn=conn,
                        )
                        affected_matter_ids = self._affected_matter_ids(
                            pre_upsert_links,
                            agenda_items,
                        )
                        matters_stats = await self._track_matters(
                            locked_meeting,
                            items_data or [],
                            agenda_items,
                            affected_matter_ids=affected_matter_ids,
                            conn=conn,
                        )
                        stats["matters_tracked"] = matters_stats.get("tracked", 0)
                        stats["matters_duplicate"] = matters_stats.get("duplicate", 0)
                        stats["items_skipped_procedural"] = matters_stats.get(
                            "skipped_procedural", 0
                        )

                        # Note: we no longer null out matter_id for skipped items
                        # Skipped items still get Matter records (for FK), just no queue jobs

                        if meeting_dict.get("authoritative_item_source") == "civicclerk_api":
                            await self.db.items.retire_chunked_items(
                                meeting_obj.id, [item.id for item in agenda_items], conn=conn
                            )
                        stored_count = await self.db.items.store_agenda_items(
                            meeting_obj.id, agenda_items, conn=conn
                        )
                        stats["items_stored"] = stored_count

                        appearance_changes = (
                            await self._reconcile_matter_appearances(
                                locked_meeting,
                                matters_stats.get("appearance_outcomes", {}),
                                affected_matter_ids=set(
                                    matters_stats.get("affected_matter_ids", set())
                                ),
                                observed_votes=matters_stats.get(
                                    "observed_votes", {}
                                ),
                                conn=conn,
                            )
                        )
                        stats["appearances_created"] = appearance_changes["inserted"]

                    if is_first_meeting:
                        stats[
                            "activation_notifications"
                        ] = await self._enqueue_city_activation(city, conn)

                    # Publication is based only on rows that survived every
                    # UPSERT/COALESCE/freeze-on-summary rule above. Lock domain
                    # aggregates before re-reading their item appearances.
                    meeting_obj = await self._publish_authoritative_work(
                        meeting_id=meeting_obj.id,
                        affected_matter_ids=set(
                            matters_stats.get("affected_matter_ids", set())
                        ),
                        procedural_matter_ids=set(
                            matters_stats.get("procedural_matter_ids", set())
                        ),
                        conn=conn,
                        publish_meeting=True,
                        chunk_audit=meeting_dict.get("chunk_audit"),
                        html_audit=meeting_dict.get("html_audit"),
                        source_audit=source_audit,
                    )

            return meeting_obj, stats

        except (DatabaseError, ValidationError, ValueError) as e:
            logger.error(
                "error storing meeting",
                packet_url=meeting_dict.get("packet_url", "unknown"),
                error=str(e),
                error_type=type(e).__name__,
            )
            raise

    def _parse_meeting_date(self, meeting_dict: Dict[str, Any]) -> Optional[datetime]:
        """Parse date string to timezone-naive datetime for DB storage."""
        date_str = meeting_dict.get("start")
        if not date_str:
            return None

        try:
            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            return dt.replace(tzinfo=None)
        except ValueError:
            pass

        for fmt in ("%m/%d/%y", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        return None

    async def _lookup_committee_id(
        self, banana: str, meeting_dict: Dict[str, Any]
    ) -> Optional[str]:
        """Find or create committee from meeting data.

        Priority:
        1. vendor_body_id — Legistar provides stable numeric body IDs
        2. body_name — CivicPlus h2 section headers, ProudCity class lists
        3. Title parsing — only for titles with clear " - " committee prefixes

        Skips committee creation for generic/non-committee names.
        """
        # Prefer vendor-provided body/committee info
        vendor_body_id = meeting_dict.get("vendor_body_id")
        meeting_title = meeting_dict.get("title", "")

        if vendor_body_id:
            # Use the title as committee name since vendor gave us a body ID
            committee_name = (
                meeting_title.split("-")[0].strip()
                if "-" in meeting_title
                else meeting_title
            )
            committee = await self.db.committees.find_or_create_committee(
                banana, committee_name, vendor_body_id=vendor_body_id
            )
            return committee.id

        skip_titles = {
            "meeting",
            "agenda",
            "view meeting agenda",
            "view agenda packet",
            "minutes",
            "packet",
            "regular meeting",
            "special meeting",
        }

        # Use body_name from adapter when available (e.g. CivicPlus h2 headers)
        body_name = meeting_dict.get("body_name")
        if body_name:
            if body_name.lower() not in skip_titles:
                committee = await self.db.committees.find_or_create_committee(
                    banana, body_name
                )
                return committee.id
            return None

        # Fallback: parse title with " - " separator (e.g., "City Council - Regular Meeting")
        if not meeting_title or meeting_title.lower() in skip_titles:
            return None

        if " - " not in meeting_title:
            return None

        committee_name = meeting_title.split(" - ")[0].strip()
        if not committee_name or committee_name.lower() in skip_titles:
            return None

        committee = await self.db.committees.find_or_create_committee(
            banana, committee_name
        )
        return committee.id

    async def attach_items(
        self,
        stored_meeting: Meeting,
        items_data: List[Dict[str, Any]],
        *,
        expected_desired_version: Optional[str],
        expected_claim_token: str,
    ) -> int:
        """Attach freshly-manufactured items to an already-stored meeting.

        The processor's entry into the item funnel: when shape is produced at
        claim time (sync deferred chunking, or sync's chunk found nothing),
        the exact same pipeline runs -- ID generation, junk-title filter,
        matter tracking, snapshot-preserving store, prior-appearance summary
        copies, appearances -- minus the meeting store and meeting-job
        enqueue, which already happened. Matter jobs discovered here still
        enqueue, so the matter lane behaves identically regardless of where
        shape was born. Returns the number of items stored.
        """
        stats: MeetingStoreStats = {
            "items_stored": 0,
            "items_skipped_procedural": 0,
            "matters_tracked": 0,
            "matters_duplicate": 0,
            "meetings_skipped": 0,
            "appearances_created": 0,
            "skip_reason": None,
        }
        agenda_items = await self._process_agenda_items(
            items_data, stored_meeting, stats
        )
        agenda_items = self.db.items.dedupe_items_by_matter(agenda_items)
        if not agenda_items:
            return 0

        async with self.db.pool.acquire() as conn:
            async with conn.transaction():
                # attach_items does not write the meeting row, so acquire its
                # domain lock explicitly before _track_matters takes any
                # matter/item locks. The later publication read refreshes it.
                locked_meeting = await self.db.meetings.get_meeting(
                    stored_meeting.id,
                    conn=conn,
                    lock_for_update=True,
                )
                if locked_meeting is None:
                    raise DatabaseError(
                        "meeting disappeared while attaching items: "
                        f"{stored_meeting.id}"
                    )
                pre_upsert_links = await self.db.items.get_item_matter_links(
                    stored_meeting.id,
                    conn=conn,
                )
                affected_matter_ids = self._affected_matter_ids(
                    pre_upsert_links,
                    agenda_items,
                )
                matters_stats = await self._track_matters(
                    locked_meeting,
                    items_data or [],
                    agenda_items,
                    affected_matter_ids=affected_matter_ids,
                    conn=conn,
                )

                stored_count = await self.db.items.store_agenda_items(
                    stored_meeting.id, agenda_items, conn=conn
                )

                await self._reconcile_matter_appearances(
                    locked_meeting,
                    matters_stats.get("appearance_outcomes", {}),
                    affected_matter_ids=set(
                        matters_stats.get("affected_matter_ids", set())
                    ),
                    observed_votes=matters_stats.get("observed_votes", {}),
                    conn=conn,
                )

                await self._publish_authoritative_work(
                    meeting_id=stored_meeting.id,
                    affected_matter_ids=set(
                        matters_stats.get("affected_matter_ids", set())
                    ),
                    procedural_matter_ids=set(
                        matters_stats.get("procedural_matter_ids", set())
                    ),
                    conn=conn,
                    publish_meeting=False,
                )

                # Shape manufacture is part of an already-claimed meeting job,
                # not an independent sync. Validate the original queue
                # descriptor and exact owner in this same transaction after the
                # canonical domain/item/matter locks. If sync or a same-version
                # re-owner won while chunking was in flight, every attachment,
                # appearance, and matter-publication write above rolls back.
                desired_state = await self.db.queue.lock_desired_state(
                    f"meeting://{stored_meeting.id}",
                    conn=conn,
                )
                desired_version = (
                    desired_state.get("work_version")
                    if desired_state is not None
                    else None
                )
                if desired_version != expected_desired_version:
                    raise DatabaseError(
                        f"meeting {stored_meeting.id} desired work was superseded "
                        f"({expected_desired_version} -> {desired_version})"
                    )
                desired_claim_token = (
                    desired_state.get("claim_token")
                    if desired_state is not None
                    else None
                )
                if (
                    desired_state is None
                    or desired_state.get("status") != "processing"
                    or desired_claim_token is None
                    or str(desired_claim_token) != expected_claim_token
                ):
                    raise DatabaseError(
                        f"meeting {stored_meeting.id} queue claim was superseded"
                    )

        logger.info(
            "attached manufactured items to meeting",
            meeting_id=stored_meeting.id,
            items_stored=stored_count,
            matters_tracked=matters_stats.get("tracked", 0),
        )
        return stored_count

    async def _process_agenda_items(
        self,
        items_data: List[Dict[str, Any]],
        stored_meeting: Meeting,
        stats: MeetingStoreStats,
        *,
        prefer_native_ids: bool = False,
        source_pages: Optional[Mapping[str, tuple[bytes, str]]] = None,
    ) -> List[AgendaItem]:
        """Build AgendaItem list, preserving existing summaries."""
        existing_items = await self.db.items.get_agenda_items(stored_meeting.id)
        existing_items_map = {item.id: item for item in existing_items}

        agenda_items = []
        filtered_garbage = 0
        candidates: List[tuple[int, Dict[str, Any]]] = []
        for idx, item_data in enumerate(items_data):
            # Junk-title guard. Financial/tabular content (check registers, GL-code
            # tables, rate sheets) explodes into one item per row, and it can arrive
            # from any engine in the chunker ladder or a vendor's HTML parser. Filter
            # here -- the single funnel every adapter/chunker's items pass through --
            # using the existing garbage-title classifier, rather than patching each
            # chunker. Promotes quality.classify_title from audit-only to an actual filter.
            if classify_title(item_data.get("title")):
                filtered_garbage += 1
                continue
            candidates.append((idx, item_data))

        identity_candidates: List[Mapping[str, Any]] = []
        # Loaded on first need: most meetings have no bare instrument numbers.
        numbering_runs: Dict[str, Any] = {}
        for source_idx, item_data in candidates:
            if item_data.get("sequence"):
                identity_candidates.append(item_data)
            else:
                with_sequence = dict(item_data)
                with_sequence["sequence"] = source_idx + 1
                identity_candidates.append(with_sequence)
        planned_ids = _stable_item_id_plan(
            stored_meeting.id,
            identity_candidates,
        )
        exact_duplicates = sum(item_id is None for item_id in planned_ids)
        collision_items = 0

        # A compatibility bridge for IDs previously persisted as
        # encounter-order ``_dupN`` values. Exact title/agenda-number matches
        # preserve the row itself (and therefore its frozen snapshot) during
        # migration; ambiguous matches are never guessed.
        existing_by_semantic: Dict[tuple[str, str], List[AgendaItem]] = {}
        for existing_item in existing_items:
            semantic_key = (
                _normalize_item_identity_text(existing_item.title),
                _normalize_item_identity_text(existing_item.agenda_number),
            )
            existing_by_semantic.setdefault(semantic_key, []).append(existing_item)

        claimed_existing_ids: set[str] = set()
        for (source_idx, item_data), item_id in zip(candidates, planned_ids):
            if item_id is None:
                continue
            # Centralized item ID generation - all adapters return vendor_item_id
            # Use 'or' to handle both missing key AND explicit 0/None from vendors
            sequence = item_data.get("sequence") or (source_idx + 1)
            vendor_item_id = item_data.get("vendor_item_id")
            base_id = generate_item_id(
                stored_meeting.id, int(sequence), vendor_item_id
            )
            # Preserve an unambiguous legacy ID itself, not merely the summary
            # stored under it.  Otherwise the semantic-ID migration would
            # insert a second row while the old encounter-order ``_dupN`` row
            # remained attached to the meeting.  Claim each existing row at
            # most once so two genuinely distinct current items with the same
            # title cannot collapse onto it.
            semantic_key = (
                _normalize_item_identity_text(item_data.get("title")),
                _normalize_item_identity_text(item_data.get("agenda_number")),
            )
            legacy_matches = existing_by_semantic.get(semantic_key, [])
            if (
                not prefer_native_ids
                and len(legacy_matches) == 1
                and legacy_matches[0].id not in claimed_existing_ids
            ):
                item_id = legacy_matches[0].id
            claimed_existing_ids.add(item_id)
            is_collision = item_id != base_id
            if is_collision:
                collision_items += 1

            item_attachments = deserialize_attachments(item_data.get("attachments"))
            documents = (item_data.get("metadata") or {}).get("documents") or []
            spans, all_spanned = _document_spans(documents)
            body_text = item_data.get("body_text")
            if spans:
                item_attachments = item_attachments + spans
                # The chunker's body_text is the agenda's words plus every
                # document's pages. Once each document is a span the pages are
                # read from the corpus (OCR-complete, receipted), so body_text
                # keeps only the words no document holds.
                if all_spanned and "agenda_text" in item_data["metadata"]:
                    body_text = item_data["metadata"]["agenda_text"] or None
            # Identity contract: whoever supplied matter_file (vendor field,
            # adapter, or the text extractor below), it is validated here and
            # nowhere else, and only parsing.identifiers decides what a number
            # means. A placeholder ("2026-XXX"), a bare word ("RESOLUTION",
            # "-----") or a title fragment is not identity and falls through.
            matter_file = canonical_matter_file(item_data.get("matter_file"))
            matter_id_vendor = item_data.get("matter_id")
            matter_type = item_data.get("matter_type")

            # Last resort: read a durable identifier out of the agenda text
            # itself. Many vendors publish no matter key at all, yet the body
            # cites a contract or case number that recurs across committee,
            # council and later amendments. Deriving it here rather than in each
            # adapter keeps it self-healing -- the items upsert overwrites
            # matter_file from every sync, so a value that is not re-derived on
            # each pass would be silently erased.
            #
            # A vendor matter_id does not suppress this. PrimeGov mints a fresh
            # matter GUID per agenda (25,802 of 26,271 unkeyed PrimeGov matters
            # appeared in exactly one meeting, measured 2026-09-11), so the
            # text-cited number is the only handle that survives across
            # meetings. generate_matter_id lets matter_file win, which re-keys
            # such items on their next sync; the processor promotes an already
            # summarized single appearance to canonical without an LLM call.
            identity = (
                Identifier(matter_file, matter_type)
                if matter_file
                else extract_identifier(
                    item_data.get("title"),
                    item_data.get("body_text"),
                    *(document.get("text") for document in documents),
                )
            )
            matter_year = None
            if identity:
                matter_file = identity.file
                matter_type = identity.type or matter_type
                # A bare number that restarts each period ("Board Bill 66")
                # is only unique with its period; see numbering_period.
                matter_year = await self._numbering_period(stored_meeting, identity, numbering_runs)
            # Carried to matter tracking, which builds the aggregate row.
            item_data["matter_year"] = matter_year

            matter_id = None
            if matter_file or matter_id_vendor:
                matter_id = generate_matter_id(
                    banana=stored_meeting.banana,
                    matter_file=matter_file,
                    matter_id=matter_id_vendor,
                    matter_year=matter_year,
                )

            agenda_item = AgendaItem(
                id=item_id,
                meeting_id=stored_meeting.id,
                title=item_data.get("title", "Untitled Item"),
                sequence=sequence,
                agenda_number=item_data.get("agenda_number"),
                matter_file=matter_file,
                matter_id=matter_id,
                matter_type=matter_type,
                sponsors=item_data.get("sponsors", []),
                attachments=item_attachments,
                body_text=body_text,
                body_source=await self._pinned_body_source(
                    item_data, body_text, existing_items_map.get(item_id),
                    source_pages, stored_meeting.banana,
                ),
                summary=None,
                topics=None,
            )

            existing_item = existing_items_map.get(item_id)
            if existing_item:
                # Preserve summaries from previous processing
                if existing_item.summary:
                    agenda_item.summary = existing_item.summary
                    agenda_item.topics = existing_item.topics
                # Preserve attachments if vendor didn't return them this sync
                if not agenda_item.attachments and existing_item.attachments:
                    agenda_item.attachments = existing_item.attachments

            agenda_items.append(agenda_item)

        if collision_items or exact_duplicates:
            logger.warning(
                "section-local item ids resolved deterministically",
                meeting_id=stored_meeting.id,
                collision_items=collision_items,
                exact_duplicates_removed=exact_duplicates,
            )

        if filtered_garbage:
            logger.info(
                "filtered garbage-titled items",
                meeting_id=stored_meeting.id,
                filtered=filtered_garbage,
                kept=len(agenda_items),
            )
        return agenda_items

    async def _load_matter_sync_snapshot(
        self,
        affected_matter_ids: set[str],
        conn: Connection,
    ) -> _MatterSyncSnapshot:
        """Load all decision inputs once, in global matter -> items lock order."""
        matter_ids = sorted(affected_matter_ids)
        if not matter_ids:
            return _MatterSyncSnapshot({}, {})

        matters = await self.db.matters.get_matters_for_sync_snapshot(
            matter_ids,
            conn=conn,
        )
        prior_appearances = await self.db.items.get_all_items_for_matters(
            matter_ids,
            conn=conn,
            lock_for_update=True,
        )
        return _MatterSyncSnapshot(
            matters=matters,
            prior_appearances=prior_appearances,
        )

    @staticmethod
    def _affected_matter_ids(
        pre_upsert_links: Mapping[str, str],
        proposed_items: List[AgendaItem],
    ) -> set[str]:
        """Return every aggregate whose retained work an item UPSERT can change."""
        return {
            matter_id
            for matter_id in pre_upsert_links.values()
            if matter_id
        } | {
            item.matter_id
            for item in proposed_items
            if item.matter_id and validate_matter_id(item.matter_id)
        }

    async def _track_matters(
        self,
        meeting: Meeting,
        items_data: List[Dict[str, Any]],
        agenda_items: List[AgendaItem],
        *,
        affected_matter_ids: set[str],
        conn: Connection,
    ) -> Dict[str, Any]:
        """Persist matter bookkeeping and identify aggregates for publication.

        This phase deliberately does not decide or publish desired work. Item
        UPSERTs happen later and may retain older mutable fields under the
        freeze-on-summary rule. The publication phase re-reads the committed
        transaction view after those writes and derives versions from that
        authoritative state.
        """
        stats: Dict[str, Any] = {
            "tracked": 0,
            "duplicate": 0,
            "skipped_procedural": 0,
            "skipped_item_ids": set(),
            "procedural_matter_ids": set(),
            "appearance_outcomes": {},
            "observed_votes": {},
            "affected_matter_ids": set(affected_matter_ids),
        }

        if not items_data or not agenda_items:
            return stats

        # Index by sequence for reliable lookup (item IDs may have complex formats)
        items_map = {
            item.get("sequence") or (idx + 1): item
            for idx, item in enumerate(items_data)
        }
        snapshot = await self._load_matter_sync_snapshot(
            affected_matter_ids,
            conn,
        )

        for agenda_item in agenda_items:
            if not agenda_item.matter_id:
                continue

            if not validate_matter_id(agenda_item.matter_id):
                logger.error(
                    "invalid matter_id format",
                    item_id=agenda_item.id,
                    matter_id=agenda_item.matter_id,
                )
                continue

            raw_item = items_map.get(agenda_item.sequence, {})
            sponsors = raw_item.get("sponsors", [])
            # Generic identifiers are derived into the AgendaItem by the
            # shared funnel, so adapter input alone is not authoritative here.
            # Without this fallback a new ``Contract 1234`` aggregate is
            # created with a null type even though the derived item carries it.
            matter_type = raw_item.get("matter_type") or agenda_item.matter_type
            raw_vendor_matter_id = raw_item.get("matter_id")
            # The vendor's own lifecycle verdict ("Placed On File", "Passed").
            # None for vendors that publish no status; never written in that
            # case, so a silent vendor cannot erase a known status.
            vendor_matter_status = raw_item.get("matter_status")
            if "votes" in raw_item:
                stats["observed_votes"][agenda_item.matter_id] = raw_item.get(
                    "votes"
                ) or []

            # Procedural matters: still create Matter record (for FK), but skip LLM queue
            is_procedural = self.matter_filter.should_skip(matter_type)
            if is_procedural:
                stats["skipped_procedural"] += 1
                stats["skipped_item_ids"].add(agenda_item.id)
                stats["procedural_matter_ids"].add(agenda_item.matter_id)
                logger.debug(
                    "procedural matter - will track but skip queue",
                    matter=agenda_item.matter_file or raw_vendor_matter_id,
                    matter_type=matter_type,
                )

            existing_matter = snapshot.matters.get(agenda_item.matter_id)

            if existing_matter:
                # Do not update aggregate tracking from proposed values here.
                # A summarized item can retain its old title/body/attachments
                # in the later item UPSERT. The authoritative publication
                # phase performs the tracking write from retained appearances.
                stats["duplicate"] += 1
                # A matter's status changes long after it is first tracked --
                # the kill vote is usually its last appearance, not its first.
                # This is the only path that revisits an existing aggregate, so
                # it is the only place a status transition can be observed.
                # Guarded rather than always-called: most vendors publish no
                # status at all, and those syncs should not pay for a write
                # they cannot inform.
                if vendor_matter_status:
                    await self.db.matters.sync_vendor_status(
                        agenda_item.matter_id,
                        vendor_matter_status,
                        conn=conn,
                    )
                if (
                    not any(
                        item.meeting_id == meeting.id
                        for item in snapshot.prior_appearances.get(
                            agenda_item.matter_id, []
                        )
                    )
                    and (agenda_item.matter_file or raw_vendor_matter_id)
                ):
                    logger.info(
                        "matter new appearance",
                        matter=agenda_item.matter_file or raw_vendor_matter_id,
                        matter_type=matter_type,
                    )

                # Procedural filtering and enqueue/copy decisions happen only
                # after authoritative appearances are re-read below.
                if is_procedural:
                    continue
            else:
                if (
                    not agenda_item.matter_file
                    and not raw_vendor_matter_id
                    and not agenda_item.title
                ):
                    continue

                matter_obj = Matter(
                    id=agenda_item.matter_id,
                    banana=meeting.banana,
                    matter_id=raw_vendor_matter_id,
                    matter_file=agenda_item.matter_file,
                    matter_type=matter_type,
                    title=agenda_item.title,
                    sponsors=sponsors,
                    canonical_summary=None,
                    canonical_topics=None,
                    # This insert only establishes the aggregate/FK. The
                    # post-write publication phase immediately replaces this
                    # proposed seed with the complete retained appearance set.
                    attachments=list(
                        MatterWorkSnapshot.from_appearances([agenda_item]).attachments
                    ),
                    metadata=MatterMetadata(),
                    first_seen=meeting.date,
                    last_seen=meeting.date,
                    appearance_count=1,
                    status=vendor_matter_status or "active",
                    matter_year=raw_item.get("matter_year"),
                )

                await self.db.matters.store_matter(matter_obj, conn=conn)
                stats["tracked"] += 1

                if agenda_item.matter_file or raw_vendor_matter_id:
                    logger.info(
                        "new matter tracked",
                        matter=agenda_item.matter_file or raw_vendor_matter_id,
                        matter_type=matter_type,
                        sponsor_count=len(sponsors),
                    )

                # Skip sponsor/vote work for procedural matters, as before.
                if is_procedural:
                    continue

            votes = raw_item.get("votes", [])
            if votes:
                result = self.vote_processor.process_votes(votes)
                stats["appearance_outcomes"][agenda_item.id] = {
                    "matter_id": agenda_item.matter_id,
                    "vote_outcome": result["outcome"],
                    "vote_tally": result["tally"],
                }

        return stats

    async def _reconcile_matter_appearances(
        self,
        meeting: Meeting,
        appearance_outcomes: Mapping[str, Mapping[str, Any]],
        *,
        affected_matter_ids: Optional[set[str]] = None,
        observed_votes: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
        conn: Connection,
    ) -> Dict[str, int]:
        """Reconcile retained relationships, then attach vote outcomes.

        Outcome writes intentionally follow relationship creation. This makes
        the first observed vote for a brand-new appearance durable instead of
        issuing an UPDATE against a row that does not exist yet.
        """
        committee = meeting.title.split("-")[0].strip() if meeting.title else None
        changes = await self.db.matters.reconcile_meeting_appearances(
            meeting_id=meeting.id,
            appeared_at=meeting.date,
            committee=committee,
            committee_id=getattr(meeting, "committee_id", None),
            conn=conn,
        )
        if affected_matter_ids:
            ordered_matter_ids = sorted(affected_matter_ids)
            await self.db.council_members.reconcile_matter_sponsorships(
                banana=meeting.banana,
                affected_matter_ids=ordered_matter_ids,
                conn=conn,
            )
            await self.db.council_members.reconcile_meeting_votes(
                banana=meeting.banana,
                meeting_id=meeting.id,
                affected_matter_ids=ordered_matter_ids,
                observed_votes=observed_votes or {},
                vote_date=meeting.date,
                conn=conn,
            )
        for item_id in sorted(appearance_outcomes):
            outcome = appearance_outcomes[item_id]
            await self.db.matters.update_appearance_outcome(
                matter_id=outcome["matter_id"],
                meeting_id=meeting.id,
                item_id=item_id,
                vote_outcome=outcome["vote_outcome"],
                vote_tally=outcome["vote_tally"],
                conn=conn,
            )
        return changes

    async def _publish_authoritative_work(
        self,
        *,
        meeting_id: str,
        affected_matter_ids: set[str],
        procedural_matter_ids: set[str],
        conn: Connection,
        publish_meeting: bool,
        chunk_audit: Optional[Dict[str, Any]] = None,
        html_audit: Optional[Dict[str, Any]] = None,
        source_audit: Optional[Dict[str, Any]] = None,
    ) -> Meeting:
        """Derive desired work from locked rows retained by the database.

        Store methods intentionally preserve some existing values through
        ``COALESCE`` and freeze summarized item fields during UPSERT. Proposed
        adapter objects therefore cannot be publication truth. This method is
        the single post-write boundary for both meeting and matter work:

        1. lock and re-read the meeting aggregate;
        2. lock affected matter aggregates in stable order;
        3. lock and re-read their complete item appearances;
        4. apply unchanged-copy/tracking decisions and publish exact versions;
        5. re-read meeting items after any copy, then publish meeting work.

        The ordering preserves the system-wide domain -> items lock hierarchy.
        """
        authoritative_meeting = await self.db.meetings.get_meeting(
            meeting_id,
            conn=conn,
            lock_for_update=True,
        )
        if authoritative_meeting is None:
            raise DatabaseError(
                f"meeting disappeared during authoritative publication: {meeting_id}"
            )

        ordered_matter_ids = sorted(affected_matter_ids)
        authoritative_matters = (
            await self.db.matters.get_matters_for_sync_snapshot(
                ordered_matter_ids,
                conn=conn,
                include_unsummarized_orphans=True,
            )
            if ordered_matter_ids
            else {}
        )
        authoritative_appearances = (
            await self.db.items.get_all_items_for_matters(
                ordered_matter_ids,
                conn=conn,
                lock_for_update=True,
            )
            if ordered_matter_ids
            else {}
        )
        authoritative_tracking = (
            await self.db.matters.get_authoritative_tracking_for_matters(
                ordered_matter_ids,
                conn=conn,
            )
            if ordered_matter_ids
            else {}
        )

        matter_publications: List[Dict[str, Any]] = []
        for matter_id in ordered_matter_ids:
            matter = authoritative_matters.get(matter_id)
            if matter is None:
                raise DatabaseError(
                    f"matter disappeared during authoritative publication: {matter_id}"
                )

            appearances = authoritative_appearances.get(matter_id, [])
            matter_work = MatterWorkSnapshot.from_appearances(appearances)
            representative = (
                matter_work.appearances[0] if matter_work.appearances else None
            )
            retained_title = (
                str(getattr(representative, "title", "") or "")
                if representative is not None
                # With no retained source, keep the stable identity label;
                # all derived content is cleared below in the repository.
                else matter.title
            )
            retained_sponsors: List[str] = []
            seen_sponsors: set[str] = set()
            for appearance in matter_work.appearances:
                raw_sponsors = getattr(appearance, "sponsors", None) or []
                sponsor_names = (
                    [raw_sponsors]
                    if isinstance(raw_sponsors, str)
                    else raw_sponsors
                )
                if not isinstance(sponsor_names, list):
                    continue
                for sponsor in sponsor_names:
                    if not isinstance(sponsor, str):
                        continue
                    display_name = str(sponsor).strip()
                    normalized_name = normalize_sponsor_name(display_name)
                    if display_name and normalized_name not in seen_sponsors:
                        seen_sponsors.add(normalized_name)
                        retained_sponsors.append(display_name)
            current_appearances = [
                item for item in appearances if item.meeting_id == meeting_id
            ]
            current_title = (
                current_appearances[0].title
                if current_appearances
                else retained_title
            )

            should_enqueue = False
            skip_reason: Optional[str] = None
            if matter_id not in procedural_matter_ids:
                should_enqueue, skip_reason = (
                    self.matter_enqueue_decider.should_enqueue_matter(
                        existing_matter=matter,
                        current_attachment_hash=matter_work.attachment_version,
                        has_attachments=matter_work.is_summarizable,
                        current_attachment_hash_legacy=(
                            matter_work.legacy_attachment_version
                        ),
                        current_work_version=matter_work.work_version,
                        current_title=current_title,
                    )
                )

            confirmed_unchanged = (
                bool(skip_reason)
                and not should_enqueue
                and (skip_reason != "no_attachments")
            )
            tracking = authoritative_tracking[matter_id]
            await self.db.matters.refresh_matter_tracking(
                matter_id=matter_id,
                attachments=list(matter_work.attachments),
                appearance_count=tracking["appearance_count"],
                first_seen=tracking["first_seen"],
                last_seen=tracking["last_seen"],
                sponsors=retained_sponsors,
                title=retained_title,
                attachment_hash=(
                    matter_work.attachment_version if confirmed_unchanged else None
                ),
                work_version=(
                    matter_work.work_version if confirmed_unchanged else None
                ),
                conn=conn,
            )

            if should_enqueue:
                matter_publications.append(
                    {
                        "kind": "enqueue",
                        "matter_id": matter_id,
                        "work_version": matter_work.work_version,
                        "banana": authoritative_meeting.banana,
                        "meeting_date": authoritative_meeting.date,
                        "attachment_filter_audit": (
                            matter_work.attachment_filter_audit
                        ),
                    }
                )
            elif matter_id in procedural_matter_ids or not matter_work.is_summarizable:
                # A relink can make the old aggregate empty. Publish an exact
                # terminal descriptor so older queue/outbox work cannot
                # resurrect after the authoritative A -> B transaction.
                no_work_reason: MatterNoWorkReason
                if matter_id in procedural_matter_ids:
                    no_work_reason = "procedural"
                elif not matter_work.appearances:
                    no_work_reason = "no_appearances"
                else:
                    no_work_reason = "no_substantive_work"
                matter_publications.append(
                    {
                        "kind": "tombstone",
                        "matter_id": matter_id,
                        "work_version": matter_no_work_version(
                            matter_work.work_version,
                            no_work_reason,
                        ),
                        "no_work_reason": no_work_reason,
                        "banana": authoritative_meeting.banana,
                    }
                )
            elif skip_reason == "attachments_unchanged":
                for item in current_appearances:
                    copied = await self.db.items.copy_summary_from_prior_appearance(
                        matter_id=matter_id,
                        target_item_id=item.id,
                        target_meeting_id=meeting_id,
                        conn=conn,
                    )
                    if copied:
                        logger.debug(
                            "reused prior-appearance summary (attachments unchanged)",
                            matter=matter_id,
                        )

        # Copying an unchanged matter may have completed an item. Re-read the
        # meeting's rows after that write so both the enqueue decision and its
        # version describe the final authoritative transaction state.
        authoritative_items = await self.db.items.get_agenda_items(
            meeting_id,
            conn=conn,
            lock_for_update=True,
        )

        # The combined action list retains sorted matter/source order for both
        # executable work and no-work tombstones.
        for publication in matter_publications:
            if publication["kind"] == "enqueue":
                await self._enqueue_matter_job(
                    matter_id=publication["matter_id"],
                    work_version=publication["work_version"],
                    banana=publication["banana"],
                    meeting_date=publication["meeting_date"],
                    attachment_filter_audit=publication[
                        "attachment_filter_audit"
                    ],
                    conn=conn,
                )
            else:
                matter_id = publication["matter_id"]
                await self.db.queue.invalidate_desired_work(
                    f"matter://{matter_id}",
                    "matter",
                    {
                        "matter_id": matter_id,
                        "no_work_reason": publication["no_work_reason"],
                    },
                    work_version=publication["work_version"],
                    banana=publication["banana"],
                    conn=conn,
                )

        if publish_meeting:
            await self._enqueue_if_needed(
                authoritative_meeting,
                authoritative_meeting.date,
                authoritative_items,
                conn=conn,
                chunk_audit=chunk_audit,
                html_audit=html_audit,
                source_audit=source_audit,
            )

        return authoritative_meeting

    async def _enqueue_if_needed(
        self,
        stored_meeting: Meeting,
        meeting_date: Optional[datetime],
        agenda_items: List[AgendaItem],
        conn: Connection,
        chunk_audit: Optional[Dict[str, Any]] = None,
        html_audit: Optional[Dict[str, Any]] = None,
        source_audit: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Enqueue meeting for LLM processing if criteria are met."""
        should_enqueue, skip_reason = self.enqueue_decider.should_enqueue(
            stored_meeting, agenda_items, bool(agenda_items), chunk_audit
        )

        if not should_enqueue:
            if skip_reason:
                logger.debug(
                    "skipping enqueue", reason=skip_reason, meeting_id=stored_meeting.id
                )
            return

        priority = self.enqueue_decider.calculate_priority(meeting_date)

        work_version = meeting_work_version(stored_meeting, agenda_items)
        # Chunk diagnostics are retained across re-enqueues as sticky routing
        # history. Stamp the semantic audit with the exact domain inputs it
        # measured so processors never apply an old document shape to newer
        # HTML/API items that arrived without a fresh chunk run.
        versioned_chunk_audit = (
            {**chunk_audit, "work_version": work_version}
            if chunk_audit
            else None
        )
        await self.db.pipeline_lifecycle.enqueue_queue_job(
            source_url=f"meeting://{stored_meeting.id}",
            job_type="meeting",
            payload={"meeting_id": stored_meeting.id},
            aggregate_id=stored_meeting.id,
            meeting_id=stored_meeting.id,
            priority=priority,
            banana=stored_meeting.banana,
            work_version=work_version,
            processing_metadata=(
                {
                    k: v
                    for k, v in (
                        ("chunk", versioned_chunk_audit),
                        ("html", html_audit),
                        ("source", source_audit),
                    )
                    if v
                }
                or None
            ),
            conn=conn,
        )

        logger.info(
            "enqueued meeting for processing",
            meeting_id=stored_meeting.id,
            priority=priority,
        )

    async def _enqueue_matter_job(
        self,
        matter_id: str,
        work_version: str,
        banana: str,
        meeting_date: Optional[datetime],
        conn: Connection,
        attachment_filter_audit: Optional[Dict[str, Any]] = None,
    ) -> None:
        priority = self.matter_enqueue_decider.calculate_priority(meeting_date)

        await self.db.pipeline_lifecycle.enqueue_queue_job(
            source_url=f"matter://{matter_id}",
            job_type="matter",
            payload={"matter_id": matter_id},
            aggregate_id=matter_id,
            meeting_id=None,
            banana=banana,
            priority=priority,
            work_version=work_version,
            processing_metadata=(
                {"attachment_filter": attachment_filter_audit}
                if attachment_filter_audit
                else None
            ),
            conn=conn,
        )

        logger.info(
            "enqueued matter for processing", matter_id=matter_id, priority=priority
        )

    async def _numbering_period(
        self, meeting: Meeting, identity: Identifier, runs: Dict[str, Any]
    ) -> Optional[str]:
        """numbering_period with the city's detected runs and the run's high mark.

        `runs` is the per-meeting memo: {"loaded": bool, series: [starts]}.
        """
        if identity.year or meeting.date is None:
            return numbering_period(identity, meeting.date)
        if not runs.get("loaded"):
            runs.update(await self.db.matters.get_numbering_runs(meeting.banana), loaded=True)
        series = identity.file.partition(" ")[0]
        starts = runs.get(series) or []
        day = meeting.date.date() if isinstance(meeting.date, datetime) else meeting.date
        if not starts:
            # No detected restarts: a year the city printed beside this same
            # number elsewhere is the only period evidence there is.
            sibling = await self.db.matters.get_printed_sibling_year(
                meeting.banana, identity.file, day, SIBLING_WINDOW_DAYS
            )
            return numbering_period(identity, meeting.date, printed_sibling=sibling)
        latest = max((start for start in starts if start <= day), default=None)
        high = (
            await self.db.matters.get_run_high(meeting.banana, series, latest, day)
            if latest
            else None
        )
        return numbering_period(identity, meeting.date, starts, high)

    @staticmethod
    async def _claim_city_activation(banana: str, conn: Connection) -> bool:
        """Serialize and identify the no-meeting -> first-meeting transition."""
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"city-activation:{banana}",
        )
        return not bool(
            await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM meetings WHERE banana = $1)",
                banana,
            )
        )

    async def _enqueue_city_activation(
        self,
        city: Jurisdiction,
        conn: Connection,
    ) -> int:
        """Atomically record per-user activation deliveries with the first meeting."""
        recipients = await self.db.userland.get_city_activation_recipients(
            city.banana,
            conn=conn,
        )
        for recipient in recipients:
            await self.db.pipeline_lifecycle.enqueue_outbox(
                event_key=(
                    f"notification.city_activated:{city.banana}:{recipient['user_id']}"
                ),
                event_type="notification.city_activated",
                aggregate_type="jurisdiction",
                # Recipients have no causal ordering relationship. Give each
                # delivery its own FIFO aggregate so one bad address cannot
                # hold every other user behind its retry schedule.
                aggregate_id=f"{city.banana}:{recipient['user_id']}",
                payload={
                    "banana": city.banana,
                    "city_name": city.name,
                    "state": city.state,
                    "user_id": str(recipient["user_id"]),
                    "email": str(recipient["email"]),
                    "user_name": str(recipient["name"]),
                },
                conn=conn,
            )

        await self.db.userland.update_city_request_status(
            banana=city.banana,
            status="added",
            notes=f"First meeting synced {datetime.now().isoformat()}",
            conn=conn,
        )
        logger.info(
            "recorded city activation",
            banana=city.banana,
            notification_count=len(recipients),
        )
        return len(recipients)
