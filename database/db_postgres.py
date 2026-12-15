"""PostgreSQL Database Layer with Repository Pattern

Clean architecture using async repositories for all data access.
Database class provides connection pooling and convenience facades.
"""

import asyncio
import asyncpg
import json
import time
from decimal import Decimal
from typing import Optional, List, Dict, Any
from datetime import datetime
from pathlib import Path

from config import get_logger, config
from database.models import Jurisdiction, Meeting, AgendaItem
from database.repositories_async import (
    JurisdictionRepository,
    CommitteeRepository,
    CouncilMemberRepository,
    HappeningRepository,
    MeetingRepository,
    ItemRepository,
    MatterRepository,
    QueueRepository,
    BatchJobRepository,
    DocketRepository,
    DocumentBlobRepository,
    PipelineLifecycleRepository,
    SearchRepository,
)
from database.repositories_async.council_members import MINUTES_PREFERRED_VOTE
from database.repositories_async.deliberation import DeliberationRepository
from database.repositories_async.engagement import EngagementRepository
from database.repositories_async.feedback import FeedbackRepository
from database.repositories_async.pulse import PulseRepository
from database.repositories_async.userland import UserlandRepository
from database.migrate import assert_schema_current
from corpus.store import close_corpus, init_corpus, publish_extract_policy
from exceptions import DatabaseConnectionError

logger = get_logger(__name__).bind(component="database_postgres")


def _jsonb_encoder(obj):
    """JSONB encoder with Pydantic model support."""
    def default(o):
        if hasattr(o, 'model_dump'):
            return o.model_dump()
        raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")
    return json.dumps(obj, default=default)


