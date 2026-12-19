-- One canonical table per supported provider financial dataset. Keep the
-- old generic rows as a pre-cutover copy for audit and rollback.
DO $$
DECLARE
    dataset record;
    missing bigint;
BEGIN
    LOCK TABLE pms_records IN SHARE MODE;
    FOR dataset IN SELECT * FROM (VALUES
        ('mews', 'payments', 'mews_payments'),
        ('mews', 'bills', 'mews_bills'),
        ('mews', 'financial_transactions', 'mews_order_items'),
        ('cloudbeds', 'payments', 'cloudbeds_payments'),
        ('cloudbeds', 'financial_transactions', 'cloudbeds_financial_transactions')
    ) AS datasets(provider, resource, destination)
    LOOP
        EXECUTE format('CREATE TABLE IF NOT EXISTS %I (LIKE pms_records INCLUDING ALL)', dataset.destination);
        EXECUTE format('REVOKE ALL ON %I FROM PUBLIC', dataset.destination);
        IF obj_description(to_regclass(dataset.destination), 'pg_class') = 'Canonical financial storage migrated by Virgo 014' THEN
            CONTINUE;
        END IF;
        EXECUTE format('
            INSERT INTO %I (scope, record_id, payload, source_payload, synced_at)
            SELECT scope, record_id, payload, source_payload, synced_at FROM pms_records
            WHERE payload ->> ''pms'' = $1 AND split_part(scope, '':'', 4) = $2
            ON CONFLICT (scope, record_id) DO NOTHING
        ', dataset.destination) USING dataset.provider, dataset.resource;
        EXECUTE format('
            SELECT count(*) FROM pms_records AS original
            WHERE original.payload ->> ''pms'' = $1 AND split_part(original.scope, '':'', 4) = $2
                AND NOT EXISTS (
                    SELECT 1 FROM %I AS migrated
                    WHERE migrated.scope = original.scope AND migrated.record_id = original.record_id
                )
        ', dataset.destination) INTO missing USING dataset.provider, dataset.resource;
        IF missing <> 0 THEN
            RAISE EXCEPTION 'Incomplete financial migration for %', dataset.destination;
        END IF;
        EXECUTE format('COMMENT ON TABLE %I IS %L', dataset.destination,
                       'Canonical financial storage migrated by Virgo 014');
    END LOOP;
END
$$;
