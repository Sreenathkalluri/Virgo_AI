CREATE TABLE IF NOT EXISTS pms_events (
    scope text NOT NULL,
    delivery_id text NOT NULL,
    record_id text NOT NULL,
    deletion_hint boolean NOT NULL DEFAULT false,
    received_at timestamptz NOT NULL DEFAULT now(),
    available_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'retry', 'completed', 'dead_letter')),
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