class Database:
    """Async PostgreSQL database with repository pattern.

    Provides connection pooling and convenience facades.
    Use Database.create() classmethod for instantiation.
    """

    pool: asyncpg.Pool

    # Repository attributes
    jurisdictions: JurisdictionRepository
    council_members: CouncilMemberRepository
    meetings: MeetingRepository
    items: ItemRepository
    matters: MatterRepository
    queue: QueueRepository
    batch_jobs: BatchJobRepository
    document_blobs: DocumentBlobRepository
    pipeline_lifecycle: PipelineLifecycleRepository
    search: SearchRepository
    userland: UserlandRepository
    deliberation: DeliberationRepository
    happening: HappeningRepository

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        initialize_corpus: bool = True,
    ):
        self.pool = pool
        self.jurisdictions = JurisdictionRepository(pool)
        self.committees = CommitteeRepository(pool)
        self.council_members = CouncilMemberRepository(pool)
        self.happening = HappeningRepository(pool)
        self.meetings = MeetingRepository(pool)
        self.items = ItemRepository(pool)
        self.matters = MatterRepository(pool)
        self.queue = QueueRepository(pool)
        self.batch_jobs = BatchJobRepository(pool)
        self.document_blobs = DocumentBlobRepository(pool)
        self.dockets = DocketRepository(pool)
        self.pipeline_lifecycle = PipelineLifecycleRepository(pool)
        self.search = SearchRepository(pool)
        self.userland = UserlandRepository(pool)
        self.engagement = EngagementRepository(pool)
        self.feedback = FeedbackRepository(pool)
        self.deliberation = DeliberationRepository(pool)
        self.pulse = PulseRepository(pool)

        # The corpus singleton normally rides the DB lifecycle: adapters and
        # the analyzer reach it via corpus.get_corpus() since neither holds a
        # DB. Relational-only inspection callers can opt out without changing
        # the default runtime boundary.
        self._manages_corpus_lifecycle = initialize_corpus
        if initialize_corpus:
            init_corpus(self.document_blobs)

        # The persisted snapshot row, reused in process for a minute. The lock
        # makes the refresh single-flight within this process.
        self._platform_metrics_cache: Optional[tuple[float, dict]] = None
        self._platform_metrics_lock = asyncio.Lock()
        self._stats_cache: Optional[tuple[float, dict]] = None
        self._stats_lock = asyncio.Lock()

        logger.info("database initialized with repositories", pool_size=f"{pool._minsize}-{pool._maxsize}")

    @classmethod
    async def create(
        cls,
        dsn: Optional[str] = None,
        min_size: int = config.POSTGRES_POOL_MIN_SIZE,
        max_size: int = config.POSTGRES_POOL_MAX_SIZE,
        *,
        require_current_schema: bool = True,
        initialize_corpus: bool = True,
    ) -> "Database":
        """Create a database pool and optionally attach the corpus lifecycle."""
        if dsn is None:
            dsn = config.get_postgres_dsn()

        async def init_connection(conn):
            # Server-side guard for genuinely stuck statements. Postgres aborts the
            # statement and sends a clean error asyncpg fully consumes, so the
            # follow-up ROLLBACK runs safely - unlike client-side command_timeout.
            await conn.execute("SET statement_timeout = '300s'")
            await conn.set_type_codec(
                'jsonb',
                encoder=_jsonb_encoder,
                decoder=json.loads,
                schema='pg_catalog'
            )

        try:
            # No blanket command_timeout: a per-statement timeout firing mid-sync
            # cancels the in-flight query, which can leave the connection draining
            # an error (PROTOCOL_ERROR_CONSUME) when the transaction's ROLLBACK or
            # the pool's reset-on-release runs -> "another operation is in progress",
            # and that poisoned connection then stalls pool.close(). Guard genuinely
            # stuck statements with a Postgres-side statement_timeout instead.
            # The server ends sessions idle for 5 minutes (postgresql.conf
            # idle_session_timeout = 300000, to reclaim backend memory), the
            # same as asyncpg's default max_inactive_connection_lifetime. A pool
            # connection idle for just under 300s was then handed out already
            # closed: "connection was closed in the middle of operation" on a
            # slow sweep lane's next query (9 times in 3 days, 2026-12-09).
            # Retiring idle connections a minute earlier closes the race.
            pool = await asyncpg.create_pool(
                dsn,
                min_size=min_size,
                max_size=max_size,
                init=init_connection,
                max_inactive_connection_lifetime=240,
            )
            if require_current_schema:
                try:
                    async with pool.acquire() as conn:
                        await assert_schema_current(conn)
                except Exception:
                    await pool.close()
                    raise
            logger.info("connection pool created", min_size=min_size, max_size=max_size)
            db = cls(pool, initialize_corpus=initialize_corpus)
            if initialize_corpus:
                await publish_extract_policy(pool)
            return db
        except (asyncpg.PostgresError, OSError, ConnectionError) as e:
            logger.error("failed to create connection pool", error=str(e))
            raise DatabaseConnectionError(f"Failed to connect to PostgreSQL: {e}") from e

    async def close(self):
        # The corpus store closes first: it holds an aiohttp session, not pool
        # connections, but its repository dies with this pool either way.
        # A relational-only instance must not close a singleton it did not own.
        if self._manages_corpus_lifecycle:
            await close_corpus()
        # Graceful close waits to reset each connection; one left mid-operation
        # can't be reset and blocks indefinitely. Bound it, then force-terminate.
        try:
            await asyncio.wait_for(self.pool.close(), timeout=10)
        except asyncio.TimeoutError:
            logger.warning("pool close timed out; terminating connections")
            self.pool.terminate()
        logger.info("connection pool closed")

    async def init_schema(self):
        """Initialize database schema from SQL files. Safe to call multiple times."""
        schema_path = Path(__file__).parent / "schema_postgres.sql"
        if not schema_path.exists():
            raise FileNotFoundError(f"Schema file not found: {schema_path}")

        async with self.pool.acquire() as conn:
            await conn.execute(schema_path.read_text())
        logger.info("main schema initialized")

        userland_schema_path = Path(__file__).parent / "schema_userland.sql"
        if not userland_schema_path.exists():
            raise FileNotFoundError(f"Userland schema file not found: {userland_schema_path}")

        async with self.pool.acquire() as conn:
            await conn.execute(userland_schema_path.read_text())
        logger.info("userland schema initialized")

    # Tables the sync/process pipeline bulk-writes. Autovacuum is reactive: it
    # waits for a fraction of the table to change, so right after a batch load
    # the planner is still working from pre-load statistics. On 2026-09-12
    # `items` had 824,569 rows while the planner believed 15,393 -- a 54x error
    # that mis-plans every query touching it, in this codebase and in readers.
    ANALYZE_AFTER_SYNC = ("items", "meetings", "city_matters", "item_topics", "matter_topics")

    # Processing writes more than sync does: sync lands the shape, processing
    # fills in summaries, matters, appearances and the vote record. Same
    # reasoning as ANALYZE_AFTER_SYNC -- autovacuum is reactive and lags a bulk
    # load, so readers plan against pre-run statistics until it catches up.
    ANALYZE_AFTER_PROCESS = (
        "items",
        "meetings",
        "city_matters",
        "matter_appearances",
        "votes",
        "item_motions",
        "item_topics",
        "matter_topics",
        "meeting_topics",
    )

    async def refresh_planner_statistics(
        self, tables: Optional[tuple[str, ...]] = None
    ) -> list[str]:
        """ANALYZE the bulk-written tables so the planner sees what was loaded.

        Statistics only; no table data is touched. ANALYZE samples rather than
        reading everything, takes a SHARE UPDATE EXCLUSIVE lock (readers and
        writers are unaffected), and cannot run inside a transaction -- hence the
        bare execute on an autocommit connection.

        Never raises: a stale planner is a slow query, but a sync that fails
        because it could not refresh statistics is a broken pipeline.
        """
        analyzed: list[str] = []
        for table in tables or self.ANALYZE_AFTER_SYNC:
            if not table.replace("_", "").isalnum():  # identifier, never interpolated blindly
                logger.warning(f"refusing to ANALYZE suspicious identifier: {table!r}")
                continue
            try:
                async with self.pool.acquire() as conn:
                    exists = await conn.fetchval("SELECT to_regclass($1)", table)
                    if exists is None:
                        continue
                    await conn.execute(f"ANALYZE {table}")
                analyzed.append(table)
            except Exception as exc:
                logger.warning(f"ANALYZE {table} failed: {exc}")
        if analyzed:
            logger.info(f"refreshed planner statistics: {', '.join(analyzed)}")
        return analyzed

    async def get_stats(self, *, max_age_seconds: float = 300.0) -> dict:
        """Get database statistics for monitoring (cached per process for 5 min).

        A meeting counts as "summarized" if it has either a meeting-level summary
        (legacy pymupdf_gemini path that summarizes the whole packet PDF) OR at
        least one item-level summary (new item-first pipeline). Counting only
        meetings.summary undercounts ~5x because the modern pipeline never writes
        that column -- it writes per-item summaries to items.summary.
        """
        cached = self._stats_cache
        if cached is not None and (time.monotonic() - cached[0]) < max_age_seconds:
            return dict(cached[1])
        async with self._stats_lock:
            cached = self._stats_cache
            if cached is not None and (time.monotonic() - cached[0]) < max_age_seconds:
                return dict(cached[1])
            async with self.pool.acquire() as conn:
                result = await conn.fetchrow("""
                    SELECT
                        (SELECT COUNT(*) FROM jurisdictions WHERE status = 'active') as active_cities,
                        (SELECT COUNT(*) FROM meetings) as total_meetings,
                        (SELECT COUNT(*) FROM meetings m WHERE
                             m.summary IS NOT NULL
                             OR EXISTS (SELECT 1 FROM items i WHERE i.meeting_id = m.id AND i.summary IS NOT NULL)
                        ) as summarized_meetings,
                        (SELECT COUNT(*) FROM meetings WHERE processing_status = 'pending') as pending_meetings
                """)

                stats = dict(result)
                total = stats['total_meetings']
                summarized = stats['summarized_meetings']
                stats['summary_rate'] = f"{summarized / total * 100:.1f}%" if total > 0 else "0%"
                self._stats_cache = (time.monotonic(), stats)
                return dict(stats)

    # Platform metrics are a snapshot in platform_metrics_snapshot, recomputed
    # off the request path. The pass reads all of items (10 GB, 7.3M rows on
    # 2026-10-26): ~100 s and ~9 GB of reads on this 3.7 GB-RAM box. As a
    # 5-minute cache miss it ran in front of visitors and spilled temp until
    # Postgres hit ENOSPC. Numbers advance on the sync cadence, so hourly is
    # plenty; requests never recompute while a row exists, however old.
    PLATFORM_METRICS_REFRESH_SECONDS = 3600
    PLATFORM_METRICS_TTL_SECONDS = 60
    # At the 4 MB default the content pass spilled past 1.5 GB of temp; at
    # 64 MB its hashes stay in one batch (685 MB left, all CTE tuplestores).
    # The four queries run one at a time, so this is the per-refresh peak.
    PLATFORM_METRICS_WORK_MEM = "64MB"

    # A cache miss used to launch five queries which independently scanned the
    # 2 GB items relation. Under production I/O pressure the scans amplified one
    # another and a nominal 3-5 second query became a 20 second request. Project
    # the wide text rows to compact flags once, then derive totals, growth, weekly
    # trends, and the analytics-page rollups from that shared projection.
    _PLATFORM_METRICS_CONTENT = """
        WITH
            -- Eight COMPLETE weeks, ending with the last one that finished.
            -- The current week is excluded: plotting a 2-day bucket beside
            -- 7-day buckets reads as a cliff in every sparkline. window_start
            -- is also what the weekly filters below use, so no row can land
            -- inside the filter but outside the series and be silently dropped.
            weeks AS (
                SELECT generate_series(
                    date_trunc('week', NOW()) - INTERVAL '8 weeks',
                    date_trunc('week', NOW()) - INTERVAL '1 week',
                    INTERVAL '1 week'
                ) AS week_start
            ),
            window_bounds AS (
                SELECT date_trunc('week', NOW()) - INTERVAL '8 weeks' AS window_start,
                       date_trunc('week', NOW()) AS window_end
            ),
            matter_flags AS MATERIALIZED (
                SELECT
                    id,
                    banana,
                    created_at,
                    CASE WHEN jsonb_typeof(attachments) = 'array'
                        THEN jsonb_array_length(attachments) ELSE 0 END AS attachment_count,
                    canonical_summary IS NOT NULL
                        AND canonical_summary != '' AS has_content
                FROM city_matters
            ),
            -- The join build side is only the matters with content (108k of
            -- 1.9M). Joining all of matter_flags overflowed work_mem into
            -- batches, and a batched hash join writes the outer side to temp
            -- at full width -- every item's summary and attachments, ~GBs.
            content_matters AS MATERIALIZED (
                SELECT id FROM matter_flags WHERE has_content
            ),
            item_flags AS MATERIALIZED (
                SELECT
                    i.meeting_id,
                    CASE WHEN jsonb_typeof(i.attachments) = 'array'
                        THEN jsonb_array_length(i.attachments) ELSE 0 END AS attachment_count,
                    i.created_at,
                    i.matter_id IS NULL AS is_standalone,
                    i.summary IS NOT NULL AS has_summary,
                    i.summary IS NOT NULL AND i.summary != '' AS has_content,
                    i.filter_reason IS NOT NULL AS has_filter,
                    cm.id IS NOT NULL AS has_matter_content
                FROM items i
                LEFT JOIN content_matters cm ON cm.id = i.matter_id
            ),
            item_stats AS MATERIALIZED (
                SELECT
                    meeting_id,
                    COUNT(*) AS item_count,
                    COUNT(*) FILTER (
                        WHERE has_content AND NOT has_matter_content
                    ) AS standalone_summary_count,
                    BOOL_OR(has_summary) AS has_summary,
                    BOOL_OR(has_content) AS has_content,
                    BOOL_OR(has_matter_content) AS has_matter_content
                FROM item_flags
                GROUP BY meeting_id
            ),
            item_rollup AS (
                SELECT
                    COUNT(*) AS agenda_items,
                    COALESCE(SUM(attachment_count), 0)::bigint AS item_attachments,
                    COUNT(*) FILTER (WHERE has_summary) AS summarized_items,
                    COUNT(*) FILTER (WHERE has_filter) AS filtered_items,
                    COUNT(*) FILTER (
                        WHERE is_standalone AND has_content
                    ) AS standalone_items,
                    COUNT(*) FILTER (
                        WHERE created_at >= NOW() - INTERVAL '30 days'
                    ) AS items_30d
                FROM item_flags
            ),
            item_weekly AS (
                SELECT date_trunc('week', created_at) AS wk, COUNT(*) AS cnt
                FROM item_flags, window_bounds
                WHERE created_at >= window_start AND created_at < window_end
                GROUP BY 1
            ),
            matter_rollup AS (
                SELECT
                    COUNT(*) AS matters,
                    COALESCE(SUM(attachment_count), 0)::bigint AS matter_attachments,
                    COUNT(*) FILTER (WHERE has_content) AS matters_with_summary,
                    COUNT(*) FILTER (
                        WHERE created_at >= NOW() - INTERVAL '30 days'
                    ) AS matters_30d
                FROM matter_flags
            ),
            matter_weekly AS (
                SELECT date_trunc('week', created_at) AS wk, COUNT(*) AS cnt
                FROM matter_flags, window_bounds
                WHERE created_at >= window_start AND created_at < window_end
                GROUP BY 1
            ),
            meeting_flags AS MATERIALIZED (
                SELECT
                    m.id,
                    m.banana,
                    m.created_at,
                    m.date,
                    m.title IS NOT NULL AND m.title != ''
                        AND m.date IS NOT NULL AS is_synced,
                    m.packet_url IS NOT NULL AND m.packet_url != '' AS has_packet,
                    m.summary IS NOT NULL AND m.summary != '' AS has_meeting_content,
                    m.summary IS NOT NULL
                        OR COALESCE(s.has_summary, FALSE) AS is_processed,
                    (m.summary IS NOT NULL AND m.summary != '')
                        OR COALESCE(s.has_content, FALSE)
                        OR COALESCE(s.has_matter_content, FALSE) AS has_content,
                    COALESCE(s.item_count, 0) AS item_count,
                    COALESCE(s.standalone_summary_count, 0) AS standalone_summary_count
                FROM meetings m
                LEFT JOIN item_stats s ON s.meeting_id = m.id
            ),
            meeting_rollup AS (
                SELECT
                    COUNT(*) AS meetings,
                    COUNT(DISTINCT banana) AS active_cities,
                    COUNT(*) FILTER (WHERE item_count > 0) AS meetings_with_items,
                    COUNT(*) FILTER (WHERE has_packet) AS packets_count,
                    COUNT(*) FILTER (WHERE has_meeting_content) AS summaries_count,
                    COUNT(*) FILTER (WHERE is_processed) AS summarized_meetings,
                    COUNT(*) FILTER (WHERE has_content) AS live_meetings,
                    COALESCE(
                        SUM(item_count) FILTER (WHERE is_processed), 0
                    )::BIGINT AS items_analyzed,
                    COUNT(*) FILTER (
                        WHERE created_at >= NOW() - INTERVAL '30 days'
                    ) AS meetings_30d,
                    -- meetings.date holds scheduled future meetings, so an
                    -- unbounded ">= NOW() - 30 days" counts everything ahead of
                    -- us too, and disagrees with the sparkline beside it (which
                    -- cannot plot future weeks).
                    COUNT(*) FILTER (
                        WHERE date >= NOW() - INTERVAL '30 days'
                          AND date <= NOW()
                          AND has_content
                    ) AS meeting_summaries_30d
                FROM meeting_flags
            ),
            meeting_weekly AS (
                SELECT date_trunc('week', created_at) AS wk, COUNT(*) AS cnt
                FROM meeting_flags, window_bounds
                WHERE created_at >= window_start AND created_at < window_end
                GROUP BY 1
            ),
            summary_weekly AS (
                SELECT date_trunc('week', date) AS wk, COUNT(*) AS cnt
                FROM meeting_flags, window_bounds
                WHERE date >= window_start AND date < window_end AND has_content
                GROUP BY 1
            ),
            active_bananas AS (
                SELECT DISTINCT banana FROM meeting_flags
            ),
            live_bananas AS (
                SELECT banana FROM meeting_flags WHERE has_content
                UNION
                SELECT banana FROM matter_flags WHERE has_content
            ),
            -- Summarized a meeting held in the last 30 days: covered and current.
            fresh_bananas AS (
                SELECT DISTINCT banana FROM meeting_flags
                WHERE has_content AND date >= NOW() - INTERVAL '30 days' AND date <= NOW()
            ),
            frequently_updated AS (
                SELECT banana
                FROM meeting_flags
                WHERE has_content
                GROUP BY banana
                HAVING COUNT(*) >= 7
            ),
            jurisdiction_rollup AS (
                SELECT
                    COUNT(*) AS total_cities,
                    COUNT(*) FILTER (WHERE j.type = 'city') AS total_cities_only,
                    COUNT(*) FILTER (WHERE j.type = 'county') AS total_counties,
                    COUNT(*) FILTER (
                        WHERE j.type = 'school_district'
                    ) AS total_school_districts,
                    COUNT(*) FILTER (
                        WHERE ab.banana IS NOT NULL AND j.type = 'city'
                    ) AS active_cities_only,
                    COUNT(*) FILTER (
                        WHERE ab.banana IS NOT NULL AND j.type = 'county'
                    ) AS active_counties,
                    COUNT(*) FILTER (
                        WHERE ab.banana IS NOT NULL
                          AND j.type = 'school_district'
                    ) AS active_school_districts,
                    COUNT(*) FILTER (
                        WHERE lb.banana IS NOT NULL AND j.type = 'city'
                    ) AS live_cities,
                    COUNT(*) FILTER (
                        WHERE lb.banana IS NOT NULL AND j.type = 'county'
                    ) AS live_counties,
                    COUNT(*) FILTER (
                        WHERE lb.banana IS NOT NULL
                          AND j.type = 'school_district'
                    ) AS live_school_districts,
                    COUNT(*) FILTER (
                        WHERE lb.banana IS NOT NULL
                    ) AS live_jurisdictions_total,
                    COUNT(*) FILTER (
                        WHERE fu.banana IS NOT NULL
                    ) AS frequently_updated,
                    -- Every population figure carries the same geom filter as
                    -- total_pop. Without it the numerators drew from a wider
                    -- set than their own denominator and could exceed it.
                    -- Note only type='city' rows carry a population at all:
                    -- counties and school districts are NULL, so these are
                    -- city-resident counts, not total reach.
                    COALESCE(SUM(j.population) FILTER (
                        WHERE fu.banana IS NOT NULL AND j.geom IS NOT NULL
                    ), 0) AS frequently_updated_pop,
                    COALESCE(SUM(j.population) FILTER (
                        WHERE j.geom IS NOT NULL
                    ), 0) AS total_pop,
                    COALESCE(SUM(j.population) FILTER (
                        WHERE ab.banana IS NOT NULL AND j.geom IS NOT NULL
                    ), 0) AS pop_with_data,
                    COALESCE(SUM(j.population) FILTER (
                        WHERE lb.banana IS NOT NULL AND j.geom IS NOT NULL
                    ), 0) AS pop_with_summaries
                FROM jurisdictions j
                LEFT JOIN active_bananas ab ON ab.banana = j.banana
                LEFT JOIN live_bananas lb ON lb.banana = j.banana
                LEFT JOIN frequently_updated fu ON fu.banana = j.banana
            ),
            -- Coverage per class (the five-way type) and the kinds worth featuring.
            -- The city/county/school_district columns above predate the special
            -- districts and agencies onboarded in 2026-09/10.
            class_rollup AS (
                SELECT COALESCE(JSONB_AGG(JSONB_BUILD_OBJECT(
                    'type', t.type, 'total', t.total, 'active', t.active, 'live', t.live, 'fresh', t.fresh
                ) ORDER BY t.total DESC), '[]'::JSONB) AS coverage_by_class
                FROM (
                    SELECT j.type,
                           COUNT(*) AS total,
                           COUNT(ab.banana) AS active,
                           COUNT(lb.banana) AS live,
                           COUNT(fb.banana) AS fresh
                    FROM jurisdictions j
                    LEFT JOIN active_bananas ab ON ab.banana = j.banana
                    LEFT JOIN live_bananas lb ON lb.banana = j.banana
                    LEFT JOIN fresh_bananas fb ON fb.banana = j.banana
                    GROUP BY j.type
                ) t
            ),
            kind_rollup AS (
                -- Beneath the general-purpose classes, where the variety is.
                SELECT COALESCE(JSONB_AGG(JSONB_BUILD_OBJECT(
                    'kind', t.kind, 'label', t.label, 'type', t.type, 'total', t.total, 'live', t.live
                ) ORDER BY t.total DESC, t.kind), '[]'::JSONB) AS top_kinds
                FROM (
                    SELECT j.kind, k.label, k.type, COUNT(*) AS total, COUNT(lb.banana) AS live
                    FROM jurisdictions j
                    JOIN jurisdiction_kinds k ON k.kind = j.kind
                    LEFT JOIN live_bananas lb ON lb.banana = j.banana
                    WHERE k.type IN ('special_district', 'state')
                    GROUP BY j.kind, k.label, k.type
                    ORDER BY COUNT(*) DESC, j.kind
                    LIMIT 10
                ) t
            ),
            -- Per-jurisdiction counts and coverage tier derived from the already-materialized
            -- meeting_flags and matter_flags so /api/map-stats, /api/city-coverage, and
            -- motioncount's directory + coverage endpoints read a small table instead of re-scanning items.
            per_banana_meetings AS (
                SELECT
                    banana,
                    COUNT(*)::int AS meeting_count,
                    COALESCE(SUM(item_count), 0)::bigint AS item_count,
                    MAX(date) FILTER (WHERE date <= NOW())::date AS last_meeting,
                    COUNT(*) FILTER (WHERE is_synced)::int AS synced_meeting_count,
                    COUNT(*) FILTER (WHERE has_meeting_content)::int AS meeting_summary_count,
                    COALESCE(SUM(standalone_summary_count), 0)::int AS item_summary_count
                FROM meeting_flags
                GROUP BY banana
            ),
            per_banana_matters AS (
                SELECT
                    banana,
                    COUNT(*)::int AS matter_summary_count
                FROM matter_flags
                WHERE has_content
                GROUP BY banana
            ),
            jurisdiction_stats_rollup AS (
                SELECT COALESCE(JSONB_AGG(JSONB_BUILD_OBJECT(
                    'banana', t.banana,
                    'meeting_count', t.meeting_count,
                    'item_count', t.item_count,
                    'last_meeting', t.last_meeting,
                    'synced_meeting_count', t.synced_meeting_count,
                    'coverage_type', t.coverage_type,
                    'summary_count', t.summary_count
                )), '[]'::JSONB) AS jurisdiction_stats
                FROM (
                    SELECT
                        COALESCE(m.banana, mat.banana) AS banana,
                        COALESCE(m.meeting_count, 0) AS meeting_count,
                        COALESCE(m.item_count, 0)::bigint AS item_count,
                        m.last_meeting,
                        COALESCE(m.synced_meeting_count, 0) AS synced_meeting_count,
                        CASE
                            WHEN COALESCE(mat.matter_summary_count, 0) > 0 THEN 'matter'
                            WHEN COALESCE(m.item_summary_count, 0) > 0 THEN 'item'
                            WHEN COALESCE(m.meeting_summary_count, 0) > 0 THEN 'monolithic'
                            WHEN COALESCE(m.synced_meeting_count, 0) > 0 THEN 'synced'
                            ELSE 'pending'
                        END AS coverage_type,
                        CASE
                            WHEN COALESCE(mat.matter_summary_count, 0) > 0
                                THEN mat.matter_summary_count + COALESCE(m.item_summary_count, 0)
                            WHEN COALESCE(m.item_summary_count, 0) > 0 THEN m.item_summary_count
                            WHEN COALESCE(m.meeting_summary_count, 0) > 0 THEN m.meeting_summary_count
                            WHEN COALESCE(m.synced_meeting_count, 0) > 0 THEN m.synced_meeting_count
                            ELSE 0
                        END AS summary_count
                    FROM per_banana_meetings m
                    FULL OUTER JOIN per_banana_matters mat ON mat.banana = m.banana
                ) t
            )
        SELECT
            ir.*,
            mr.*,
            mar.*,
            jr.*,
            cr.coverage_by_class,
            kr.top_kinds,
            jsr.jurisdiction_stats,
            (
                SELECT ARRAY_AGG(COALESCE(iw.cnt, 0) ORDER BY w.week_start)
                FROM weeks w LEFT JOIN item_weekly iw ON iw.wk = w.week_start
            ) AS item_trend,
            (
                SELECT ARRAY_AGG(COALESCE(mw.cnt, 0) ORDER BY w.week_start)
                FROM weeks w LEFT JOIN meeting_weekly mw ON mw.wk = w.week_start
            ) AS meeting_trend,
            (
                SELECT ARRAY_AGG(COALESCE(matw.cnt, 0) ORDER BY w.week_start)
                FROM weeks w LEFT JOIN matter_weekly matw ON matw.wk = w.week_start
            ) AS matter_trend,
            (
                SELECT ARRAY_AGG(COALESCE(sw.cnt, 0) ORDER BY w.week_start)
                FROM weeks w LEFT JOIN summary_weekly sw ON sw.wk = w.week_start
            ) AS summary_trend
        FROM item_rollup ir
        CROSS JOIN meeting_rollup mr
        CROSS JOIN matter_rollup mar
        CROSS JOIN jurisdiction_rollup jr
        CROSS JOIN class_rollup cr
        CROSS JOIN kind_rollup kr
        CROSS JOIN jurisdiction_stats_rollup jsr
    """

    _PLATFORM_METRICS_INFRASTRUCTURE = """
        SELECT
            (SELECT COUNT(*) FROM matter_appearances) AS matter_appearances,
            (SELECT COUNT(*) FROM committees) AS committees,
            (SELECT COUNT(*) FROM council_members) AS council_members,
            (SELECT COUNT(*) FROM committee_members) AS committee_assignments,
            (SELECT COUNT(*) FROM sponsorships) AS sponsorships,
            (SELECT COUNT(*) FROM minutes_documents) AS minutes_documents,
            corpus.*
        FROM (
            SELECT COUNT(*) AS corpus_documents,
                   COUNT(*) FILTER (WHERE text_key IS NOT NULL) AS corpus_text_documents,
                   -- Extraction path, not a claim about the document's origin:
                   -- mixed PDFs belong to OCR; incomplete native paths stay unclassified.
                   COUNT(*) FILTER (
                       WHERE text_key IS NOT NULL AND extract_method IN (
                           'pymupdf', 'python-docx', 'antiword', 'striprtf',
                           'python-pptx', 'openpyxl'
                       ) AND COALESCE(ocr_page_count, 0) = 0
                       AND COALESCE(cardinality(ocr_pending_pages), 0) = 0
                   ) AS corpus_native_documents,
                   COUNT(*) FILTER (
                       WHERE text_key IS NOT NULL AND ocr_page_count > 0
                   ) AS corpus_ocr_documents,
                   COALESCE(SUM(ocr_page_count), 0)::bigint AS corpus_ocr_pages,
                   COUNT(*) FILTER (WHERE page_count IS NOT NULL) AS corpus_documents_with_pages,
                   COALESCE(SUM(page_count), 0)::bigint AS corpus_pages,
                   COALESCE(SUM(bytes) FILTER (WHERE original_key IS NOT NULL), 0)::bigint
                       AS corpus_archived_bytes
            FROM document_blob
        ) corpus
    """

    # Votes use their own compact projection so the total, growth, city ranking,
    # and weekly sparkline need one pass over votes instead of four.
    _PLATFORM_METRICS_VOTES = f"""
        WITH
            weeks AS (
                SELECT generate_series(
                    date_trunc('week', NOW()) - INTERVAL '8 weeks',
                    date_trunc('week', NOW()) - INTERVAL '1 week',
                    INTERVAL '1 week'
                ) AS week_start
            ),
            window_bounds AS (
                SELECT date_trunc('week', NOW()) - INTERVAL '8 weeks' AS window_start,
                       date_trunc('week', NOW()) AS window_end
            ),
            vote_flags AS MATERIALIZED (
                SELECT v.council_member_id, v.created_at, v.meeting_id,
                       v.matter_id, v.item_key, v.motion_index,
                       v.source, v.receipt, v.vote
                FROM votes v WHERE {MINUTES_PREFERRED_VOTE}
            ),
            selected_motions AS (
                SELECT im.meeting_id, im.matter_id, im.item_id AS item_key,
                       im.motion_index, im.source,
                       COALESCE((im.tally->>'yes')::int, 0) AS ayes,
                       COALESCE((im.tally->>'no')::int, 0) AS nays
                FROM item_motions im
                WHERE vote_is_preferred(im.source, im.meeting_id, im.matter_id, im.item_id)
                UNION ALL
                SELECT v.meeting_id, v.matter_id, v.item_key, v.motion_index, v.source,
                       count(*) FILTER (WHERE lower(v.vote) IN ('yes', 'aye', 'yea'))::int,
                       count(*) FILTER (WHERE lower(v.vote) IN ('no', 'nay', 'against'))::int
                FROM vote_flags v
                WHERE NOT EXISTS (
                    SELECT 1 FROM item_motions im
                    WHERE im.meeting_id = v.meeting_id AND im.matter_id = v.matter_id
                      AND im.item_id = v.item_key AND im.motion_index = v.motion_index
                      AND im.source = v.source
                )
                GROUP BY v.meeting_id, v.matter_id, v.item_key, v.motion_index, v.source
            ),
            motion_rollup AS (
                SELECT count(*) AS motions,
                       count(*) FILTER (WHERE ayes > 0 AND nays > 0) AS divided_motions
                FROM selected_motions
            ),
            vote_rollup AS (
                SELECT
                    COUNT(*) AS votes,
                    COUNT(DISTINCT SPLIT_PART(council_member_id, '_', 1))
                        AS cities_with_votes,
                    COUNT(DISTINCT council_member_id) AS officials_with_votes,
                    COUNT(DISTINCT meeting_id) AS meetings_with_votes,
                    -- Minutes-derived ballots are the roll calls we parsed out
                    -- of a minutes PDF ourselves; each carries an exact source
                    -- text span in `receipt`. Vendor API votes carry none, so
                    -- this is the share of the record a reader can verify.
                    COUNT(*) FILTER (WHERE source = 'minutes') AS minutes_votes,
                    COUNT(*) FILTER (WHERE receipt IS NOT NULL) AS votes_with_receipt,
                    COUNT(*) FILTER (
                        WHERE created_at >= NOW() - INTERVAL '30 days'
                    ) AS votes_30d
                FROM vote_flags
            ),
            vote_weekly AS (
                SELECT date_trunc('week', created_at) AS wk, COUNT(*) AS cnt
                FROM vote_flags, window_bounds
                WHERE created_at >= window_start AND created_at < window_end
                GROUP BY 1
            ),
            vote_by_city AS (
                SELECT
                    SPLIT_PART(council_member_id, '_', 1) AS city,
                    COUNT(*) AS votes,
                    COUNT(DISTINCT council_member_id) AS voters
                FROM vote_flags
                GROUP BY 1
                ORDER BY votes DESC
                LIMIT 10
            )
        SELECT
            vr.*,
            mr.*,
            (
                SELECT ARRAY_AGG(COALESCE(vw.cnt, 0) ORDER BY w.week_start)
                FROM weeks w LEFT JOIN vote_weekly vw ON vw.wk = w.week_start
            ) AS vote_trend,
            (
                SELECT COALESCE(
                    JSONB_AGG(JSONB_BUILD_OBJECT(
                        'city', city,
                        'votes', votes,
                        'voters', voters
                    ) ORDER BY votes DESC),
                    '[]'::JSONB
                )
                FROM vote_by_city
            ) AS votes_by_city
        FROM vote_rollup vr
        CROSS JOIN motion_rollup mr
    """

    # Whether summaries arrive in time to act on, and the Census universe each
    # class is measured against. Only meetings first seen before they happened
    # count toward timeliness: an archived meeting backfilled a year late was
    # never a chance to weigh in, and counting it made 66% look late (2026-10-24).
    _PLATFORM_METRICS_COVERAGE = """
        WITH per_meeting AS (
            -- LATERAL keeps the items lookup on idx_items_meeting_summarized;
            -- a plain join + GROUP BY planned a seq scan of all items (34 s).
            SELECT m.date, m.created_at AS seen,
                   LEAST(
                       CASE WHEN COALESCE(m.summary, '') <> '' THEN m.summary_updated_at END,
                       first_item.summarized
                   ) AS summarized
            FROM meetings m
            LEFT JOIN LATERAL (
                SELECT MIN(i.summary_updated_at) AS summarized
                FROM items i
                WHERE i.meeting_id = m.id AND i.summary IS NOT NULL
            ) first_item ON TRUE
            WHERE m.date >= NOW() - INTERVAL '60 days' AND m.date <= NOW()
              AND m.created_at < m.date
        ),
        census AS (
            SELECT CASE
                       WHEN sheet = 'general' AND unit_type LIKE '1%' THEN 'county'
                       WHEN sheet = 'general' THEN 'city'
                       WHEN sheet IN ('school', 'dependent_school') THEN 'school_district'
                       ELSE 'special_district'
                   END AS type,
                   COUNT(*) AS n
            FROM census_government_units
            WHERE is_active
            GROUP BY 1
        )
        SELECT
            COUNT(*) FILTER (WHERE summarized IS NOT NULL) AS timely_summarized,
            COUNT(*) FILTER (WHERE summarized < date) AS summarized_before_meeting,
            PERCENTILE_CONT(0.5) WITHIN GROUP (
                ORDER BY EXTRACT(EPOCH FROM summarized - seen) / 3600
            ) FILTER (WHERE summarized IS NOT NULL) AS median_hours_to_summary,
            PERCENTILE_CONT(0.5) WITHIN GROUP (
                ORDER BY EXTRACT(EPOCH FROM date - seen) / 86400
            ) FILTER (WHERE summarized IS NOT NULL) AS median_days_notice,
            (SELECT COALESCE(JSONB_OBJECT_AGG(type, n), '{}'::JSONB) FROM census) AS census_by_class
        FROM per_meeting
    """

    async def _fetch_platform_metrics_rows(self) -> list[asyncpg.Record]:
        # Sequential on one connection: four concurrent full scans on a 3-core
        # box amplified each other's I/O and multiplied peak temp and memory.
        rows = []
        async with self.pool.acquire() as conn:
            for query in (
                self._PLATFORM_METRICS_CONTENT,
                self._PLATFORM_METRICS_INFRASTRUCTURE,
                self._PLATFORM_METRICS_VOTES,
                self._PLATFORM_METRICS_COVERAGE,
            ):
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL work_mem = '{self.PLATFORM_METRICS_WORK_MEM}'")
                    rows.append(await conn.fetchrow(query))
        return rows

    async def _read_platform_metrics_snapshot(self) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow("""
            SELECT metrics, EXTRACT(EPOCH FROM NOW() - computed_at)::float8 AS age_seconds
            FROM platform_metrics_snapshot WHERE id = 1
        """)

    async def _write_platform_metrics_snapshot(
        self,
        metrics: dict,
        elapsed_ms: int,
        jurisdiction_stats: Optional[list[dict]] = None,
    ) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO platform_metrics_snapshot (id, metrics, computed_at, elapsed_ms)
                    VALUES (1, $1, NOW(), $2)
                    ON CONFLICT (id) DO UPDATE
                    SET metrics = EXCLUDED.metrics, computed_at = EXCLUDED.computed_at,
                        elapsed_ms = EXCLUDED.elapsed_ms
                """, metrics, elapsed_ms)
                if jurisdiction_stats is not None:
                    # Guarded upsert: unchanged jurisdictions produce zero dead tuples.
                    await conn.execute("""
                        INSERT INTO jurisdiction_stats_snapshot (
                            banana, meeting_count, item_count, last_meeting,
                            synced_meeting_count, coverage_type, summary_count, computed_at
                        )
                        SELECT x.banana, x.meeting_count, x.item_count, x.last_meeting,
                               x.synced_meeting_count, x.coverage_type, x.summary_count, NOW()
                        FROM jsonb_to_recordset($1::jsonb) AS x(
                            banana text,
                            meeting_count integer,
                            item_count bigint,
                            last_meeting date,
                            synced_meeting_count integer,
                            coverage_type text,
                            summary_count integer
                        )
                        ON CONFLICT (banana) DO UPDATE
                        SET meeting_count = EXCLUDED.meeting_count,
                            item_count = EXCLUDED.item_count,
                            last_meeting = EXCLUDED.last_meeting,
                            synced_meeting_count = EXCLUDED.synced_meeting_count,
                            coverage_type = EXCLUDED.coverage_type,
                            summary_count = EXCLUDED.summary_count,
                            computed_at = EXCLUDED.computed_at
                        WHERE (jurisdiction_stats_snapshot.meeting_count,
                               jurisdiction_stats_snapshot.item_count,
                               jurisdiction_stats_snapshot.last_meeting,
                               jurisdiction_stats_snapshot.synced_meeting_count,
                               jurisdiction_stats_snapshot.coverage_type,
                               jurisdiction_stats_snapshot.summary_count)
                           IS DISTINCT FROM
                              (EXCLUDED.meeting_count,
                               EXCLUDED.item_count,
                               EXCLUDED.last_meeting,
                               EXCLUDED.synced_meeting_count,
                               EXCLUDED.coverage_type,
                               EXCLUDED.summary_count)
                    """, jurisdiction_stats)
                    await conn.execute("""
                        DELETE FROM jurisdiction_stats_snapshot
                        WHERE banana NOT IN (
                            SELECT x.banana
                            FROM jsonb_to_recordset($1::jsonb) AS x(banana text)
                        )
                    """, jurisdiction_stats)

    async def _compute_platform_metrics(self) -> tuple[dict, Optional[list[dict]]]:
        content, infrastructure, votes, coverage = await self._fetch_platform_metrics_rows()

        # SUM over bigint returns numeric; the snapshot is JSON.
        metrics = {
            key: (int(value) if value == value.to_integral_value() else float(value))
            if isinstance(value, Decimal) else value
            for row in (content, infrastructure, votes, coverage)
            for key, value in dict(row).items()
        }
        # Kept out of platform_metrics_snapshot.metrics so /api/platform-metrics stays compact.
        jurisdiction_stats = metrics.pop('jurisdiction_stats', None)

        # Rates use the processed-meeting denominator, not every item ever seen
        if metrics['meetings'] > 0:
            metrics['meeting_summary_rate'] = round(metrics['summarized_meetings'] / metrics['meetings'] * 100, 1)
        else:
            metrics['meeting_summary_rate'] = 0

        if metrics['items_analyzed'] > 0:
            metrics['item_summary_rate'] = round(metrics['summarized_items'] / metrics['items_analyzed'] * 100, 1)
        else:
            metrics['item_summary_rate'] = 0

        # Share of the vote record a reader can check against source text.
        if metrics['votes'] > 0:
            metrics['vote_receipt_rate'] = round(metrics['votes_with_receipt'] / metrics['votes'] * 100, 1)
        else:
            metrics['vote_receipt_rate'] = 0

        metrics['trends'] = {
            'meetings': metrics.pop('meeting_trend'),
            'items': metrics.pop('item_trend'),
            'matters': metrics.pop('matter_trend'),
            'votes': metrics.pop('vote_trend'),
            'summaries': metrics.pop('summary_trend'),
        }
        return metrics, jurisdiction_stats

    async def refresh_platform_metrics(self, *, min_age_seconds: float = 0) -> dict:
        """Recompute the snapshot unless one younger than min_age_seconds exists.

        Age comes from the table, not process memory, so a restart or a
        concurrent caller that waited on the lock does not repeat a pass that
        just finished. Returns the snapshot either way.
        """
        async with self._platform_metrics_lock:
            row = await self._read_platform_metrics_snapshot()
            if row is not None and row['age_seconds'] < min_age_seconds:
                metrics = row['metrics']
            else:
                started = time.monotonic()
                metrics, jurisdiction_stats = await self._compute_platform_metrics()
                elapsed_ms = round((time.monotonic() - started) * 1000)
                await self._write_platform_metrics_snapshot(metrics, elapsed_ms, jurisdiction_stats)
                logger.info("platform metrics computed", elapsed_ms=elapsed_ms)
            self._platform_metrics_cache = (time.monotonic(), metrics)
            return metrics

    async def get_platform_metrics(self) -> dict:
        """Get platform metrics for the impact/about and analytics pages.

        Reads the persisted snapshot. Only an empty table (first boot after the
        migration) computes here, single-flight through refresh_platform_metrics.
        """
        cached = self._platform_metrics_cache
        if cached and time.monotonic() - cached[0] < self.PLATFORM_METRICS_TTL_SECONDS:
            return cached[1]

        row = await self._read_platform_metrics_snapshot()
        if row is None:
            return await self.refresh_platform_metrics(
                min_age_seconds=self.PLATFORM_METRICS_REFRESH_SECONDS
            )
        self._platform_metrics_cache = (time.monotonic(), row['metrics'])
        return row['metrics']

    async def get_city(
        self,
        banana: Optional[str] = None,
        name: Optional[str] = None,
        state: Optional[str] = None,
        zipcode: Optional[str] = None
    ) -> Optional[Jurisdiction]:
        """Get jurisdiction by banana, name+state, or zipcode."""
        if banana:
            return await self.jurisdictions.get_city(banana)
        elif zipcode:
            return await self.jurisdictions.get_city_by_zipcode(zipcode)
        elif name and state:
            cities = await self.jurisdictions.get_cities(name=name, state=state, limit=1)
            return cities[0] if cities else None
        return None

    async def get_cities(
        self,
        state: Optional[str] = None,
        name: Optional[str] = None,
        vendor: Optional[str] = None,
        status: str = "active",
        limit: Optional[int] = None,
        include_zipcodes: bool = False,
    ) -> List[Jurisdiction]:
        """Get jurisdictions with optional filtering."""
        return await self.jurisdictions.get_cities(
            state=state,
            name=name,
            vendor=vendor,
            status=status,
            limit=limit,
            include_zipcodes=include_zipcodes,
        )

    async def get_city_names(self, status: str = "active") -> List[str]:
        """Get jurisdiction names for fuzzy matching."""
        return await self.jurisdictions.get_city_names(status=status)

    async def get_meeting(self, meeting_id: str) -> Optional[Meeting]:
        return await self.meetings.get_meeting(meeting_id)

    async def get_meetings(
        self,
        bananas: Optional[List[str]] = None,
        limit: int = 50,
        exclude_cancelled: bool = False
    ) -> List[Meeting]:
        """Get meetings for multiple cities."""
        if not bananas:
            return await self.meetings.get_recent_meetings(limit=limit)

        all_meetings = []
        for banana in bananas:
            all_meetings.extend(await self.meetings.get_meetings_for_city(banana, limit=limit))

        all_meetings.sort(key=lambda m: m.date if m.date else datetime.min, reverse=True)
        return all_meetings[:limit]

    async def get_agenda_items(
        self,
        meeting_id: str,
        load_matters: bool = False
    ) -> List[AgendaItem]:
        """Get agenda items for meeting. Use get_items_for_meetings() for batch loading."""
        items = await self.items.get_agenda_items(meeting_id)

        if load_matters and items:
            matter_ids = [item.matter_id for item in items if item.matter_id]
            if matter_ids:
                matters = await self.matters.get_matters_batch(matter_ids)
                for item in items:
                    if item.matter_id and item.matter_id in matters:
                        item.matter = matters[item.matter_id]

        return items

    async def get_items_for_meetings(
        self,
        meeting_ids: List[str],
        load_matters: bool = False
    ) -> Dict[str, List[AgendaItem]]:
        """Batch fetch items for multiple meetings - eliminates N+1."""
        if not meeting_ids:
            return {}

        items_by_meeting = await self.items.get_items_for_meetings(meeting_ids)

        if load_matters:
            all_matter_ids = [
                item.matter_id
                for items in items_by_meeting.values()
                for item in items
                if item.matter_id
            ]
            if all_matter_ids:
                matters = await self.matters.get_matters_batch(all_matter_ids)
                for items in items_by_meeting.values():
                    for item in items:
                        if item.matter_id and item.matter_id in matters:
                            item.matter = matters[item.matter_id]

        return items_by_meeting

    async def get_has_summarized_items(
        self, meeting_ids: List[str]
    ) -> Dict[str, bool]:
        """Check which meetings have items with summaries - lightweight for listings."""
        return await self.items.get_has_summarized_items(meeting_ids)

    async def get_matters_batch(self, matter_ids: List[str]) -> Dict[str, Any]:
        return await self.matters.get_matters_batch(matter_ids)

    async def search_meetings_by_topic(
        self,
        topic: str,
        city_banana: Optional[str] = None,
        limit: int = 50
    ) -> List[Meeting]:
        return await self.search.search_meetings_by_topic(topic, city_banana, limit)

    async def get_popular_topics(self, limit: int = 20) -> List[dict]:
        return await self.search.get_popular_topics(limit)

    async def get_items_by_topic(
        self,
        meeting_id: str,
        topic: str
    ) -> List[AgendaItem]:
        return await self.items.get_items_by_topic(meeting_id, topic)

    async def get_random_meeting_with_items(self) -> Optional[Meeting]:
        return await self.meetings.get_random_meeting_with_items()

    async def get_matter(self, matter_id: str) -> Optional[Any]:
        return await self.matters.get_matter(matter_id)

    async def get_queue_stats(self) -> dict:
        return await self.queue.get_queue_stats()

    async def get_city_meeting_stats(self, bananas: List[str]) -> dict:
        """Get meeting statistics for multiple cities (batch query)."""
        if not bananas:
            return {}

        stats = {
            b: {"total_meetings": 0, "meetings_with_packet": 0, "summarized_meetings": 0}
            for b in bananas
        }

        async with self.pool.acquire() as conn:
            # Single batch query: identify meetings with any form of summarization.
            # A meeting is "summarized" if EITHER it has a meeting-level summary
            # (legacy packet-PDF path) OR any of its items has a summary
            # (modern item-first path). Counting only one side undercounts.
            rows = await conn.fetch("""
                WITH summarized_meetings AS (
                    SELECT DISTINCT meeting_id FROM items WHERE summary IS NOT NULL
                    UNION
                    SELECT id AS meeting_id FROM meetings WHERE summary IS NOT NULL
                )
                SELECT
                    m.banana,
                    COUNT(*) as total_meetings,
                    COUNT(CASE WHEN m.packet_url IS NOT NULL OR m.agenda_url IS NOT NULL THEN 1 END) as meetings_with_packet,
                    COUNT(sm.meeting_id) as summarized_meetings
                FROM meetings m
                LEFT JOIN summarized_meetings sm ON sm.meeting_id = m.id
                WHERE m.banana = ANY($1::text[])
                GROUP BY m.banana
            """, bananas)

            for row in rows:
                stats[row['banana']] = {
                    "total_meetings": row['total_meetings'],
                    "meetings_with_packet": row['meetings_with_packet'],
                    "summarized_meetings": row['summarized_meetings'],
                }

        return stats

    async def get_states_for_city_name(self, city_name: str) -> List[str]:
        """Get state abbreviations for a city name via census_places.

        Fast PostgreSQL lookup (~10ms) replacing slow uszipcode SQLite (~2s).
        Returns list of state abbreviations sorted by frequency.
        """
        # FIPS state codes to abbreviations (continental US)
        fips_to_state = {
            "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA",
            "08": "CO", "09": "CT", "10": "DE", "11": "DC", "12": "FL",
            "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN",
            "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME",
            "24": "MD", "25": "MA", "26": "MI", "27": "MN", "28": "MS",
            "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH",
            "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
            "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI",
            "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT",
            "50": "VT", "51": "VA", "53": "WA", "54": "WV", "55": "WI",
            "56": "WY",
        }

        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT statefp, COUNT(*) as cnt
                FROM census_places
                WHERE UPPER(name) = UPPER($1)
                GROUP BY statefp
                ORDER BY cnt DESC
            """, city_name)

        return [fips_to_state[row['statefp']] for row in rows if row['statefp'] in fips_to_state]
