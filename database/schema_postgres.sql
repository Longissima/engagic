-- Engagic PostgreSQL Database Schema
-- Migrated from SQLite: 2025-11-22
--
-- Key improvements over SQLite:
-- - Normalized JSON columns (topics) to relational tables for indexing
-- - JSONB for complex structures (attachments, metadata, participation)
-- - Full-text search via tsvector and GIN indexes
-- - Connection pooling support (asyncpg)
-- - Proper SERIAL for auto-increment
-- - Cross-jurisdiction collision prevention via composite keys with banana
-- - PostGIS for jurisdiction boundary polygons (map visualization)

-- =======================
-- EXTENSIONS
-- =======================

CREATE EXTENSION IF NOT EXISTS postgis;

-- Jurisdictions table: Core entity registry (cities, counties, utility boards, transit authorities, etc.)
CREATE TABLE IF NOT EXISTS jurisdictions (
    banana TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    vendor TEXT NOT NULL,
    slug TEXT NOT NULL,
    extra_vendors JSONB,  -- Additive [{vendor, slug}] for rare multi-vendor jurisdictions (e.g. Maricopa: BoS on OnBase, commissions on CivicPlus)
    type TEXT NOT NULL DEFAULT 'city',  -- city, county, school_district, utility, transit, water_district, etc.
    county_banana TEXT,  -- FK to parent county jurisdiction (NULL for counties and non-county entities)
    parent_banana TEXT,  -- The government that owns this body (state, city, court); ownership, not geography (migration 062)
    status TEXT DEFAULT 'active',
    participation JSONB,  -- Jurisdiction-level participation config: {testimony_url, testimony_email, process_url}
    population INTEGER,  -- Population from Census data
    geom geometry(MultiPolygon, 4326),  -- Boundary from Census TIGER/Line (WGS84)
    last_synced_at TIMESTAMP,  -- Most recent aggregate-completed vendor sync; NULL means never synced
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (county_banana) REFERENCES jurisdictions(banana) ON DELETE SET NULL,
    FOREIGN KEY (parent_banana) REFERENCES jurisdictions(banana) ON UPDATE CASCADE ON DELETE SET NULL,
    UNIQUE(name, state)
);

-- City zipcodes: Many-to-many relationship
CREATE TABLE IF NOT EXISTS zipcodes (
    banana TEXT NOT NULL,
    zipcode TEXT NOT NULL,
    is_primary BOOLEAN DEFAULT FALSE,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    PRIMARY KEY (banana, zipcode)
);

-- Meetings table: Meeting data with optional summaries
-- NOTE: topics and participation moved to separate tables for PostgreSQL normalization
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    banana TEXT NOT NULL,
    title TEXT NOT NULL,
    date TIMESTAMP,
    agenda_url TEXT,
    agenda_sources JSONB,  -- [{type, url, label}] for multi-agenda provenance (PrimeGov)
    packet_url TEXT,
    minutes_url TEXT,  -- Minutes doc/page; published post-meeting, fills in on resync (migration 026)
    listing_fingerprint TEXT,  -- Listing state a clean sync stored; matching listings skip enrichment (migration 069)
    summary TEXT,
    summary_updated_at TIMESTAMP,
    participation JSONB,  -- Complex structure: {email, phone, zoom}, keep as JSONB
    status TEXT,
    processing_status TEXT DEFAULT 'pending',
    processing_method TEXT,
    processing_time REAL,
    committee_id TEXT,  -- FK to committees (a meeting is an occurrence of a committee)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    FOREIGN KEY (committee_id) REFERENCES committees(id) ON DELETE SET NULL
);

-- Meeting topics: Normalized from meetings.topics (was JSON array)
-- Enables efficient topic filtering and indexing
CREATE TABLE IF NOT EXISTS meeting_topics (
    meeting_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
    PRIMARY KEY (meeting_id, topic)
);

-- City Matters: Canonical representation of legislative items
-- Matters-First Architecture: Each matter has ONE canonical summary
-- that is reused across all appearances (deduplication)
-- CRITICAL: id includes city_banana in hash to prevent cross-city collisions
CREATE TABLE IF NOT EXISTS city_matters (
    id TEXT PRIMARY KEY,  -- Composite hash: includes city_banana to prevent cross-city collisions
    banana TEXT NOT NULL,  -- Scopes matter to specific city
    matter_id TEXT,        -- Vendor-specific UUID (may be unstable)
    matter_file TEXT,      -- Stable public file number (e.g., "BL2025-1098")
    matter_type TEXT,
    title TEXT NOT NULL,
    sponsors JSONB,        -- Array of sponsor names, keep as JSONB
    canonical_summary TEXT,
    canonical_topics JSONB,  -- Will normalize to matter_topics table
    attachments JSONB,     -- Complex structure: [{url, title, pages}], keep as JSONB
    metadata JSONB,        -- Flexible field for vendor-specific data
    first_seen TIMESTAMP,
    last_seen TIMESTAMP,
    appearance_count INTEGER DEFAULT 1,
    status TEXT DEFAULT 'active' CHECK (status IN ('active', 'passed', 'failed', 'tabled', 'withdrawn', 'referred', 'amended', 'vetoed', 'enacted')),
    final_vote_date TIMESTAMP,  -- Date when matter reached terminal disposition
    quality_score REAL,    -- Denormalized from ratings for efficient queries
    rating_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE
);

-- Matter topics: Normalized from city_matters.canonical_topics
CREATE TABLE IF NOT EXISTS matter_topics (
    matter_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    FOREIGN KEY (matter_id) REFERENCES city_matters(id) ON DELETE CASCADE,
    PRIMARY KEY (matter_id, topic)
);

-- Agenda items: Individual items within meetings
-- matter_id stores COMPOSITE HASHED ID matching city_matters.id
-- CRITICAL: matter_id references city_matters.id which includes city_banana
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    title TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    attachments JSONB,     -- Complex structure: [{url, title, pages}], keep as JSONB
    attachment_hash TEXT,
    body_text TEXT,        -- Coversheet/detail page text (when no PDF attachments)
    body_source JSONB,     -- Where body_text was cut from: [{url, pages?, content_sha256?}] (migration 066)
    matter_id TEXT,        -- References city_matters.id (includes city_banana in hash)
    matter_file TEXT,      -- Denormalized for query performance
    matter_type TEXT,
    agenda_number TEXT,
    sponsors JSONB,        -- Array of sponsor names
    summary TEXT,
    summary_updated_at TIMESTAMP,
    prompts_version TEXT,  -- Prompts-file version that produced the summary (NULL = pre-2026-06; backfill target)
    topics JSONB,          -- Will normalize to item_topics table
    quality_score REAL,    -- Denormalized from ratings for efficient queries
    rating_count INTEGER DEFAULT 0,
    filter_reason TEXT,    -- Why item was skipped: 'procedural', 'ceremonial', 'administrative', or NULL
    filter_rule_id TEXT,
    filter_version TEXT,
    filter_evaluated_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
    FOREIGN KEY (matter_id) REFERENCES city_matters(id) ON DELETE SET NULL
);

-- Item topics: Normalized from items.topics
CREATE TABLE IF NOT EXISTS item_topics (
    item_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE,
    PRIMARY KEY (item_id, topic)
);

-- Matter Appearances: Timeline tracking for matters across meetings
-- Junction table linking matters to meetings via agenda items
CREATE TABLE IF NOT EXISTS matter_appearances (
    id BIGSERIAL PRIMARY KEY,  -- PostgreSQL auto-increment
    matter_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    appeared_at TIMESTAMP,  -- Authoritative meeting date; NULL for undated meetings
    committee TEXT,
    action TEXT,
    vote_outcome TEXT CHECK (vote_outcome IS NULL OR vote_outcome IN ('passed', 'failed', 'tabled', 'withdrawn', 'referred', 'amended', 'unknown', 'no_vote')),
    vote_tally JSONB,  -- {yes: N, no: N, abstain: N, absent: N}
    vote_source TEXT CHECK (vote_source IN ('api', 'minutes')),
    reported_referrer TEXT,
    referrer_receipt JSONB,
    referrer_parse_run_id TEXT,
    committee_id TEXT,  -- FK to committees for relational queries
    sequence INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (matter_id) REFERENCES city_matters(id) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE,
    FOREIGN KEY (committee_id) REFERENCES committees(id) ON DELETE SET NULL,
    UNIQUE(matter_id, meeting_id, item_id)
);

