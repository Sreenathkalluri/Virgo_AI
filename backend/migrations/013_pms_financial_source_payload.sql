ALTER TABLE pms_records ADD COLUMN IF NOT EXISTS source_payload jsonb;
CREATE INDEX IF NOT EXISTS pms_records_reporting_day_idx ON pms_records (scope, (payload ->> 'day'));
