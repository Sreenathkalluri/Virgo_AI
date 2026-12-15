CREATE TABLE IF NOT EXISTS pms_records (
    scope text NOT NULL,
    record_id text NOT NULL,
    payload jsonb NOT NULL,
    synced_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, record_id)
);
REVOKE ALL ON pms_records FROM PUBLIC;
