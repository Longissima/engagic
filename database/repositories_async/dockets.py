"""Async DocketRepository: commission dockets and their filings.

A docket and its filings are written together in one transaction, the way a
meeting and its items are. Upserts are keyed by the minted ids, so relisting a
case updates what changed (a new filing, a retitled one, a moved sequence) and
never duplicates.
"""

from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from asyncpg import Connection

from config import get_logger
from database.models import Docket, DocketFiling
from database.repositories_async.base import BaseRepository

logger = get_logger(__name__).bind(component="docket_repository")


class DocketRepository(BaseRepository):
    async def store_docket(
        self,
        docket: Docket,
        filings: List[DocketFiling],
        conn: Optional[Connection] = None,
        *,
        incremental: bool = False,
    ) -> None:
        if conn is None:
            async with self.transaction() as tx:
                await self._store(tx, docket, filings, incremental=incremental)
        else:
            await self._store(conn, docket, filings, incremental=incremental)

    async def _store(
        self,
        conn: Connection,
        docket: Docket,
        filings: List[DocketFiling],
        *,
        incremental: bool = False,
    ) -> None:
        if incremental:
            await conn.execute(
                """
                INSERT INTO dockets (id, banana, system, case_key, docket_number, title, url,
                                     first_filed_on, last_filed_on, filing_count, synced_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE SET
                    docket_number = COALESCE(EXCLUDED.docket_number, dockets.docket_number),
                    title = COALESCE(EXCLUDED.title, dockets.title),
                    url = EXCLUDED.url,
                    first_filed_on = LEAST(dockets.first_filed_on, EXCLUDED.first_filed_on),
                    last_filed_on = GREATEST(dockets.last_filed_on, EXCLUDED.last_filed_on),
                    filing_count = GREATEST(dockets.filing_count, EXCLUDED.filing_count),
                    synced_at = CURRENT_TIMESTAMP,
                    updated_at = CASE
                        WHEN (dockets.docket_number, dockets.title, dockets.url,
                              dockets.first_filed_on, dockets.last_filed_on, dockets.filing_count)
                             IS DISTINCT FROM
                             (COALESCE(EXCLUDED.docket_number, dockets.docket_number),
                              COALESCE(EXCLUDED.title, dockets.title), EXCLUDED.url,
                              LEAST(dockets.first_filed_on, EXCLUDED.first_filed_on),
                              GREATEST(dockets.last_filed_on, EXCLUDED.last_filed_on),
                              GREATEST(dockets.filing_count, EXCLUDED.filing_count))
                        THEN CURRENT_TIMESTAMP
                        ELSE dockets.updated_at
                    END
                """,
                docket.id, docket.banana, docket.system, docket.case_key, docket.docket_number,
                docket.title, docket.url, docket.first_filed_on, docket.last_filed_on, docket.filing_count,
            )
        else:
            await conn.execute(
                """
                INSERT INTO dockets (id, banana, system, case_key, docket_number, title, url,
                                     first_filed_on, last_filed_on, filing_count, synced_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE SET
                    docket_number = COALESCE(EXCLUDED.docket_number, dockets.docket_number),
                    title = COALESCE(EXCLUDED.title, dockets.title),
                    url = EXCLUDED.url,
                    first_filed_on = EXCLUDED.first_filed_on,
                    last_filed_on = EXCLUDED.last_filed_on,
                    filing_count = EXCLUDED.filing_count,
                    synced_at = CURRENT_TIMESTAMP,
                    updated_at = CASE
                        WHEN (dockets.docket_number, dockets.title, dockets.url,
                              dockets.first_filed_on, dockets.last_filed_on, dockets.filing_count)
                             IS DISTINCT FROM
                             (COALESCE(EXCLUDED.docket_number, dockets.docket_number),
                              COALESCE(EXCLUDED.title, dockets.title), EXCLUDED.url,
                              EXCLUDED.first_filed_on, EXCLUDED.last_filed_on, EXCLUDED.filing_count)
                        THEN CURRENT_TIMESTAMP
                        ELSE dockets.updated_at
                    END
                """,
                docket.id, docket.banana, docket.system, docket.case_key, docket.docket_number,
                docket.title, docket.url, docket.first_filed_on, docket.last_filed_on, docket.filing_count,
            )
        if not filings:
            return
        await conn.executemany(
            """
            INSERT INTO docket_filings (id, docket_id, vendor_filing_id, sequence, title, filing_type,
                                        description, filer, filed_on, attachments, attachment_hash)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (id) DO UPDATE SET
                sequence = EXCLUDED.sequence,
                title = EXCLUDED.title,
                filing_type = EXCLUDED.filing_type,
                description = EXCLUDED.description,
                filer = EXCLUDED.filer,
                filed_on = EXCLUDED.filed_on,
                attachments = EXCLUDED.attachments,
                attachment_hash = EXCLUDED.attachment_hash,
                updated_at = CURRENT_TIMESTAMP
            WHERE docket_filings.attachment_hash IS DISTINCT FROM EXCLUDED.attachment_hash
               OR docket_filings.sequence IS DISTINCT FROM EXCLUDED.sequence
               OR docket_filings.title IS DISTINCT FROM EXCLUDED.title
               OR docket_filings.filed_on IS DISTINCT FROM EXCLUDED.filed_on
            """,
            [(f.id, f.docket_id, f.vendor_filing_id, f.sequence, f.title, f.filing_type, f.description,
              # The pool's JSONB codec encodes; a json.dumps here would store a string.
              f.filer, f.filed_on, [a.model_dump(exclude_none=True) for a in f.attachments or []],
              f.attachment_hash) for f in filings],
        )

    async def touch_synced(self, docket_id: str) -> None:
        """Record that an active docket was checked with no new filings."""
        await self._execute(
            "UPDATE dockets SET synced_at = CURRENT_TIMESTAMP WHERE id = $1",
            docket_id,
        )

    async def get_known_filing_ids(self, docket_id: str) -> Set[str]:
        """Vendor filing ids already stored for a docket, for delta-only re-listing."""
        rows = await self._fetch(
            "SELECT vendor_filing_id FROM docket_filings WHERE docket_id = $1",
            docket_id,
        )
        return {r["vendor_filing_id"] for r in rows}

    async def get_max_filing_sequence(self, docket_id: str) -> int:
        row = await self._fetchrow(
            "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM docket_filings WHERE docket_id = $1",
            docket_id,
        )
        return int(row["max_seq"]) if row else 0

    async def get_system_case_keys(self, system: str) -> List[str]:
        """All stored case_keys for a docket system, used to derive its leading edge."""
        rows = await self._fetch(
            "SELECT case_key FROM dockets WHERE system = $1",
            system,
        )
        return [r["case_key"] for r in rows]

    async def list_sweep_due(
        self,
        system: str,
        *,
        tiers: Sequence[Tuple[int, int]] = (
            (30, 6 * 3600),
            (180, 48 * 3600),
            (365, 7 * 24 * 3600),
        ),
        exclude: Iterable[str] = (),
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """Stalest active dockets due for a re-check, adaptive by recent filing activity.

        Tiers are ``(age_days, floor_seconds)`` in ascending age order:
        hot <=30d (6h), warm <=180d (48h), cooling <=365d (7d); older cases are not swept.
        """
        (hot_days, hot_floor), (warm_days, warm_floor), (cool_days, cool_floor) = tiers
        today = date.today()
        hot_cutoff = today - timedelta(days=hot_days)
        warm_cutoff = today - timedelta(days=warm_days)
        cool_cutoff = today - timedelta(days=cool_days)
        rows = await self._fetch(
            """
            SELECT id, banana, case_key, last_filed_on, filing_count, synced_at
            FROM dockets
            WHERE system = $1
              AND last_filed_on >= $2
              AND NOT (id = ANY($3::text[]))
              AND (
                  synced_at IS NULL
                  OR (last_filed_on >= $4 AND synced_at <= CURRENT_TIMESTAMP - make_interval(secs => $5))
                  OR (last_filed_on < $4 AND last_filed_on >= $6
                      AND synced_at <= CURRENT_TIMESTAMP - make_interval(secs => $7))
                  OR (last_filed_on < $6
                      AND synced_at <= CURRENT_TIMESTAMP - make_interval(secs => $8))
              )
            ORDER BY synced_at ASC NULLS FIRST, last_filed_on DESC, id
            LIMIT $9
            """,
            system,
            cool_cutoff,
            list(exclude),
            hot_cutoff,
            float(hot_floor),
            warm_cutoff,
            float(warm_floor),
            float(cool_floor),
            limit,
        )
        return [dict(r) for r in rows]
