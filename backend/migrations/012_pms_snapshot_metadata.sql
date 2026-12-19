ALTER TABLE pms_sync_checkpoints ADD COLUMN IF NOT EXISTS snapshot_metadata jsonb;
