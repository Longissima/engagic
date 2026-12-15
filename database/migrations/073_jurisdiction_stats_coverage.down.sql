ALTER TABLE jurisdiction_stats_snapshot
    DROP COLUMN IF EXISTS summary_count,
    DROP COLUMN IF EXISTS coverage_type,
    DROP COLUMN IF EXISTS synced_meeting_count;
