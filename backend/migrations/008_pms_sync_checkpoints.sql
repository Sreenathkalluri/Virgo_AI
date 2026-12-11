CREATE TABLE IF NOT EXISTS pms_sync_checkpoints (
    scope text PRIMARY KEY,
    checkpoint timestamptz NOT NULL,
    last_full_sync timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON pms_sync_checkpoints FROM PUBLIC;
