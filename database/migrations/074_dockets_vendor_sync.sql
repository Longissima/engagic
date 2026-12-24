-- 074: wire regulatory commission docket systems onto Engagic's normal
-- vendor-adapter sync spine (`VENDOR_ADAPTERS["dockets"]`).
--
-- 1. Track per-docket sweep freshness on dockets(synced_at) so AsyncDocketsAdapter
--    checks active dockets on an adaptive cadence without polling closed history.
-- 2. Assign vendor = 'dockets' to docket-only commissions (whose slug already
--    names their data/docket_systems.json key), and attach dockets via
--    extra_vendors to commissions that also publish regular open meetings.

ALTER TABLE dockets
    ADD COLUMN IF NOT EXISTS synced_at TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_dockets_sweep
    ON dockets (system, last_filed_on DESC, synced_at NULLS FIRST);

UPDATE jurisdictions
SET vendor = 'dockets'
WHERE banana IN ('flpscFL', 'gapscGA', 'kypscKY', 'nypscNY')
  AND vendor = 'none';

UPDATE jurisdictions
SET extra_vendors = COALESCE(extra_vendors, '[]'::jsonb) || '[{"vendor": "dockets", "slug": "orpuc"}]'::jsonb
WHERE banana = 'oregonpucOR'
  AND NOT COALESCE(extra_vendors, '[]'::jsonb) @> '[{"vendor": "dockets", "slug": "orpuc"}]'::jsonb;

UPDATE jurisdictions
SET extra_vendors = COALESCE(extra_vendors, '[]'::jsonb) || '[{"vendor": "dockets", "slug": "txpuc"}]'::jsonb
WHERE banana = 'puctTX'
  AND NOT COALESCE(extra_vendors, '[]'::jsonb) @> '[{"vendor": "dockets", "slug": "txpuc"}]'::jsonb;

UPDATE jurisdictions
SET extra_vendors = COALESCE(extra_vendors, '[]'::jsonb) || '[{"vendor": "dockets", "slug": "wautc"}]'::jsonb
WHERE banana = 'utcWA'
  AND NOT COALESCE(extra_vendors, '[]'::jsonb) @> '[{"vendor": "dockets", "slug": "wautc"}]'::jsonb;
