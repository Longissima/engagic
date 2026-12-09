-- 071: index items(created_at, id) for motioncount-v3-wire incremental arrivals
-- polling and drop three strict left-prefix duplicate indexes.
--
-- motioncount-v3-wire polls items with:
--   WHERE (i.created_at, i.id) > ($1, $2) AND i.filter_reason IS NULL
--   ORDER BY i.created_at, i.id LIMIT $3
-- Without an index this ran full 6.3 GB sequential scans of items (28k+ scans,
-- 15s+ under load on 2026-12-09).
--
-- Applied to the live DB on 2026-12-09 via CREATE/DROP INDEX CONCURRENTLY;
-- IF [NOT] EXISTS makes this migration a no-op there.

CREATE INDEX IF NOT EXISTS idx_items_created_at_id_unfiltered
    ON items (created_at, id)
    WHERE filter_reason IS NULL;

-- Strict left-prefix duplicates of existing composite indexes:
--   idx_items_matter_id       (130M) -> idx_items_matter_meeting (matter_id, meeting_id) WHERE matter_id IS NOT NULL
--   idx_items_meeting_id      (105M) -> idx_items_meeting_sequence (meeting_id, sequence)
--   idx_city_matters_banana   ( 34M) -> idx_city_matters_banana_last_seen (banana, last_seen DESC)
DROP INDEX IF EXISTS idx_items_matter_id;
DROP INDEX IF EXISTS idx_items_meeting_id;
DROP INDEX IF EXISTS idx_city_matters_banana;
