BEGIN;

ALTER TABLE app_users
    ADD COLUMN IF NOT EXISTS display_name TEXT,
    ADD COLUMN IF NOT EXISTS default_property_id TEXT,
    ADD COLUMN IF NOT EXISTS account_role TEXT,
    ADD COLUMN IF NOT EXISTS account_plan TEXT;

COMMIT;