-- Processing cache: Track PDF processing for cost optimization
CREATE TABLE IF NOT EXISTS cache (
    packet_url TEXT PRIMARY KEY,
    content_hash TEXT,
    processing_method TEXT,
    processing_time REAL,
    cache_hit_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_accessed TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- One total order for direct desired-work writes and transactional outbox
-- intents. Opaque work-version hashes say equality; this sequence says newer.
CREATE SEQUENCE IF NOT EXISTS pipeline_work_generation_seq;

-- Processing queue: Decoupled processing queue (agenda-first, item-level)
CREATE TABLE IF NOT EXISTS queue (
    id BIGSERIAL PRIMARY KEY,  -- PostgreSQL auto-increment
    source_url TEXT NOT NULL UNIQUE,
    meeting_id TEXT,
    banana TEXT,
    job_type TEXT,
    payload JSONB,  -- Was TEXT in SQLite, JSONB is native in PostgreSQL
    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'dead_letter')),
    priority INTEGER DEFAULT 0,
    retry_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    failed_at TIMESTAMP,
    error_message TEXT,
    processing_metadata JSONB,  -- Was TEXT, now JSONB
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_enqueued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    retry_at TIMESTAMP,
    ready_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    work_version TEXT,
    claim_token UUID,
    claimed_at TIMESTAMP,
    heartbeat_at TIMESTAMP,
    desired_generation BIGINT NOT NULL DEFAULT
        nextval('pipeline_work_generation_seq'),
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

