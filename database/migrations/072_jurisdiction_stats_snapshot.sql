-- Per-jurisdiction meeting and agenda-item counts, persisted alongside the
-- hourly platform_metrics_snapshot pass. Computing item counts per banana
-- scans all of items (~33 s on this box); keeping them in a small table
-- refreshed from the same hourly pass lets motioncount's /api/jurisdictions
-- (and any other consumer) join directly in a few milliseconds without a
-- second full-table scan.

CREATE TABLE IF NOT EXISTS jurisdiction_stats_snapshot (
    banana TEXT PRIMARY KEY,
    meeting_count INTEGER NOT NULL,
    item_count BIGINT NOT NULL,
    last_meeting DATE,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
