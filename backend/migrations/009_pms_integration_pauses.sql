CREATE TABLE IF NOT EXISTS pms_integration_pauses (
    scope text PRIMARY KEY,
    retry_at timestamptz NOT NULL,
    reason text NOT NULL
);
REVOKE ALL ON pms_integration_pauses FROM PUBLIC;
