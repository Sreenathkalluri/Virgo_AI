ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS integration jsonb;
ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS event_type text;
ALTER TABLE pms_events ADD COLUMN IF NOT EXISTS provider_timestamp timestamptz;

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
