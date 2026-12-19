-- PMS schema installed by PostgresStore on the configured PMS database.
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