-- Batch jobs: durable record of submitted Gemini Batch API jobs (see
-- migration 024). The submit path writes a row and releases its lane slot; a
-- collector polls open rows and ingests results on Gemini's terminal verdict.
-- Running jobs are never cancelled. One row per submitted chunk.
CREATE TABLE IF NOT EXISTS batch_jobs (
    id BIGSERIAL PRIMARY KEY,
    gemini_job_name TEXT NOT NULL UNIQUE,
    meeting_id TEXT NOT NULL,
    banana TEXT,
    chunk_num INTEGER NOT NULL DEFAULT 1,
    item_ids JSONB NOT NULL,
    cache_name TEXT,
    prompts_version TEXT,
    meeting_meta JSONB,
    submission_key TEXT,
    submit_attempts INTEGER NOT NULL DEFAULT 0,
    poll_attempts INTEGER NOT NULL DEFAULT 0,
    poll_error_count INTEGER NOT NULL DEFAULT 0,
    consecutive_poll_errors INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'submitted'
        CHECK (status IN ('submitted', 'collected', 'failed')),
    error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    submitted_at TIMESTAMP,
    last_polled_at TIMESTAMP,
    next_poll_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error_at TIMESTAMP,
    lease_owner TEXT,
    lease_expires_at TIMESTAMP,
    collected_at TIMESTAMP,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_batch_jobs_open
    ON batch_jobs (created_at)
    WHERE status = 'submitted';
CREATE INDEX IF NOT EXISTS idx_batch_jobs_meeting
    ON batch_jobs (meeting_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_jobs_open_submission_key
    ON batch_jobs (submission_key)
    WHERE status = 'submitted';
CREATE INDEX IF NOT EXISTS idx_batch_jobs_pollable
    ON batch_jobs (next_poll_at, created_at)
    WHERE status = 'submitted';

-- Durable lifecycle telemetry. Queue rows are current desired state; these
-- append-only records preserve run/attempt/stage history across re-enqueues.
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id BIGSERIAL PRIMARY KEY,
    run_key TEXT NOT NULL UNIQUE,
    command TEXT NOT NULL,
    targets JSONB,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
    host TEXT,
    process_id INTEGER,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    heartbeat_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status
    ON pipeline_runs (status, heartbeat_at);

CREATE TABLE IF NOT EXISTS job_attempts (
    id BIGSERIAL PRIMARY KEY,
    queue_id BIGINT REFERENCES queue(id) ON DELETE SET NULL,
    run_id BIGINT REFERENCES pipeline_runs(id) ON DELETE SET NULL,
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    job_type TEXT NOT NULL,
    lane TEXT,
    banana TEXT,
    meeting_id TEXT,
    matter_id TEXT,
    work_version TEXT,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'succeeded', 'partial',
                          'retryable_failure', 'terminal_failure', 'abandoned')),
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    heartbeat_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    error_type TEXT,
    error_message TEXT,
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (queue_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS idx_job_attempts_run
    ON job_attempts (run_id, started_at);
CREATE INDEX IF NOT EXISTS idx_job_attempts_status
    ON job_attempts (status, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_job_attempts_entity
    ON job_attempts (job_type, banana, meeting_id, matter_id);

CREATE TABLE IF NOT EXISTS pipeline_stage_events (
    id BIGSERIAL PRIMARY KEY,
    attempt_id BIGINT REFERENCES job_attempts(id) ON DELETE CASCADE,
    run_id BIGINT REFERENCES pipeline_runs(id) ON DELETE SET NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'succeeded', 'failed', 'skipped')),
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    error_type TEXT,
    error_message TEXT,
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_pipeline_stage_attempt
    ON pipeline_stage_events (attempt_id, started_at);
CREATE INDEX IF NOT EXISTS idx_pipeline_stage_run
    ON pipeline_stage_events (run_id, stage, started_at);

CREATE TABLE IF NOT EXISTS item_filter_audits (
    id BIGSERIAL PRIMARY KEY,
    item_id TEXT NOT NULL,
    old_reason TEXT,
    new_reason TEXT,
    rule_id TEXT,
    filter_version TEXT NOT NULL,
    source TEXT NOT NULL,
    evaluated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_item_filter_audits_item
    ON item_filter_audits (item_id, evaluated_at DESC);
CREATE INDEX IF NOT EXISTS idx_item_filter_audits_version
    ON item_filter_audits (filter_version, evaluated_at DESC);

CREATE TABLE IF NOT EXISTS meeting_ingest_audits (
    id BIGSERIAL PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    banana TEXT NOT NULL,
    vendor TEXT,
    slug TEXT,
    source_path TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    attachment_count INTEGER NOT NULL DEFAULT 0,
    audit JSONB NOT NULL DEFAULT '{}'::jsonb,
    observed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_meeting_ingest_audits_meeting
    ON meeting_ingest_audits (meeting_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS pipeline_outbox (
    id BIGSERIAL PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN (
            'pending', 'publishing', 'published', 'failed', 'dead_letter'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT,
    claimed_at TIMESTAMP,
    lease_owner TEXT,
    lease_expires_at TIMESTAMP,
    claim_token UUID,
    work_generation BIGINT NOT NULL DEFAULT
        nextval('pipeline_work_generation_seq'),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    published_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_ready
    ON pipeline_outbox (next_attempt_at, work_generation)
    WHERE status IN ('pending', 'failed', 'publishing');
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_aggregate_order
    ON pipeline_outbox (
        event_type, aggregate_type, aggregate_id, work_generation
    )
    WHERE status NOT IN ('published', 'dead_letter');
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_queue_source_generation
    ON pipeline_outbox ((payload->>'source_url'), work_generation)
    WHERE event_type = 'queue.enqueue';
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_lease_expiry
    ON pipeline_outbox (lease_expires_at, work_generation)
    WHERE status = 'publishing';

-- Ground-truth corpus index (see migration 025 / docs/CORPUS_ARCHITECTURE.md).
-- Original bytes and extracted text live in R2 (engagic-corpus bucket),
-- content-addressed by sha256(source bytes); these rows are the pointer +
-- provenance layer. No FKs into meetings/items: the corpus is an append-only
-- archive that outlives any particular meeting row.
CREATE TABLE IF NOT EXISTS document_blob (
    content_sha256 TEXT PRIMARY KEY,
    bytes BIGINT NOT NULL,
    content_type TEXT,
    original_key TEXT,              -- R2 key of archived source bytes; NULL until archived
    text_key TEXT,                  -- R2 key of extracted text; NULL until extracted
    extract_method TEXT,            -- 'pymupdf' | 'pymupdf+ocr' | 'antiword' | ...
    extract_version TEXT,           -- bump corpus.store.EXTRACT_VERSION to force re-extraction
    page_count INTEGER,
    ocr_page_count INTEGER,
    ocr_pending_pages INTEGER[],    -- NULL: unknown for older extractions; []: no pending pages
    text_chars BIGINT,
    extraction_status TEXT CHECK (
        extraction_status IS NULL OR extraction_status IN (
            'succeeded', 'partial', 'failed'
        )
    ),
    extraction_attempted_at TIMESTAMP,
    extraction_error_type TEXT,
    extraction_error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    text_extracted_at TIMESTAMP
);

-- Readable extractor versions, published by corpus.store for every reader (migration 059).
CREATE TABLE IF NOT EXISTS corpus_extract_versions (
    version TEXT PRIMARY KEY,
    readable BOOLEAN NOT NULL,
    is_current BOOLEAN NOT NULL DEFAULT FALSE,
    declared_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_corpus_extract_versions_current
    ON corpus_extract_versions (is_current) WHERE is_current;

-- Where these bytes have been seen: source_identity is the signature-stripped
-- attachment URL (pipeline.utils.attachment_identity), stable across re-signing.
CREATE TABLE IF NOT EXISTS document_source (
    content_sha256 TEXT NOT NULL REFERENCES document_blob(content_sha256) ON DELETE CASCADE,
    source_identity TEXT NOT NULL,
    banana TEXT,
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, -- deprecated: successful validation clock
    last_observed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_validated_at TIMESTAMP,
    last_validation_attempt_at TIMESTAMP,
    etag TEXT,
    last_modified TEXT,
    title TEXT,         -- as a publications listing printed it (migration 062)
    published_on DATE,  -- as the listing printed it; NULL when it names none
    PRIMARY KEY (content_sha256, source_identity)
);
-- Lookups by identity are equality and an identity has about one row (067).
CREATE INDEX IF NOT EXISTS idx_document_source_identity_hash
    ON document_source USING hash (source_identity);

-- Which archived documents each item lists (migration 068). Hashes are raw
-- bytes; `pages` marks a page span of a packet. Maintained by
-- document_blobs.refresh_item_documents.
CREATE TABLE IF NOT EXISTS item_documents (
    content_sha256 BYTEA NOT NULL,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    ordinal SMALLINT NOT NULL,
    page_first INTEGER,
    page_last INTEGER,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (content_sha256, item_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_item_documents_item ON item_documents (item_id);
CREATE INDEX IF NOT EXISTS idx_item_documents_recorded ON item_documents (recorded_at);

-- Retry ledger for minutes/document ingestion. Scoped to extractor version so
-- a future extractor upgrade reconsiders identities that the current version
-- cannot handle.
CREATE TABLE IF NOT EXISTS document_ingest_failure (
    source_identity TEXT NOT NULL,
    extract_version TEXT NOT NULL,
    banana TEXT,
    failure_stage TEXT NOT NULL CHECK (failure_stage IN ('download', 'extract')),
    attempt_count INTEGER NOT NULL DEFAULT 1 CHECK (attempt_count > 0),
    permanent BOOLEAN NOT NULL DEFAULT FALSE,
    last_error TEXT,
    first_failed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_failed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    retry_after TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source_identity, extract_version)
);
CREATE INDEX IF NOT EXISTS idx_document_ingest_failure_retry
    ON document_ingest_failure (retry_after)
    WHERE permanent = FALSE;

-- Tenants table: B2B customers (Phase 5)
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    api_key TEXT UNIQUE NOT NULL,
    webhook_url TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Tenant coverage: Which cities each tenant tracks
CREATE TABLE IF NOT EXISTS tenant_coverage (
    tenant_id TEXT NOT NULL,
    banana TEXT NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    PRIMARY KEY (tenant_id, banana)
);

-- Tenant keywords: Topics tenants care about
CREATE TABLE IF NOT EXISTS tenant_keywords (
    tenant_id TEXT NOT NULL,
    keyword TEXT NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE,
    PRIMARY KEY (tenant_id, keyword)
);

-- Tracked items: Ordinances, proposals, etc. (Phase 6)
CREATE TABLE IF NOT EXISTS tracked_items (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    item_type TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    banana TEXT NOT NULL,
    first_mentioned_meeting_id TEXT,
    first_seen TIMESTAMP,
    last_seen TIMESTAMP,
    status TEXT DEFAULT 'active',
    metadata JSONB,  -- Was TEXT, now JSONB
    FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE CASCADE,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    FOREIGN KEY (first_mentioned_meeting_id) REFERENCES meetings(id) ON DELETE SET NULL
);

-- Tracked item meetings: Link tracked items to meetings
CREATE TABLE IF NOT EXISTS tracked_item_meetings (
    tracked_item_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    mentioned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    excerpt TEXT,
    FOREIGN KEY (tracked_item_id) REFERENCES tracked_items(id) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE,
    PRIMARY KEY (tracked_item_id, meeting_id)
);

-- =======================
-- COUNCIL MEMBERS & VOTING (Phase 2)
-- =======================
-- Normalizes sponsor data from city_matters.sponsors JSONB array
-- into proper relational tables for tracking elected officials.

-- Council Members: Elected officials registry per city
CREATE TABLE IF NOT EXISTS council_members (
    id TEXT PRIMARY KEY,  -- Hash of (banana + normalized_name) for cross-city safety
    banana TEXT NOT NULL,
    name TEXT NOT NULL,  -- Display name as extracted from vendor
    normalized_name TEXT NOT NULL,  -- Lowercase, trimmed for matching
    title TEXT,  -- Role: "Council Member", "Mayor", "Alderman", etc.
    district TEXT,  -- Ward/district number if applicable
    status TEXT DEFAULT 'active' CHECK (status IN ('active', 'former', 'unknown')),
    first_seen TIMESTAMP,  -- First appearance (sponsor or vote)
    last_seen TIMESTAMP,  -- Most recent activity
    sponsorship_count INTEGER DEFAULT 0,  -- Denormalized for quick stats
    vote_count INTEGER DEFAULT 0,  -- Denormalized count of votes cast
    metadata JSONB,  -- Vendor-specific fields (photo_url, party, etc.)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    UNIQUE(banana, normalized_name)
);

-- Sponsorships: Links council members to matters they sponsor
CREATE TABLE IF NOT EXISTS sponsorships (
    id BIGSERIAL PRIMARY KEY,
    council_member_id TEXT NOT NULL,
    matter_id TEXT NOT NULL,
    is_primary BOOLEAN DEFAULT FALSE,  -- Primary sponsor vs co-sponsor
    sponsor_order INTEGER,  -- Order in sponsor list (1 = first listed)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (council_member_id) REFERENCES council_members(id) ON DELETE CASCADE,
    FOREIGN KEY (matter_id) REFERENCES city_matters(id) ON DELETE CASCADE,
    UNIQUE(council_member_id, matter_id)
);

CREATE TABLE IF NOT EXISTS minutes_text_snapshots (
    text_sha256 TEXT PRIMARY KEY,
    text_content TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS minutes_parse_runs (
    id TEXT PRIMARY KEY,
    cache_key TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    text_sha256 TEXT REFERENCES minutes_text_snapshots(text_sha256),
    extract_version TEXT,
    parser_version TEXT NOT NULL,
    parser_build TEXT NOT NULL,
    inputs JSONB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'missing_text')),
    error JSONB,
    summary JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_minutes_completed_input ON minutes_parse_runs(cache_key) WHERE status = 'completed';
CREATE INDEX IF NOT EXISTS idx_minutes_runs_meeting ON minutes_parse_runs(meeting_id, created_at DESC);
CREATE TABLE IF NOT EXISTS minutes_observations (
    run_id TEXT NOT NULL REFERENCES minutes_parse_runs(id),
    ordinal INTEGER NOT NULL,
    kind TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    item_id TEXT,
    evidence JSONB NOT NULL,
    interpretation JSONB NOT NULL,
    checks JSONB NOT NULL,
    publication JSONB,
    PRIMARY KEY (run_id, ordinal)
);
CREATE TABLE IF NOT EXISTS minutes_publications (
    meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES minutes_parse_runs(id),
    published_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);


-- Votes: Individual voting records per member per matter per meeting
CREATE TABLE IF NOT EXISTS votes (
    id BIGSERIAL PRIMARY KEY,
    council_member_id TEXT NOT NULL,
    matter_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,  -- Critical: same matter can be voted multiple times
    vote TEXT NOT NULL CHECK (vote IN ('yes', 'no', 'abstain', 'absent', 'present', 'recused', 'not_voting')),
    vote_date TIMESTAMP,  -- Date of vote (usually meeting date)
    sequence INTEGER,  -- Order in roll call if available
    metadata JSONB,  -- Vendor-specific (motion_id, voice_vote, etc.)
    item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
    item_key TEXT NOT NULL DEFAULT '',
    motion_index SMALLINT NOT NULL DEFAULT 0,
    motion_text TEXT,
    source TEXT NOT NULL DEFAULT 'api' CHECK (source IN ('api', 'minutes')),
    content_sha256 TEXT,
    receipt JSONB,
    parse_run_id TEXT,
    observation_ordinal INTEGER,
    FOREIGN KEY (parse_run_id, observation_ordinal) REFERENCES minutes_observations(run_id, ordinal),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (council_member_id) REFERENCES council_members(id) ON DELETE CASCADE,
    FOREIGN KEY (matter_id) REFERENCES city_matters(id) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

-- =======================
-- COMMITTEES (Phase 2)
-- =======================
-- Registry of legislative bodies per city

CREATE TABLE IF NOT EXISTS committees (
    id TEXT PRIMARY KEY,  -- {banana}_comm_{16-char-hash}
    banana TEXT NOT NULL,
    name TEXT NOT NULL,  -- "Planning Commission", "Budget Committee", "City Council"
    normalized_name TEXT NOT NULL,  -- Lowercase for matching
    description TEXT,
    status TEXT DEFAULT 'active' CHECK (status IN ('active', 'inactive', 'unknown')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (banana) REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    UNIQUE(banana, normalized_name)
);

-- Committee Members: Tracks which council members serve on which committees
-- Historical tracking via joined_at/left_at enables time-aware queries
CREATE TABLE IF NOT EXISTS committee_members (
    id BIGSERIAL PRIMARY KEY,
    committee_id TEXT NOT NULL,
    council_member_id TEXT NOT NULL,
    role TEXT,  -- "Chair", "Vice-Chair", "Member"
    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    left_at TIMESTAMP,  -- NULL = currently serving
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (committee_id) REFERENCES committees(id) ON DELETE CASCADE,
    FOREIGN KEY (council_member_id) REFERENCES council_members(id) ON DELETE CASCADE,
    UNIQUE(committee_id, council_member_id, joined_at)
);

-- =======================
-- DELIBERATION (Phase 3)
-- =======================
-- Opinion clustering for civic engagement
-- Requires userland schema (schema_userland.sql) for user references

-- Deliberation sessions linked to matters
CREATE TABLE IF NOT EXISTS deliberations (
    id TEXT PRIMARY KEY,                    -- "delib_{matter_id}_{short_hash}"
    matter_id TEXT NOT NULL REFERENCES city_matters(id) ON DELETE CASCADE,
    banana TEXT NOT NULL,
    topic TEXT,                             -- Optional override of matter title
    is_active BOOLEAN DEFAULT true,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    closed_at TIMESTAMPTZ
);

-- Track participant numbers per deliberation (for pseudonyms)
CREATE TABLE IF NOT EXISTS deliberation_participants (
    deliberation_id TEXT NOT NULL REFERENCES deliberations(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES userland.users(id) ON DELETE CASCADE,
    participant_number INTEGER NOT NULL,
    joined_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (deliberation_id, user_id)
);

-- User-submitted comments
CREATE TABLE IF NOT EXISTS deliberation_comments (
    id SERIAL PRIMARY KEY,
    deliberation_id TEXT NOT NULL REFERENCES deliberations(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES userland.users(id) ON DELETE CASCADE,
    participant_number INTEGER NOT NULL,    -- Pseudonym: "Participant 1", "Participant 2"
    txt TEXT NOT NULL,
    mod_status INTEGER DEFAULT 0,           -- 0=pending, 1=approved, -1=hidden
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- Votes on comments
CREATE TABLE IF NOT EXISTS deliberation_votes (
    comment_id INTEGER NOT NULL REFERENCES deliberation_comments(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES userland.users(id) ON DELETE CASCADE,
    vote SMALLINT NOT NULL CHECK (vote IN (-1, 0, 1)),  -- -1=disagree, 0=pass, 1=agree
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (comment_id, user_id)
);

-- Cached clustering results
CREATE TABLE IF NOT EXISTS deliberation_results (
    deliberation_id TEXT PRIMARY KEY REFERENCES deliberations(id) ON DELETE CASCADE,
    n_participants INTEGER NOT NULL,
    n_comments INTEGER NOT NULL,
    k INTEGER NOT NULL,                     -- Number of clusters
    positions JSONB,                        -- [[x,y], ...] per participant
    clusters JSONB,                         -- {user_id: cluster_id}
    cluster_centers JSONB,                  -- [[x,y], ...] per cluster
    consensus JSONB,                        -- {comment_id: score}
    group_votes JSONB,                      -- Per-cluster vote tallies
    computed_at TIMESTAMPTZ DEFAULT NOW()
);

-- =======================
-- ANALYTICS & EVENTS
-- =======================

-- Happening Items: AI-curated important upcoming agenda items
-- Populated by autonomous analysis, surfaced in "Happening This Week" section
CREATE TABLE IF NOT EXISTS happening_items (
    id SERIAL PRIMARY KEY,
    banana TEXT NOT NULL REFERENCES jurisdictions(banana) ON DELETE CASCADE,
    item_id TEXT NOT NULL, -- original item identity retained with motion evidence
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    meeting_date TIMESTAMP NOT NULL,
    rank INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    expires_at TIMESTAMP NOT NULL,
    UNIQUE(banana, item_id)
);

-- Session Events: Anonymous user journey tracking
-- Events linked to IP hash (same as rate limiting), 7-day retention
CREATE TABLE IF NOT EXISTS session_events (
    id SERIAL PRIMARY KEY,
    ip_hash TEXT NOT NULL,
    event TEXT NOT NULL,
    url TEXT,
    properties JSONB,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- Cleanup function for session events (7-day retention)
CREATE OR REPLACE FUNCTION cleanup_old_session_events()
RETURNS INTEGER AS $$
DECLARE
    deleted_count INTEGER;
BEGIN
    DELETE FROM session_events WHERE created_at < NOW() - INTERVAL '7 days';
    GET DIAGNOSTICS deleted_count = ROW_COUNT;
    RETURN deleted_count;
END;
$$ LANGUAGE plpgsql;

-- =======================
-- FULL-TEXT SEARCH OPTIMIZATION
-- =======================
-- Stored generated columns for faster FTS queries (5-10x improvement)

ALTER TABLE meetings ADD COLUMN IF NOT EXISTS search_vector tsvector
    GENERATED ALWAYS AS (to_tsvector('english', COALESCE(title, '') || ' ' || COALESCE(summary, ''))) STORED;

ALTER TABLE items ADD COLUMN IF NOT EXISTS search_vector tsvector
    GENERATED ALWAYS AS (to_tsvector('english', COALESCE(title, '') || ' ' || COALESCE(summary, ''))) STORED;

ALTER TABLE city_matters ADD COLUMN IF NOT EXISTS search_vector tsvector
    GENERATED ALWAYS AS (to_tsvector('english', COALESCE(title, '') || ' ' || COALESCE(canonical_summary, ''))) STORED;

-- =======================
-- PERFORMANCE INDICES
-- =======================

-- Jurisdictions
CREATE INDEX IF NOT EXISTS idx_jurisdictions_type ON jurisdictions(type);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_vendor ON jurisdictions(vendor);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_parent ON jurisdictions (parent_banana) WHERE parent_banana IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_jurisdictions_state ON jurisdictions(state);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_status ON jurisdictions(status);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_population ON jurisdictions (population DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_jurisdictions_geom ON jurisdictions USING GIST (geom);  -- Spatial index for map queries

-- Zipcodes
CREATE INDEX IF NOT EXISTS idx_zipcodes_zipcode ON zipcodes(zipcode);

-- Meetings
CREATE INDEX IF NOT EXISTS idx_meetings_banana ON meetings(banana);
CREATE INDEX IF NOT EXISTS idx_meetings_date ON meetings(date);
CREATE INDEX IF NOT EXISTS idx_meetings_status ON meetings(processing_status);
CREATE INDEX IF NOT EXISTS idx_meetings_banana_date_nl ON meetings(banana, date DESC NULLS LAST);  -- City timeline: every consumer orders `date DESC NULLS LAST` (migration 021); also serves banana+date-range scans, so no plain (banana, date) twin needed
CREATE INDEX IF NOT EXISTS idx_meetings_committee ON meetings(committee_id);  -- For committee -> meetings queries

-- Meeting topics (new normalized table)
CREATE INDEX IF NOT EXISTS idx_meeting_topics_topic ON meeting_topics(topic);
CREATE INDEX IF NOT EXISTS idx_meeting_topics_meeting ON meeting_topics(meeting_id);

-- Items
CREATE INDEX IF NOT EXISTS idx_items_matter_file ON items(matter_file) WHERE matter_file IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_matter_id ON items(matter_id) WHERE matter_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_meeting_id ON items(meeting_id);
CREATE INDEX IF NOT EXISTS idx_items_matter_meeting ON items(matter_id, meeting_id) WHERE matter_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_meeting_summarized ON items(meeting_id) WHERE summary IS NOT NULL;  -- For stats query: meetings with summarized items
CREATE INDEX IF NOT EXISTS idx_items_summarized_meeting_matter ON items(meeting_id) INCLUDE (matter_id) WHERE summary IS NOT NULL AND summary <> '';  -- Covering index for per-jurisdiction coverage counts (migration 070)
CREATE INDEX IF NOT EXISTS idx_items_filter_reason ON items(filter_reason) WHERE filter_reason IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_summary_updated_id ON items(summary_updated_at, id);  -- Stable cursor for Motioncount incremental summary discovery

-- Item topics (new normalized table)
CREATE INDEX IF NOT EXISTS idx_item_topics_topic ON item_topics(topic);
CREATE INDEX IF NOT EXISTS idx_item_topics_item ON item_topics(item_id);

-- City Matters
CREATE INDEX IF NOT EXISTS idx_city_matters_banana ON city_matters(banana);
CREATE INDEX IF NOT EXISTS idx_city_matters_matter_file ON city_matters(matter_file);
CREATE INDEX IF NOT EXISTS idx_city_matters_status ON city_matters(status);
CREATE INDEX IF NOT EXISTS idx_city_matters_banana_file ON city_matters(banana, matter_file) WHERE matter_file IS NOT NULL;  -- Composite for matter lookup
CREATE INDEX IF NOT EXISTS idx_city_matters_final_vote ON city_matters(final_vote_date) WHERE final_vote_date IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_city_matters_summarized ON city_matters(id) INCLUDE (banana) WHERE canonical_summary IS NOT NULL AND canonical_summary <> '';  -- Covering index for per-jurisdiction coverage counts (migration 070)

-- Matter topics (new normalized table)
CREATE INDEX IF NOT EXISTS idx_matter_topics_topic ON matter_topics(topic);
CREATE INDEX IF NOT EXISTS idx_matter_topics_matter ON matter_topics(matter_id);

-- Matter Appearances
CREATE INDEX IF NOT EXISTS idx_matter_appearances_matter ON matter_appearances(matter_id);
CREATE INDEX IF NOT EXISTS idx_matter_appearances_meeting ON matter_appearances(meeting_id);
CREATE INDEX IF NOT EXISTS idx_matter_appearances_item ON matter_appearances(item_id);
CREATE INDEX IF NOT EXISTS idx_matter_appearances_date ON matter_appearances(appeared_at);
CREATE INDEX IF NOT EXISTS idx_matter_appearances_outcome ON matter_appearances(vote_outcome) WHERE vote_outcome IS NOT NULL;

-- Cache
CREATE INDEX IF NOT EXISTS idx_cache_hash ON cache(content_hash);

-- Queue
CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
CREATE INDEX IF NOT EXISTS idx_queue_city ON queue(banana);
-- Composite index for get_next_for_processing() query.
CREATE INDEX IF NOT EXISTS idx_queue_processing
    ON queue(status, priority DESC, last_enqueued_at ASC);
CREATE INDEX IF NOT EXISTS idx_queue_ready
    ON queue(status, retry_at, priority DESC, last_enqueued_at ASC)
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_queue_claim_heartbeat
    ON queue(heartbeat_at)
    WHERE status = 'processing';

-- Tenant tables
CREATE INDEX IF NOT EXISTS idx_tenant_coverage_city ON tenant_coverage(banana);
CREATE INDEX IF NOT EXISTS idx_tracked_items_tenant ON tracked_items(tenant_id);
CREATE INDEX IF NOT EXISTS idx_tracked_items_city ON tracked_items(banana);
CREATE INDEX IF NOT EXISTS idx_tracked_items_status ON tracked_items(status);

-- Council members
CREATE INDEX IF NOT EXISTS idx_council_members_banana ON council_members(banana);
CREATE INDEX IF NOT EXISTS idx_council_members_normalized ON council_members(normalized_name);
CREATE INDEX IF NOT EXISTS idx_council_members_status ON council_members(status);
CREATE INDEX IF NOT EXISTS idx_council_members_banana_status ON council_members(banana, status);

-- Sponsorships
CREATE INDEX IF NOT EXISTS idx_sponsorships_member ON sponsorships(council_member_id);
CREATE INDEX IF NOT EXISTS idx_sponsorships_matter ON sponsorships(matter_id);
CREATE INDEX IF NOT EXISTS idx_sponsorships_primary ON sponsorships(is_primary) WHERE is_primary = TRUE;

-- Votes
CREATE INDEX IF NOT EXISTS idx_votes_member ON votes(council_member_id);
CREATE INDEX IF NOT EXISTS idx_votes_matter ON votes(matter_id);
CREATE INDEX IF NOT EXISTS idx_votes_meeting ON votes(meeting_id);
CREATE INDEX IF NOT EXISTS idx_votes_member_date ON votes(council_member_id, vote_date DESC);
CREATE INDEX IF NOT EXISTS idx_votes_value ON votes(vote);

-- Committees
CREATE INDEX IF NOT EXISTS idx_committees_banana ON committees(banana);
CREATE INDEX IF NOT EXISTS idx_committees_name ON committees(normalized_name);
CREATE INDEX IF NOT EXISTS idx_committees_status ON committees(status);

-- Committee members
CREATE INDEX IF NOT EXISTS idx_committee_members_committee ON committee_members(committee_id);
CREATE INDEX IF NOT EXISTS idx_committee_members_member ON committee_members(council_member_id);
CREATE INDEX IF NOT EXISTS idx_committee_members_active ON committee_members(committee_id) WHERE left_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_committee_members_dates ON committee_members(joined_at, left_at);

-- Matter appearances (committee_id)
CREATE INDEX IF NOT EXISTS idx_matter_appearances_committee_id ON matter_appearances(committee_id);

-- Deliberations
CREATE INDEX IF NOT EXISTS idx_delib_matter ON deliberations(matter_id);
CREATE INDEX IF NOT EXISTS idx_delib_banana ON deliberations(banana);
CREATE INDEX IF NOT EXISTS idx_delib_comments_delib ON deliberation_comments(deliberation_id);
CREATE INDEX IF NOT EXISTS idx_delib_comments_mod ON deliberation_comments(deliberation_id, mod_status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_delib_comments_unique ON deliberation_comments(deliberation_id, user_id, txt);
CREATE INDEX IF NOT EXISTS idx_delib_votes_comment ON deliberation_votes(comment_id);

-- Happening items
CREATE INDEX IF NOT EXISTS idx_happening_banana_expires ON happening_items(banana, expires_at);
CREATE INDEX IF NOT EXISTS idx_happening_expires ON happening_items(expires_at);

-- Session events
CREATE INDEX IF NOT EXISTS idx_session_events_ip_hash ON session_events(ip_hash, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_session_events_created ON session_events(created_at DESC);

-- =======================
-- FULL-TEXT SEARCH (PostgreSQL GIN indexes)
-- =======================

-- FTS indexes on stored search_vector columns (faster than expression indexes)
CREATE INDEX IF NOT EXISTS idx_meetings_search_vector ON meetings USING gin(search_vector);
CREATE INDEX IF NOT EXISTS idx_items_search_vector ON items USING gin(search_vector);
CREATE INDEX IF NOT EXISTS idx_city_matters_search_vector ON city_matters USING gin(search_vector);

-- Full-text search on council_members (name)
CREATE INDEX IF NOT EXISTS idx_council_members_fts ON council_members
USING gin(to_tsvector('english', name));

-- Full-text search on committees (name)
CREATE INDEX IF NOT EXISTS idx_committees_fts ON committees
USING gin(to_tsvector('english', name));

-- =======================
-- COVERING INDEXES (for common query patterns)
-- =======================

-- Meetings by city sorted by date (covering index for faster reads)
CREATE INDEX IF NOT EXISTS idx_meetings_banana_date_covering
    ON meetings(banana, date DESC) INCLUDE (id, title, summary);

-- Items by meeting sorted by sequence
CREATE INDEX IF NOT EXISTS idx_items_meeting_sequence
    ON items(meeting_id, sequence ASC);

-- Matters by city for city matters listing
CREATE INDEX IF NOT EXISTS idx_city_matters_banana_last_seen
    ON city_matters(banana, last_seen DESC);

-- =======================
-- COMMENTS FOR CRITICAL CONSTRAINTS
-- =======================

COMMENT ON TABLE city_matters IS 'Matters-First Architecture: Each legislative matter has ONE canonical summary reused across all appearances. The id field includes city_banana in hash to prevent cross-city collisions (e.g., BL2025-1098 can exist in multiple cities).';

COMMENT ON COLUMN city_matters.id IS 'Composite hash including city_banana to prevent cross-city collisions. Generated via fallback hierarchy: matter_file (preferred) → matter_id (vendor UUID) → normalized_title (fallback).';

COMMENT ON TABLE matter_appearances IS 'Timeline tracking: Links matters to meetings via agenda items. Enables legislative timeline view showing matter evolution across meetings.';
COMMENT ON COLUMN matter_appearances.appeared_at IS 'Authoritative meeting date; NULL when the source meeting is undated';

COMMENT ON TABLE meeting_topics IS 'Normalized from meetings.topics JSON array. Enables efficient topic filtering and indexing.';

COMMENT ON COLUMN meetings.committee_id IS 'FK to committees. A meeting is an occurrence of a committee. Enables meeting → committee navigation.';

COMMENT ON TABLE item_topics IS 'Normalized from items.topics JSON array. Enables efficient topic filtering and indexing.';

COMMENT ON TABLE council_members IS 'Elected officials registry. ID includes city_banana to prevent cross-city collisions. Normalized from city_matters.sponsors JSONB.';

COMMENT ON COLUMN council_members.normalized_name IS 'Lowercase, trimmed name for matching. Handles vendor variations like "John Smith" vs "JOHN SMITH" vs "Smith, John".';

COMMENT ON TABLE sponsorships IS 'Links council members to matters they sponsor. Normalizes city_matters.sponsors JSONB array.';

COMMENT ON TABLE votes IS 'Individual voting records per member per matter per meeting. Same matter may be voted on multiple times across meetings.';

COMMENT ON TABLE committees IS 'Committee registry per city. ID includes city_banana to prevent cross-city collisions. Enables committee-level vote analysis.';

COMMENT ON TABLE committee_members IS 'Tracks council member committee assignments. left_at NULL means currently serving. Historical tracking enables time-aware queries.';

COMMENT ON COLUMN matter_appearances.committee_id IS 'FK to committees table. Enables "how did Committee X vote" queries. TEXT committee field preserved for backward compat.';

COMMENT ON COLUMN matter_appearances.vote_outcome IS 'Result of committee vote: passed, failed, tabled, withdrawn, referred, amended, unknown, no_vote.';

COMMENT ON COLUMN matter_appearances.vote_tally IS 'JSON vote counts: {"yes": N, "no": N, "abstain": N, "absent": N}. Populated from votes table.';

COMMENT ON TABLE deliberations IS 'Opinion clustering sessions linked to legislative matters. Citizens submit comments and vote agree/disagree/pass.';

COMMENT ON TABLE deliberation_comments IS 'User-submitted statements. mod_status: 0=pending, 1=approved, -1=hidden. Trusted users auto-approved.';

COMMENT ON TABLE deliberation_votes IS 'Votes on comments: -1=disagree, 0=pass, 1=agree. Vote matrix used for PCA clustering.';

COMMENT ON TABLE deliberation_results IS 'Cached clustering output: 2D positions, cluster assignments, consensus scores. Recomputed on demand.';

COMMENT ON TABLE happening_items IS 'AI-curated rankings of important upcoming agenda items. Populated via autonomous analysis, surfaced in frontend.';
COMMENT ON COLUMN happening_items.reason IS 'One-sentence explanation of why this item matters to residents.';
COMMENT ON COLUMN happening_items.expires_at IS 'Usually meeting_date + 1 day. Used for automatic cleanup of stale items.';

COMMENT ON TABLE session_events IS 'Anonymous user journey events. Linked by IP hash (same as rate limiting). 7-day retention via cleanup_old_session_events().';
COMMENT ON COLUMN session_events.ip_hash IS 'SHA256[:16] hash of client IP. Same hash used in rate limiting middleware.';

-- =======================
-- REVISION CAPTURE (see migrations/023 for rationale)
-- =======================
-- Re-syncs overwrite meeting/item fields; these triggers record what
-- changed. Frozen items (summary set) never diff — the upsert's freeze
-- CASEs keep NEW = OLD, so no row is written.

CREATE TABLE IF NOT EXISTS meeting_revisions (
    id BIGSERIAL PRIMARY KEY,
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    changes JSONB NOT NULL  -- {field: {old, new}}, watched fields only
);
CREATE INDEX IF NOT EXISTS idx_meeting_revisions_meeting ON meeting_revisions(meeting_id);
CREATE INDEX IF NOT EXISTS idx_meeting_revisions_changed ON meeting_revisions(changed_at);

CREATE OR REPLACE FUNCTION record_meeting_revision() RETURNS trigger AS $$
DECLARE
    diff JSONB := '{}'::jsonb;
BEGIN
    IF NEW.title IS DISTINCT FROM OLD.title THEN
        diff := diff || jsonb_build_object('title',
            jsonb_build_object('old', OLD.title, 'new', NEW.title));
    END IF;
    IF NEW.date IS DISTINCT FROM OLD.date THEN
        diff := diff || jsonb_build_object('date',
            jsonb_build_object('old', OLD.date, 'new', NEW.date));
    END IF;
    IF NEW.agenda_url IS DISTINCT FROM OLD.agenda_url THEN
        diff := diff || jsonb_build_object('agenda_url',
            jsonb_build_object('old', OLD.agenda_url, 'new', NEW.agenda_url));
    END IF;
    IF NEW.packet_url IS DISTINCT FROM OLD.packet_url THEN
        diff := diff || jsonb_build_object('packet_url',
            jsonb_build_object('old', OLD.packet_url, 'new', NEW.packet_url));
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        diff := diff || jsonb_build_object('status',
            jsonb_build_object('old', OLD.status, 'new', NEW.status));
    END IF;
    IF diff <> '{}'::jsonb THEN
        INSERT INTO meeting_revisions (meeting_id, changes) VALUES (NEW.id, diff);
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_meeting_revisions ON meetings;
CREATE TRIGGER trg_meeting_revisions
    AFTER UPDATE OF title, date, agenda_url, packet_url, status ON meetings
    FOR EACH ROW EXECUTE FUNCTION record_meeting_revision();

CREATE TABLE IF NOT EXISTS item_revisions (
    id BIGSERIAL PRIMARY KEY,
    item_id TEXT NOT NULL, -- original item identity retained with motion evidence
    meeting_id TEXT NOT NULL,  -- denormalized for meeting-history queries
    changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    changes JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_item_revisions_meeting ON item_revisions(meeting_id);

CREATE OR REPLACE FUNCTION record_item_revision() RETURNS trigger AS $$
DECLARE
    diff JSONB := '{}'::jsonb;
BEGIN
    IF NEW.title IS DISTINCT FROM OLD.title THEN
        diff := diff || jsonb_build_object('title',
            jsonb_build_object('old', OLD.title, 'new', NEW.title));
    END IF;
    IF NEW.agenda_number IS DISTINCT FROM OLD.agenda_number THEN
        diff := diff || jsonb_build_object('agenda_number',
            jsonb_build_object('old', OLD.agenda_number, 'new', NEW.agenda_number));
    END IF;
    IF NEW.attachment_hash IS DISTINCT FROM OLD.attachment_hash THEN
        diff := diff || jsonb_build_object('attachment_hash',
            jsonb_build_object('old', OLD.attachment_hash, 'new', NEW.attachment_hash));
    END IF;
    -- body_text can be 15KB+; lengths are the signal, not the payload
    IF NEW.body_text IS DISTINCT FROM OLD.body_text THEN
        diff := diff || jsonb_build_object('body_text',
            jsonb_build_object('old_len', COALESCE(length(OLD.body_text), 0),
                               'new_len', COALESCE(length(NEW.body_text), 0)));
    END IF;
    IF diff <> '{}'::jsonb THEN
        INSERT INTO item_revisions (item_id, meeting_id, changes)
        VALUES (NEW.id, NEW.meeting_id, diff);
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_item_revisions ON items;
CREATE TRIGGER trg_item_revisions
    AFTER UPDATE OF title, agenda_number, attachment_hash, body_text ON items
    FOR EACH ROW EXECUTE FUNCTION record_item_revision();

-- Late additions: items appearing on an already-known agenda inside the
-- notice window (Brown Act: 72h regular, 24h special). The 6h slack
-- excludes multi-pass initial syncs. hours_before_meeting lets consumers
-- pick their own window.
CREATE OR REPLACE VIEW late_additions AS
SELECT
    i.id AS item_id,
    i.meeting_id,
    m.banana,
    m.title AS meeting_title,
    m.date AS meeting_date,
    i.created_at AS item_created_at,
    i.title,
    ROUND((EXTRACT(EPOCH FROM (m.date - i.created_at)) / 3600.0)::numeric, 1)
        AS hours_before_meeting
FROM items i
JOIN meetings m ON m.id = i.meeting_id
WHERE m.date IS NOT NULL
  AND i.created_at > m.created_at + INTERVAL '6 hours'
  AND i.created_at > m.date - INTERVAL '72 hours'
  AND i.created_at < m.date;

CREATE TABLE IF NOT EXISTS item_motions (
    item_id TEXT NOT NULL, -- historical identity; retained if the agenda item is removed
    motion_index SMALLINT NOT NULL CHECK (motion_index >= 0),
    matter_id TEXT NOT NULL REFERENCES city_matters(id) ON DELETE CASCADE,
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    motion_text TEXT NOT NULL,
    outcome TEXT,
    tally JSONB,
    method TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'minutes' CHECK (source IN ('api', 'minutes')),
    content_sha256 TEXT,
    receipt JSONB,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    tally_basis TEXT,
    reported_body TEXT,
    parse_run_id TEXT,
    observation_ordinal INTEGER,
    FOREIGN KEY (parse_run_id, observation_ordinal) REFERENCES minutes_observations(run_id, ordinal),
    PRIMARY KEY (item_id, motion_index, source)
);
CREATE INDEX IF NOT EXISTS idx_item_motions_matter ON item_motions(matter_id, meeting_id);
CREATE INDEX IF NOT EXISTS idx_item_motions_meeting ON item_motions(meeting_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_votes_member_item_motion
    ON votes(council_member_id, matter_id, meeting_id, item_key, motion_index, source);

CREATE TABLE IF NOT EXISTS minutes_documents (
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    content_sha256 TEXT NOT NULL REFERENCES document_blob(content_sha256) ON DELETE CASCADE,
    source_identity TEXT NOT NULL,
    ingested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (meeting_id, content_sha256)
);

CREATE INDEX IF NOT EXISTS idx_minutes_documents_sha ON minutes_documents(content_sha256);

CREATE OR REPLACE FUNCTION preserve_vote_item_key() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.item_id IS NOT NULL THEN
        NEW.item_key := NEW.item_id;
    ELSIF TG_OP = 'UPDATE' THEN
        NEW.item_key := OLD.item_key;
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS votes_preserve_item_key ON votes;
CREATE TRIGGER votes_preserve_item_key
    BEFORE INSERT OR UPDATE OF item_id ON votes
    FOR EACH ROW EXECUTE FUNCTION preserve_vote_item_key();
-- Minutes own the public projection whenever a confirmed motion exists.
-- API evidence remains stored, and becomes visible again on retraction.
CREATE OR REPLACE FUNCTION vote_is_preferred(
    evidence_source text, evidence_meeting text, evidence_matter text, evidence_item text
) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT evidence_source = 'minutes' OR NOT EXISTS (
        SELECT 1 FROM item_motions im
        WHERE im.source = 'minutes'
          AND im.meeting_id = evidence_meeting AND im.matter_id = evidence_matter
          AND (COALESCE(evidence_item, '') = '' OR im.item_id = evidence_item)
    );
$$;
CREATE INDEX IF NOT EXISTS idx_minutes_motion_preference
    ON item_motions(meeting_id, matter_id, item_id) WHERE source = 'minutes';

CREATE OR REPLACE FUNCTION recount_member_votes(member_ids text[])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM id FROM council_members WHERE id = ANY(member_ids) ORDER BY id FOR UPDATE;
    UPDATE council_members cm SET vote_count = (
        SELECT count(*) FROM votes v WHERE v.council_member_id = cm.id
        AND vote_is_preferred(v.source, v.meeting_id, v.matter_id, v.item_key)
    ), updated_at = CURRENT_TIMESTAMP WHERE cm.id = ANY(member_ids);
END;
$$;

-- Statement transition tables cover inserts, corrections, deletes, cascades,
-- and source changes. Motion changes also affect API-only members.
CREATE OR REPLACE FUNCTION maintain_preferred_vote_counts()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    affected text[] := ARRAY[]::text[];
    additional text[] := ARRAY[]::text[];
BEGIN
    IF TG_TABLE_NAME = 'votes' THEN
        IF TG_OP <> 'DELETE' THEN
            SELECT array_agg(DISTINCT council_member_id) INTO affected FROM new_count_rows;
        END IF;
        IF TG_OP <> 'INSERT' THEN
            SELECT array_agg(DISTINCT council_member_id) INTO additional FROM old_count_rows;
        END IF;
    ELSE
        IF TG_OP <> 'DELETE' THEN
            SELECT array_agg(DISTINCT v.council_member_id) INTO affected
            FROM votes v JOIN new_count_rows n
              ON n.meeting_id = v.meeting_id AND n.matter_id = v.matter_id;
        END IF;
        IF TG_OP <> 'INSERT' THEN
            SELECT array_agg(DISTINCT v.council_member_id) INTO additional
            FROM votes v JOIN old_count_rows o
              ON o.meeting_id = v.meeting_id AND o.matter_id = v.matter_id;
        END IF;
    END IF;
    PERFORM recount_member_votes(COALESCE(affected, ARRAY[]::text[]) || COALESCE(additional, ARRAY[]::text[]));
    IF TG_TABLE_NAME = 'votes' AND TG_OP <> 'DELETE' THEN
        UPDATE council_members cm SET last_seen = GREATEST(cm.last_seen, n.last_vote)
        FROM (SELECT council_member_id, max(vote_date) AS last_vote
              FROM new_count_rows GROUP BY council_member_id) n
        WHERE cm.id = n.council_member_id;
    END IF;
    RETURN NULL;
END;
$$;
DROP TRIGGER IF EXISTS votes_maintain_member_count ON votes;
DROP FUNCTION IF EXISTS maintain_vote_count();
DROP TRIGGER IF EXISTS votes_count_insert ON votes;
CREATE TRIGGER votes_count_insert AFTER INSERT ON votes
    REFERENCING NEW TABLE AS new_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
DROP TRIGGER IF EXISTS votes_count_update ON votes;
CREATE TRIGGER votes_count_update AFTER UPDATE ON votes
    REFERENCING OLD TABLE AS old_count_rows NEW TABLE AS new_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
DROP TRIGGER IF EXISTS votes_count_delete ON votes;
CREATE TRIGGER votes_count_delete AFTER DELETE ON votes
    REFERENCING OLD TABLE AS old_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
DROP TRIGGER IF EXISTS motions_count_insert ON item_motions;
CREATE TRIGGER motions_count_insert AFTER INSERT ON item_motions
    REFERENCING NEW TABLE AS new_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
DROP TRIGGER IF EXISTS motions_count_update ON item_motions;
CREATE TRIGGER motions_count_update AFTER UPDATE ON item_motions
    REFERENCING OLD TABLE AS old_count_rows NEW TABLE AS new_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
DROP TRIGGER IF EXISTS motions_count_delete ON item_motions;
CREATE TRIGGER motions_count_delete AFTER DELETE ON item_motions
    REFERENCING OLD TABLE AS old_count_rows FOR EACH STATEMENT
    EXECUTE FUNCTION maintain_preferred_vote_counts();
SELECT recount_member_votes(array_agg(id)) FROM council_members;

-- Roster normalization as a separate derived layer. The raw table is not altered.
--
-- council_members.name stays exactly what the minutes printed, including
-- "ALD. BAUMAN" and "District Attorney", and no column of that table is written
-- by normalization -- not even updated_at. Derived values live here instead, so
-- which half is authoritative is a question about which table you read, not a
-- question about which column and what its comment says.
--
-- Everything below is recomputable from council_members.name, votes and
-- meetings.title by scripts/normalize_roster.py. Dropping it loses nothing.

CREATE TABLE IF NOT EXISTS council_member_profiles (
    council_member_id TEXT PRIMARY KEY REFERENCES council_members(id) ON DELETE CASCADE,
    -- The label to show. clean_name already strips the title and the gazetteer
    -- already applies it when resolving, so the stored label was the only thing
    -- still carrying one.
    display_name      TEXT NOT NULL,
    -- Which rows are one person. A bare-surname row ("McNeill") and a full-name
    -- row ("Sean McNeill") are the same member; ingestion creates a row per
    -- distinct printed spelling, so these accumulate.
    person_key        TEXT,
    -- False for a staff role or parse artifact captured as a member. Such rows
    -- are flagged, never deleted: the row is evidence of what the document said
    -- and its id may already be referenced by votes.
    is_person         BOOLEAN NOT NULL,
    derived_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_member_profiles_person_key
    ON council_member_profiles(person_key) WHERE person_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_member_profiles_not_person
    ON council_member_profiles(council_member_id) WHERE is_person IS FALSE;

COMMENT ON TABLE council_member_profiles IS
    'Derived labels and clustering over council_members. Raw names are never '
    'edited; recomputed in full by scripts/normalize_roster.py.';

-- A member's votes belong to a body, not to a city. Wauwatosa's minutes include
-- the Milwaukee Metro Fire Rescue Board of Directors, whose directors are also
-- genuine Wauwatosa officials: the motions are real and belong to that board,
-- not to the Common Council, so a city-wide vote_count sums two offices.
-- meetings.title already records which body sat, so membership is derivable and
-- no row needs inventing or discarding.
CREATE TABLE IF NOT EXISTS member_bodies (
    council_member_id TEXT NOT NULL REFERENCES council_members(id) ON DELETE CASCADE,
    body              TEXT NOT NULL,
    vote_count        INTEGER NOT NULL DEFAULT 0,
    first_vote        DATE,
    last_vote         DATE,
    derived_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (council_member_id, body)
);
CREATE INDEX IF NOT EXISTS idx_member_bodies_body ON member_bodies(body);

COMMENT ON TABLE member_bodies IS
    'Derived: which bodies a member is recorded voting in, and how often. '
    'Recomputed from votes joined to meetings.title by scripts/normalize_roster.py.';

-- A body acts, not only hosts. Formalizes what the pipeline already produces.
--
-- 460 rows in council_members are not people, and they already hold 9,242
-- sponsorships and 1,020 votes: Jacksonville's "Land Use & Zoning Committee"
-- sponsors 378 matters, Napa's "Board of Supervisors" 366, Madison's "BOARD OF
-- PUBLIC WORKS" 188. A committee recommending or sponsoring at the council level
-- is real and already recorded -- as a fake person. This gives it somewhere to be.
--
-- Derived layer again: the raw rows stay exactly as captured, and everything here
-- is recomputable by scripts/normalize_roster.py.

-- Which kind of actor a raw roster row actually names. "Not a person" conflated
-- four things that need different handling: a body can move and sponsor, a bare
-- role is a person the minutes declined to name, an artifact is a parse failure.
ALTER TABLE council_member_profiles
    ADD COLUMN IF NOT EXISTS actor_kind TEXT
        CHECK (actor_kind IN ('person', 'body', 'role', 'artifact'));

CREATE TABLE IF NOT EXISTS bodies (
    id          TEXT PRIMARY KEY,
    banana      TEXT NOT NULL,
    name        TEXT NOT NULL,
    -- A body observed only as an actor has no meetings of its own in our corpus;
    -- one observed only as a venue has never been recorded acting. Both are real.
    seen_as_venue BOOLEAN NOT NULL DEFAULT FALSE,
    seen_as_actor BOOLEAN NOT NULL DEFAULT FALSE,
    derived_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (banana, name)
);
CREATE INDEX IF NOT EXISTS idx_bodies_banana ON bodies(banana);

COMMENT ON TABLE bodies IS
    'Deliberative bodies, derived from meetings.title (as venue) and from roster '
    'rows that name a body rather than a person (as actor).';

-- Who moved, seconded, sponsored or recommended. One motion can carry a mover, a
-- seconder and a recommending committee at once, so this is a join and not
-- columns on item_motions. The actor is a person or a body, never both.
CREATE TABLE IF NOT EXISTS motion_actors (
    item_id      TEXT NOT NULL,
    motion_index SMALLINT NOT NULL,
    source       TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('mover', 'seconder', 'sponsor', 'recommender')),
    person_id    TEXT REFERENCES council_members(id) ON DELETE CASCADE,
    body_id      TEXT REFERENCES bodies(id) ON DELETE CASCADE,
    derived_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((person_id IS NULL) <> (body_id IS NULL)),
    FOREIGN KEY (item_id, motion_index, source)
        REFERENCES item_motions(item_id, motion_index, source) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_motion_actors
    ON motion_actors(item_id, motion_index, source, role,
                     COALESCE(person_id, ''), COALESCE(body_id, ''));
CREATE INDEX IF NOT EXISTS idx_motion_actors_person ON motion_actors(person_id) WHERE person_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_motion_actors_body ON motion_actors(body_id) WHERE body_id IS NOT NULL;

COMMENT ON TABLE motion_actors IS
    'Who acted on a motion and in what role. A recommending committee is an actor '
    'here rather than a withheld observation; see reported_committee_action.';

-- Who sponsors a matter, when the sponsor is a body rather than a person.
--
-- sponsorships is keyed council_member_id, so the 6,308 rows where a committee
-- sponsors a matter are stored as a fake person: Jacksonville's "Land Use &
-- Zoning Committee" holds 378, Napa's "Board of Supervisors" 366. motion_actors
-- cannot hold them -- it is keyed (item_id, motion_index) and a matter sponsored
-- at introduction has no motion to hang on. This is the matter-level equivalent.
--
-- Derived: sponsorships stays exactly as captured and is still the raw record.

CREATE TABLE IF NOT EXISTS matter_actors (
    matter_id   TEXT NOT NULL REFERENCES city_matters(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('sponsor', 'co_sponsor', 'requester', 'referrer')),
    person_id   TEXT REFERENCES council_members(id) ON DELETE CASCADE,
    body_id     TEXT REFERENCES bodies(id) ON DELETE CASCADE,
    -- Retained from the raw sponsorship so ordering and primacy survive the move.
    is_primary  BOOLEAN NOT NULL DEFAULT FALSE,
    actor_order INTEGER,
    derived_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((person_id IS NULL) <> (body_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_matter_actors
    ON matter_actors(matter_id, role, COALESCE(person_id, ''), COALESCE(body_id, ''));
CREATE INDEX IF NOT EXISTS idx_matter_actors_person ON matter_actors(person_id) WHERE person_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_matter_actors_body ON matter_actors(body_id) WHERE body_id IS NOT NULL;

COMMENT ON TABLE matter_actors IS
    'Derived from sponsorships: the same sponsorship expressed with the actor it '
    'actually names, a person or a body. A role-only sponsor ("Mayor") and a parse '
    'artifact are excluded -- neither identifies an actor to attribute to.';

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'matter_appearances'::regclass
                     AND conname = 'matter_appearances_referrer_parse_run_id_fkey') THEN
        ALTER TABLE matter_appearances ADD CONSTRAINT matter_appearances_referrer_parse_run_id_fkey
            FOREIGN KEY (referrer_parse_run_id) REFERENCES minutes_parse_runs(id);
    END IF;
END $$;
ALTER TABLE items SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_vacuum_scale_factor = 0.02);
ALTER TABLE city_matters SET (autovacuum_vacuum_scale_factor = 0.02);

-- Census of Governments units and website scans (migrations 060, 061).
CREATE TABLE IF NOT EXISTS census_government_units (
    census_id TEXT PRIMARY KEY,                 -- CENSUS_ID_PID6: present and unique on every row
    census_gidid TEXT,                          -- CENSUS_ID_GIDID: absent for 36 units new in 2022
    vintage INTEGER NOT NULL,                   -- Census of Governments year (2022)
    sheet TEXT NOT NULL,                        -- general | special | school | dependent_school
    unit_name TEXT NOT NULL,
    unit_type TEXT,                             -- UNIT_TYPE, FUNCTION_NAME or school level, verbatim
    state TEXT,                                 -- null on some inactive units
    city TEXT,
    county_area TEXT,
    fips_state TEXT,
    fips_county TEXT,
    web_address TEXT,                           -- verbatim, often a bare host
    web_host TEXT,                              -- lowercased host without www., for ownership checks
    population INTEGER,
    is_active BOOLEAN,
    loaded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- The jurisdiction this unit is: matched by name to existing coverage, or onboarded from a scan.
    banana TEXT REFERENCES jurisdictions (banana) ON UPDATE CASCADE ON DELETE SET NULL,
    match_method TEXT                           -- name | onboarded
);
CREATE INDEX IF NOT EXISTS idx_census_units_state ON census_government_units (state);
CREATE INDEX IF NOT EXISTS idx_census_units_host ON census_government_units (web_host);
CREATE INDEX IF NOT EXISTS idx_census_units_banana ON census_government_units (banana);

CREATE TABLE IF NOT EXISTS census_unit_scans (
    census_id TEXT PRIMARY KEY REFERENCES census_government_units (census_id) ON DELETE CASCADE,
    -- Homepage probe: one fetch, which agenda vendors and meeting pages it links.
    probe_version INTEGER NOT NULL,
    probed_at TIMESTAMP NOT NULL,
    url TEXT NOT NULL,
    http_status INTEGER,
    final_url TEXT,
    error TEXT,
    vendors JSONB,                              -- {vendor: slug-or-true}
    meeting_links JSONB,                        -- candidate meeting/agenda pages
    -- Discovery: the selfhosted adapter's index parse of those pages.
    discovery_version INTEGER,
    tested_at TIMESTAMP,
    discovery_passed BOOLEAN,
    discovery_page TEXT,                        -- the page a registry entry is built from
    discovery_pages JSONB,                      -- per-page metrics and errors
    registry_slug TEXT                          -- selfhosted_sites.json key once written
);
CREATE INDEX IF NOT EXISTS idx_census_unit_scans_passed ON census_unit_scans (discovery_passed) WHERE discovery_passed;

-- Dockets: proceedings in a commission's case system (migration 063). A docket
-- is the container a meeting is for an agenda; a filing is its unit, as an item
-- is a meeting's, with attachments in the items shape.
CREATE TABLE IF NOT EXISTS dockets (
    id TEXT PRIMARY KEY,                -- id_generation.generate_docket_id
    banana TEXT NOT NULL REFERENCES jurisdictions (banana) ON UPDATE CASCADE ON DELETE CASCADE,
    system TEXT NOT NULL,               -- data/docket_systems.json key (nydps, txpuc ...)
    case_key TEXT NOT NULL,             -- the system's own case identifier, as its URLs carry it
    docket_number TEXT,                 -- the number the commission prints, when the listing shows it
    title TEXT,                         -- the case caption, when the listing shows it
    url TEXT NOT NULL,                  -- the case page a person opens
    first_filed_on DATE,
    last_filed_on DATE,
    filing_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (system, case_key)
);
CREATE INDEX IF NOT EXISTS idx_dockets_banana ON dockets (banana, last_filed_on DESC);

CREATE TABLE IF NOT EXISTS docket_filings (
    id TEXT PRIMARY KEY,                -- id_generation.generate_docket_filing_id
    docket_id TEXT NOT NULL REFERENCES dockets (id) ON DELETE CASCADE,
    vendor_filing_id TEXT NOT NULL,     -- the system's identity for the filing
    sequence INTEGER NOT NULL,          -- position in filing order within the docket
    title TEXT NOT NULL,
    filing_type TEXT,                   -- as the system labels it (Testimony, Orders, ...)
    description TEXT,
    filer TEXT,
    filed_on DATE,
    attachments JSONB NOT NULL DEFAULT '[]',
    attachment_hash TEXT,               -- pipeline.utils.hash_attachments_fast
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (docket_id, vendor_filing_id)
);
CREATE INDEX IF NOT EXISTS idx_docket_filings_docket ON docket_filings (docket_id, sequence);
CREATE INDEX IF NOT EXISTS idx_docket_filings_filed ON docket_filings (filed_on);
