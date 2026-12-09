DROP INDEX IF EXISTS idx_items_summarized_meeting_matter;
DROP INDEX IF EXISTS idx_city_matters_summarized;
ALTER TABLE items RESET (autovacuum_vacuum_scale_factor);
ALTER TABLE city_matters RESET (autovacuum_vacuum_scale_factor);
