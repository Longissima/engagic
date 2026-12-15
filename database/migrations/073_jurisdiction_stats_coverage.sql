-- Extend jurisdiction_stats_snapshot with per-jurisdiction coverage tier and
-- summary counts from the same hourly platform_metrics_snapshot pass. Retires
-- the live full-table scans in engagic's /api/map-stats and /api/city-coverage
-- and motioncount's get_city_coverage.

ALTER TABLE jurisdiction_stats_snapshot
    ADD COLUMN IF NOT EXISTS synced_meeting_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS coverage_type TEXT NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS summary_count INTEGER NOT NULL DEFAULT 0;
