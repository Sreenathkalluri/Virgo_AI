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
