-- Complete Virgo schema for a fresh single database with pgvector.
-- Run as the database owner, then apply runtime_role.sql.
BEGIN;
SET LOCAL search_path TO public;

-- Authentication and chat history.
CREATE TABLE IF NOT EXISTS app_users (
    id BIGSERIAL PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE app_users
    ADD COLUMN IF NOT EXISTS display_name TEXT,
    ADD COLUMN IF NOT EXISTS default_property_id TEXT,
    ADD COLUMN IF NOT EXISTS account_role TEXT,
    ADD COLUMN IF NOT EXISTS account_plan TEXT;
CREATE TABLE IF NOT EXISTS app_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS app_sessions_user_idx ON app_sessions(user_id);

-- Legacy email allowlist retained for existing installations; authentication
-- and signup no longer depend on this table. Property access uses PMS_PROPERTIES.
CREATE TABLE IF NOT EXISTS approved_emails (
    email TEXT PRIMARY KEY,
    is_approved BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (email = lower(trim(email)))
);

-- Saved chat history.
CREATE TABLE IF NOT EXISTS chat_history_conversations (
    id UUID PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    hotel_id TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    additional_hotels TEXT[] NOT NULL DEFAULT '{}',
    title TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS chat_history_conversations_recent_idx
    ON chat_history_conversations (user_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS chat_history_conversations_expiry_idx
    ON chat_history_conversations (updated_at, id);

CREATE TABLE IF NOT EXISTS chat_exchanges (
    conversation_id UUID NOT NULL REFERENCES chat_history_conversations(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    question TEXT NOT NULL,
    asked_at TIMESTAMPTZ NOT NULL,
    answer TEXT NOT NULL,
    answered_at TIMESTAMPTZ NOT NULL,
    property_answers JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (conversation_id, version)
);

-- PMS storage used by the API and worker.
CREATE UNLOGGED TABLE IF NOT EXISTS pms_cache_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE,
    value text,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS pms_cache_expiry_idx ON pms_cache_entries (expires_at);
CREATE UNLOGGED TABLE IF NOT EXISTS pms_cache_items (
    entry_id bigint NOT NULL REFERENCES pms_cache_entries(id) ON DELETE CASCADE,
    field text COLLATE "C" NOT NULL,
    value text,
    score double precision,
    PRIMARY KEY (entry_id, field)
);
CREATE INDEX IF NOT EXISTS pms_cache_queue_idx ON pms_cache_items (entry_id, score, field)
    WHERE score IS NOT NULL;

-- Logged aggregate history survives expiration and cache rebuilds.
CREATE TABLE IF NOT EXISTS pms_daily_metrics (
    property_scope text NOT NULL,
    report_date date NOT NULL,
    metric text NOT NULL,
    payload jsonb NOT NULL,
    captured_at timestamptz NOT NULL,
    PRIMARY KEY (property_scope, report_date, metric)
);
CREATE INDEX IF NOT EXISTS pms_daily_metrics_date_idx ON pms_daily_metrics (report_date);
REVOKE ALL ON pms_daily_metrics FROM PUBLIC;

-- Durable PMS event inbox.
CREATE TABLE IF NOT EXISTS pms_events (
    scope text NOT NULL,
    delivery_id text NOT NULL,
    record_id text NOT NULL,
    deletion_hint boolean NOT NULL DEFAULT false,
    received_at timestamptz NOT NULL DEFAULT now(),
    available_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'retry', 'completed', 'failed', 'dead_letter')),
    attempts integer NOT NULL DEFAULT 0,
    attempt_history jsonb NOT NULL DEFAULT '[]'::jsonb,
    claim_token text,
    lease_until timestamptz,
    finished_at timestamptz,
    last_error text,
    PRIMARY KEY (scope, delivery_id)
);
CREATE INDEX IF NOT EXISTS pms_events_ready_idx
    ON pms_events (scope, available_at, delivery_id) WHERE status IN ('pending', 'retry');
CREATE INDEX IF NOT EXISTS pms_events_recover_idx
    ON pms_events (scope, lease_until) WHERE status = 'processing';
CREATE INDEX IF NOT EXISTS pms_events_retention_idx
    ON pms_events (finished_at) WHERE finished_at IS NOT NULL;
REVOKE ALL ON pms_events FROM PUBLIC;

CREATE TABLE IF NOT EXISTS pms_sync_checkpoints (
    scope text PRIMARY KEY,
    checkpoint timestamptz NOT NULL,
    last_full_sync timestamptz,
    snapshot_metadata jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON pms_sync_checkpoints FROM PUBLIC;

CREATE TABLE IF NOT EXISTS pms_integration_pauses (
    scope text PRIMARY KEY,
    retry_at timestamptz NOT NULL,
    reason text NOT NULL
);
REVOKE ALL ON pms_integration_pauses FROM PUBLIC;

ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS integration jsonb;
ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS event_type text;
ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS provider_timestamp timestamptz;

-- Keep legacy dead-letter rows readable and compatible with rolling deployments.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'pms_events'::regclass
          AND conname = 'pms_events_status_check'
          AND position('''failed''' in pg_get_constraintdef(oid)) = 0
    ) THEN
        ALTER TABLE pms_events DROP CONSTRAINT pms_events_status_check;
        ALTER TABLE pms_events ADD CONSTRAINT pms_events_status_check
            CHECK (status IN ('pending', 'processing', 'retry', 'completed', 'failed', 'dead_letter'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS pms_events_property_status_idx
    ON pms_events ((integration->>'property_id'), status, received_at) WHERE integration IS NOT NULL;
CREATE INDEX IF NOT EXISTS pms_events_terminal_idx
    ON pms_events (status, finished_at) WHERE status IN ('completed', 'failed', 'dead_letter');

CREATE TABLE IF NOT EXISTS pms_ignored_events (
    id text PRIMARY KEY,
    scope text NOT NULL,
    integration jsonb NOT NULL,
    classification text NOT NULL CHECK (classification IN ('unknown', 'unsupported')),
    fingerprint text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pms_ignored_events_retention_idx ON pms_ignored_events (received_at);
CREATE INDEX IF NOT EXISTS pms_ignored_events_status_idx ON pms_ignored_events (scope, classification);
REVOKE ALL ON pms_ignored_events FROM PUBLIC;

-- Logged normalized provider records survive cache expiry.
CREATE TABLE IF NOT EXISTS pms_records (
    scope text NOT NULL,
    record_id text NOT NULL,
    payload jsonb NOT NULL,
    source_payload jsonb,
    synced_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, record_id)
);
REVOKE ALL ON pms_records FROM PUBLIC;
CREATE INDEX IF NOT EXISTS pms_records_reporting_day_idx ON pms_records (scope, (payload ->> 'day'));

-- Expiring property-scoped pgvector knowledge.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE UNLOGGED TABLE IF NOT EXISTS hotel_knowledge_corpora (
    scope text PRIMARY KEY,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS hotel_knowledge_expiry_idx ON hotel_knowledge_corpora (expires_at);
CREATE UNLOGGED TABLE IF NOT EXISTS hotel_knowledge_chunks (
    scope text NOT NULL REFERENCES hotel_knowledge_corpora(scope) ON DELETE CASCADE,
    position integer NOT NULL,
    source text NOT NULL,
    content text NOT NULL,
    embedding vector(1536) NOT NULL,
    PRIMARY KEY (scope, position)
);
CREATE INDEX IF NOT EXISTS hotel_knowledge_embedding_idx
    ON hotel_knowledge_chunks USING hnsw (embedding vector_cosine_ops);



ALTER TABLE pms_records ADD COLUMN IF NOT EXISTS source_payload jsonb;

-- One canonical table per supported provider financial dataset. Keep the
-- old generic rows as a pre-cutover copy for audit and rollback.
DO $$
DECLARE
    dataset record;
    missing bigint;
BEGIN
    LOCK TABLE pms_records IN SHARE MODE;
    FOR dataset IN SELECT * FROM (VALUES
        ('mews', 'payments', 'mews_payments'),
        ('mews', 'bills', 'mews_bills'),
        ('mews', 'financial_transactions', 'mews_order_items'),
        ('cloudbeds', 'payments', 'cloudbeds_payments'),
        ('cloudbeds', 'financial_transactions', 'cloudbeds_financial_transactions')
    ) AS datasets(provider, resource, destination)
    LOOP
        EXECUTE format('CREATE TABLE IF NOT EXISTS %I (LIKE pms_records INCLUDING ALL)', dataset.destination);
        EXECUTE format('REVOKE ALL ON %I FROM PUBLIC', dataset.destination);
        IF obj_description(to_regclass(dataset.destination), 'pg_class') = 'Canonical financial storage migrated by Virgo 014' THEN
            CONTINUE;
        END IF;
        EXECUTE format('
            INSERT INTO %I (scope, record_id, payload, source_payload, synced_at)
            SELECT scope, record_id, payload, source_payload, synced_at FROM pms_records
            WHERE payload ->> ''pms'' = $1 AND split_part(scope, '':'', 4) = $2
            ON CONFLICT (scope, record_id) DO NOTHING
        ', dataset.destination) USING dataset.provider, dataset.resource;
        EXECUTE format('
            SELECT count(*) FROM pms_records AS original
            WHERE original.payload ->> ''pms'' = $1 AND split_part(original.scope, '':'', 4) = $2
                AND NOT EXISTS (
                    SELECT 1 FROM %I AS migrated
                    WHERE migrated.scope = original.scope AND migrated.record_id = original.record_id
                )
        ', dataset.destination) INTO missing USING dataset.provider, dataset.resource;
        IF missing <> 0 THEN
            RAISE EXCEPTION 'Incomplete financial migration for %', dataset.destination;
        END IF;
        EXECUTE format('COMMENT ON TABLE %I IS %L', dataset.destination,
                       'Canonical financial storage migrated by Virgo 014');
    END LOOP;
END
$$;

DO $$
DECLARE
    provider text;
    resource text;
    destination text;
BEGIN
    LOCK TABLE pms_records IN SHARE MODE;
    FOREACH provider IN ARRAY ARRAY['mews', 'cloudbeds'] LOOP
        FOREACH resource IN ARRAY ARRAY['reservations', 'guests', 'rooms', 'services'] LOOP
            destination := provider || '_' || resource;
            IF obj_description(to_regclass(destination), 'pg_class') = 'Virgo operational storage migrated by 015' THEN
                CONTINUE;
            END IF;
            EXECUTE format('CREATE TABLE IF NOT EXISTS %I (LIKE pms_records INCLUDING ALL)', destination);
            EXECUTE format('REVOKE ALL ON %I FROM PUBLIC', destination);
            EXECUTE format('
                INSERT INTO %I (scope, record_id, payload, source_payload, synced_at)
                SELECT scope, record_id, payload, source_payload, synced_at FROM pms_records
                WHERE payload ->> ''pms'' = $1 AND split_part(scope, '':'', 4) = $2
                ON CONFLICT (scope, record_id) DO NOTHING
            ', destination) USING provider, resource;
            EXECUTE format('COMMENT ON TABLE %I IS %L', destination, 'Virgo operational storage migrated by 015');
        END LOOP;
    END LOOP;
END
$$;

CREATE TABLE IF NOT EXISTS pms_sync_pages (
    scope text NOT NULL,
    page_key text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (scope, page_key)
);
CREATE TABLE IF NOT EXISTS pms_refresh_requests (
    queue_key text NOT NULL,
    item text NOT NULL,
    available_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (queue_key, item)
);
CREATE INDEX IF NOT EXISTS pms_refresh_requests_due_idx ON pms_refresh_requests (queue_key, available_at, item);
CREATE TABLE IF NOT EXISTS mews_availability_days (
    scope text NOT NULL,
    report_date date NOT NULL,
    payload jsonb NOT NULL,
    captured_at timestamptz NOT NULL,
    PRIMARY KEY (scope, report_date)
);
REVOKE ALL ON pms_sync_pages, pms_refresh_requests, mews_availability_days FROM PUBLIC;

INSERT INTO pms_refresh_requests(queue_key, item, available_at)
SELECT entry.name, item.field, to_timestamp(item.score)
FROM pms_cache_entries entry JOIN pms_cache_items item ON item.entry_id = entry.id
WHERE entry.name LIKE '%:snapshot-refresh' AND entry.expires_at > statement_timestamp() AND item.score IS NOT NULL
ON CONFLICT DO NOTHING;


COMMIT;
