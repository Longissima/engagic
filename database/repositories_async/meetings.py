"""Async MeetingRepository for meeting operations."""

from datetime import datetime
from typing import List, Optional, Tuple

from asyncpg import Connection

from database.repositories_async.base import BaseRepository
from database.repositories_async.helpers import build_meeting, fetch_topics_for_ids, replace_entity_topics
from database.models import Meeting, ParticipationInfo
from config import get_logger

logger = get_logger(__name__).bind(component="meeting_repository")


class MeetingRepository(BaseRepository):
    """Repository for meeting operations."""

    async def store_meeting(self, meeting: Meeting, conn: Optional[Connection] = None) -> None:
        """Store or update a meeting with topic normalization."""
        async with self._ensure_conn(conn) as c:
            await c.execute(
                """
                INSERT INTO meetings (
                    id, banana, title, date, agenda_url, agenda_sources, packet_url,
                    minutes_url, summary, participation, status, processing_status,
                    processing_method, processing_time, committee_id
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                ON CONFLICT (id) DO UPDATE SET
                    title = EXCLUDED.title,
                    date = EXCLUDED.date,
                    agenda_url = EXCLUDED.agenda_url,
                    agenda_sources = COALESCE(EXCLUDED.agenda_sources, meetings.agenda_sources),
                    packet_url = EXCLUDED.packet_url,
                    minutes_url = COALESCE(EXCLUDED.minutes_url, meetings.minutes_url),
                    summary = COALESCE(EXCLUDED.summary, meetings.summary),
                    participation = COALESCE(EXCLUDED.participation, meetings.participation),
                    status = EXCLUDED.status,
                    processing_status = COALESCE(EXCLUDED.processing_status, meetings.processing_status),
                    processing_method = COALESCE(EXCLUDED.processing_method, meetings.processing_method),
                    processing_time = COALESCE(EXCLUDED.processing_time, meetings.processing_time),
                    committee_id = COALESCE(EXCLUDED.committee_id, meetings.committee_id),
                    updated_at = CURRENT_TIMESTAMP
                -- Every sync pass re-stores every meeting in its window; write only
                -- when a column would change, so updated_at means "last changed"
                -- and an unchanged resync costs no dead tuple. The row is still
                -- locked by ON CONFLICT, which the item write below relies on.
                WHERE (meetings.title, meetings.date, meetings.agenda_url, meetings.packet_url,
                       meetings.status)
                      IS DISTINCT FROM
                      (EXCLUDED.title, EXCLUDED.date, EXCLUDED.agenda_url, EXCLUDED.packet_url,
                       EXCLUDED.status)
                   OR (EXCLUDED.agenda_sources IS NOT NULL AND EXCLUDED.agenda_sources IS DISTINCT FROM meetings.agenda_sources)
                   OR (EXCLUDED.minutes_url IS NOT NULL AND EXCLUDED.minutes_url IS DISTINCT FROM meetings.minutes_url)
                   OR (EXCLUDED.summary IS NOT NULL AND EXCLUDED.summary IS DISTINCT FROM meetings.summary)
                   OR (EXCLUDED.participation IS NOT NULL AND EXCLUDED.participation IS DISTINCT FROM meetings.participation)
                   OR (EXCLUDED.processing_status IS NOT NULL AND EXCLUDED.processing_status IS DISTINCT FROM meetings.processing_status)
                   OR (EXCLUDED.processing_method IS NOT NULL AND EXCLUDED.processing_method IS DISTINCT FROM meetings.processing_method)
                   OR (EXCLUDED.processing_time IS NOT NULL AND EXCLUDED.processing_time IS DISTINCT FROM meetings.processing_time)
                   OR (EXCLUDED.committee_id IS NOT NULL AND EXCLUDED.committee_id IS DISTINCT FROM meetings.committee_id)
                """,
                meeting.id,
                meeting.banana,
                meeting.title,
                meeting.date,
                meeting.agenda_url,
                meeting.agenda_sources,
                meeting.packet_url,
                meeting.minutes_url,
                meeting.summary,
                meeting.participation,
                meeting.status,
                meeting.processing_status or "pending",
                meeting.processing_method,
                meeting.processing_time,
                meeting.committee_id,
            )

            if meeting.topics is not None:
                await replace_entity_topics(
                    c, "meeting_topics", "meeting_id", meeting.id, meeting.topics
                )

        logger.info("meeting stored", meeting_id=meeting.id, banana=meeting.banana)

    async def get_meeting(
        self,
        meeting_id: str,
        conn: Optional[Connection] = None,
        *,
        lock_for_update: bool = False,
    ) -> Optional[Meeting]:
        """Get a meeting by ID."""
        async with self._ensure_conn(conn) as c:
            lock_clause = "FOR UPDATE" if lock_for_update else ""
            row = await c.fetchrow(
                f"""
                SELECT
                    id, banana, title, date, agenda_url, agenda_sources, packet_url,
                    minutes_url, summary, participation, status, processing_status,
                    processing_method, processing_time, committee_id,
                    created_at, updated_at
                FROM meetings
                WHERE id = $1
                {lock_clause}
                """,
                meeting_id,
            )

            if not row:
                return None

            topics_map = await fetch_topics_for_ids(
                c, "meeting_topics", "meeting_id", [meeting_id]
            )

            return build_meeting(row, topics_map.get(meeting_id, []))

    async def get_meetings_for_city(
        self,
        banana: str,
        limit: int = 50,
        offset: int = 0
    ) -> List[Meeting]:
        """Get meetings for a city, newest first, undated meetings last.

        NULLS LAST matches idx_meetings_banana_date_nl (migration 021) so
        the timeline stays an ordered index scan with LIMIT early-exit.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    id, banana, title, date, agenda_url, agenda_sources, packet_url,
                    minutes_url, summary, participation, status, processing_status,
                    processing_method, processing_time, committee_id
                FROM meetings
                WHERE banana = $1
                ORDER BY date DESC NULLS LAST
                LIMIT $2 OFFSET $3
                """,
                banana,
                limit,
                offset,
            )

            if not rows:
                return []

            meeting_ids = [row["id"] for row in rows]
            topics_by_meeting = await fetch_topics_for_ids(
                conn, "meeting_topics", "meeting_id", meeting_ids
            )

            return [
                build_meeting(row, topics_by_meeting.get(row["id"], []))
                for row in rows
            ]

    async def has_meetings_for_city(self, banana: str) -> bool:
        """Return whether any meeting exists without hydrating a timeline row."""
        return bool(
            await self._fetchrow(
                "SELECT 1 FROM meetings WHERE banana = $1 LIMIT 1",
                banana,
            )
        )

    async def listing_fingerprints(self, banana: str) -> frozenset:
        """Listing fingerprints of this jurisdiction's meetings stored by a
        clean sync (migration 069); the adapter skips enrichment for these."""
        rows = await self._fetch(
            "SELECT listing_fingerprint FROM meetings WHERE banana = $1 AND listing_fingerprint IS NOT NULL",
            banana,
        )
        return frozenset(row["listing_fingerprint"] for row in rows)

    async def set_listing_fingerprints(self, settled: List[Tuple[str, str]]) -> None:
        if not settled:
            return
        await self._execute(
            """
            UPDATE meetings m SET listing_fingerprint = v.fingerprint
            FROM unnest($1::text[], $2::text[]) AS v(id, fingerprint)
            WHERE m.id = v.id AND m.listing_fingerprint IS DISTINCT FROM v.fingerprint
            """,
            [meeting_id for meeting_id, _ in settled],
            [fingerprint for _, fingerprint in settled],
        )

    async def get_meeting_by_packet_url(self, packet_url: str) -> Optional[Meeting]:
        """Get meeting by packet_url for cache lookup."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    id, banana, title, date, agenda_url, agenda_sources, packet_url,
                    minutes_url, summary, participation, status, processing_status,
                    processing_method, processing_time, committee_id,
                    created_at, updated_at
                FROM meetings
                WHERE packet_url = $1
                LIMIT 1
                """,
                packet_url,
            )

            if not row:
                return None

            topics_map = await fetch_topics_for_ids(
                conn, "meeting_topics", "meeting_id", [row["id"]]
            )

            return build_meeting(row, topics_map.get(row["id"], []))

    async def find_meeting_id_by_natural_key(
        self,
        banana: str,
        date: Optional[datetime],
        title: str,
        conn: Optional[Connection] = None,
    ) -> Optional[str]:
        """Resolve an already-stored meeting from what the source published.

        generate_meeting_id keys on the vendor's native id, but several vendors
        run more than one id space over the same meetings. Legistar is the
        worst case: the API returns EventId and the HTML calendar returns a
        MeetingDetail id, and the adapter picks between them on transient
        health (API 500, empty window, garbage items), not on configuration.
        A retry that falls back therefore mints a second id for a meeting that
        is already stored. Measured 2026-09-20: 3,036 such pairs, of which 89%
        had one side's agenda items contained in or overlapping the other's.

        Jurisdiction, exact start timestamp and title are what every path
        agrees on, so they resolve the meeting when the native id cannot.
        Returns None unless exactly one row matches: an ambiguous key must mint
        a fresh id rather than silently merge two real meetings. Undated
        meetings never resolve, because their sentinel date would collapse
        every undated meeting sharing a title.

        Confidence: 8/10 - the 11% of pairs with no item overlap are mostly
        stub-vs-real captures, but a same-jurisdiction, same-second, same-title
        collision between genuinely distinct meetings stays possible.
        """
        if date is None or not banana or not title:
            return None
        async with self._ensure_conn(conn) as c:
            rows = await c.fetch(
                """
                SELECT id FROM meetings
                WHERE banana = $1 AND date = $2 AND title = $3
                LIMIT 2
                """,
                banana, date, title,
            )
        if len(rows) != 1:
            return None
        return rows[0]["id"]

    async def update_meeting_summary(
        self,
        meeting_id: str,
        summary: Optional[str],
        processing_method: str,
        processing_time: float,
        participation: Optional[ParticipationInfo] = None,
        topics: Optional[List[str]] = None,
        conn: Optional[Connection] = None,
    ) -> None:
        """Update meeting summary and processing metadata."""
        async def update(connection: Connection) -> None:
            await connection.execute(
                """
                UPDATE meetings
                SET summary = $2,
                    processing_status = 'completed',
                    processing_method = $3,
                    processing_time = $4,
                    participation = $5,
                    summary_updated_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = $1
                """,
                meeting_id,
                summary,
                processing_method,
                processing_time,
                participation,
            )

            if topics is not None:
                await replace_entity_topics(
                    connection, "meeting_topics", "meeting_id", meeting_id, topics
                )

        if conn is not None:
            await update(conn)
        else:
            async with self.transaction() as transaction_conn:
                await update(transaction_conn)

        logger.info("updated meeting summary", meeting_id=meeting_id, topic_count=len(topics) if topics else 0)

    async def update_processing_status(
        self,
        meeting_id: str,
        status: str,
        *,
        conn: Optional[Connection] = None,
    ) -> None:
        """Set processing state inside a caller-owned projection transaction."""
        async with self._ensure_conn(conn) as connection:
            await connection.execute(
                """
                UPDATE meetings
                SET processing_status = $2,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = $1
                """,
                meeting_id,
                status,
            )

    async def get_recent_meetings(self, limit: int = 50) -> List[Meeting]:
        """Get most recent meetings across all cities."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT m.*
                FROM meetings m
                WHERE m.date IS NOT NULL
                ORDER BY m.date DESC
                LIMIT $1
            """, limit)

            if not rows:
                return []

            meeting_ids = [row["id"] for row in rows]
            topics_by_meeting = await fetch_topics_for_ids(
                conn, "meeting_topics", "meeting_id", meeting_ids
            )

            return [
                build_meeting(row, topics_by_meeting.get(row["id"], []))
                for row in rows
            ]

    async def get_random_meeting_with_items(self) -> Optional[Meeting]:
        """Get a random meeting that has items and a summary (for testing)."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT m.*
                FROM meetings m
                WHERE m.summary IS NOT NULL
                AND EXISTS (SELECT 1 FROM items WHERE meeting_id = m.id)
                ORDER BY RANDOM()
                LIMIT 1
            """)

            if not row:
                return None

            topics_map = await fetch_topics_for_ids(
                conn, "meeting_topics", "meeting_id", [row["id"]]
            )

            return build_meeting(row, topics_map.get(row["id"], []))

    async def get_upcoming_meetings(
        self,
        banana: str,
        start_date,
        end_date,
        limit: int = 50
    ) -> List[Meeting]:
        """
        Get upcoming meetings for a city in a date range.

        Filters out cancelled/postponed meetings.
        Used by userland weekly digest.

        Args:
            banana: City banana identifier
            start_date: Start of date range
            end_date: End of date range
            limit: Maximum meetings to return

        Returns:
            List of Meeting objects ordered by date ascending
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    id, banana, title, date, agenda_url, agenda_sources, packet_url,
                    minutes_url, summary, participation, status, processing_status,
                    processing_method, processing_time, committee_id
                FROM meetings
                WHERE banana = $1
                  AND date >= $2
                  AND date <= $3
                  AND (status IS NULL OR status NOT IN ('cancelled', 'postponed'))
                ORDER BY date ASC
                LIMIT $4
                """,
                banana,
                start_date,
                end_date,
                limit,
            )

            if not rows:
                return []

            meeting_ids = [row["id"] for row in rows]
            topics_by_meeting = await fetch_topics_for_ids(
                conn, "meeting_topics", "meeting_id", meeting_ids
            )

            return [
                build_meeting(row, topics_by_meeting.get(row["id"], []))
                for row in rows
            ]
