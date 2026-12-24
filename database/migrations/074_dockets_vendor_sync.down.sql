UPDATE jurisdictions
SET vendor = 'none'
WHERE banana IN ('flpscFL', 'gapscGA', 'kypscKY', 'nypscNY')
  AND vendor = 'dockets';

UPDATE jurisdictions
SET extra_vendors = NULLIF(
    COALESCE((
        SELECT jsonb_agg(elem)
        FROM jsonb_array_elements(COALESCE(extra_vendors, '[]'::jsonb)) AS elem
        WHERE elem->>'vendor' <> 'dockets'
    ), '[]'::jsonb),
    '[]'::jsonb
)
WHERE banana IN ('oregonpucOR', 'puctTX', 'utcWA');

DROP INDEX IF EXISTS idx_dockets_sweep;
ALTER TABLE dockets DROP COLUMN IF EXISTS synced_at;
