-- 069: listing_fingerprint on meetings.
-- A sync re-reads every meeting in its window; most are exactly what we
-- stored, and the cost is the per-meeting enrichment (HTML agenda, packet
-- download, chunker) behind each listing row. Adapters that opt in
-- (AsyncBaseAdapter.LISTING_FINGERPRINT_VERSION) fingerprint what the listing
-- shows for a meeting; the fetcher records it here only after the meeting
-- stored from a clean enrichment, and skips enrichment and store while the
-- listing still matches. NULL means "enrich on next sync", so clearing the
-- column (or bumping an adapter's version) re-enriches everything.

ALTER TABLE meetings ADD COLUMN IF NOT EXISTS listing_fingerprint TEXT;
