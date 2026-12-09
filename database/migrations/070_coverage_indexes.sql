-- 070: partial covering indexes for per-jurisdiction coverage counts.
-- motioncount's /api/city-coverage (engagic_client stats.get_city_coverage)
-- counts summarized matters and summarized non-matter items per jurisdiction
-- every 5 minutes. Without these it read ~3.8 GB of heap per refresh (a
-- bitmap heap scan over the 6.3 GB items table and a seq scan of the 2.5 GB
-- city_matters table for its NOT IN), took 12-30s and passed the API's 30s
-- timeout under load (2026-12-09). Both are tiny: ~108k summarized matters,
-- ~381k summarized items, so the counts become index-only scans.
--
-- Applied to the live DB on 2026-12-09 via CREATE INDEX CONCURRENTLY;
-- IF NOT EXISTS makes this migration a no-op there. Plain statements here
-- because migrations run inside a transaction.

CREATE INDEX IF NOT EXISTS idx_city_matters_summarized
    ON city_matters (id) INCLUDE (banana)
    WHERE canonical_summary IS NOT NULL AND canonical_summary <> '';

CREATE INDEX IF NOT EXISTS idx_items_summarized_meeting_matter
    ON items (meeting_id) INCLUDE (matter_id)
    WHERE summary IS NOT NULL AND summary <> '';

-- Index-only scans skip the heap only on pages the visibility map marks
-- all-visible, and only vacuum sets it. At the default 20% dead-row trigger
-- items (7.6M rows) had never been autovacuumed and carried 1.05M dead rows,
-- so the scan above still made 80k heap fetches; city_matters likewise.
-- 2% keeps both maps current (items already analyzes at 2%).
ALTER TABLE items SET (autovacuum_vacuum_scale_factor = 0.02);
ALTER TABLE city_matters SET (autovacuum_vacuum_scale_factor = 0.02);
