-- Bind these parameters from the authorized Cloudbeds property configuration.
-- reservation_scope and guest_scope come from PMSCache.key for their respective resources.
-- The query exposes identifiers for reservations and presence flags for guests.
WITH inputs AS (
    SELECT %(reservation_scope)s::text AS reservation_scope,
           %(guest_scope)s::text AS guest_scope,
           %(report_date)s::date AS report_date,
           %(property_timezone)s::text AS property_timezone
), bounds AS (
    SELECT *, report_date::timestamp AT TIME ZONE property_timezone AS day_start,
           (report_date + 1)::timestamp AT TIME ZONE property_timezone AS day_end
    FROM inputs
), saved_reservations AS (
    SELECT r.record_id, r.payload, (r.payload ->> 'created_at')::timestamptz AS created_at,
           r.payload ->> 'start' AS arrival_date
    FROM bounds b JOIN cloudbeds_reservations r ON r.scope = b.reservation_scope
), categories AS (
    SELECT 'created' AS match_basis, count(*) FILTER (WHERE created_at IS NULL) AS undated_count
    FROM saved_reservations
    UNION ALL
    SELECT 'arrival', count(*) FILTER (WHERE arrival_date IS NULL)
    FROM saved_reservations
), matches AS (
    SELECT 'created' AS match_basis, r.record_id, r.payload
    FROM saved_reservations r CROSS JOIN bounds b
    WHERE r.created_at >= b.day_start AND r.created_at < b.day_end
    UNION ALL
    SELECT 'arrival', r.record_id, r.payload
    FROM saved_reservations r CROSS JOIN bounds b
    WHERE r.arrival_date = to_char(b.report_date, 'YYYY-MM-DD')
)
SELECT b.report_date, c.match_basis,
       m.record_id AS reservation_reference, m.payload ->> 'status' AS reservation_status,
       CASE WHEN m.record_id IS NOT NULL THEN guest_status.linked_count END AS linked_guest_count,
       CASE WHEN m.record_id IS NOT NULL THEN guest_status.saved_count END AS saved_guest_record_count,
       reservation_sync.checkpoint AS last_reservation_poll_checkpoint,
       guest_sync.checkpoint AS last_guest_poll_checkpoint,
       reservation_sync.last_full_sync AS last_full_reservation_sync,
       cooldown.reason AS poll_pause_reason, cooldown.retry_at AS poll_retry_at,
       EXISTS (SELECT 1 FROM pms_sync_pages WHERE scope = b.reservation_scope AND page_key = '@run')
           AS full_import_pending,
       CASE
           WHEN m.record_id IS NOT NULL THEN 'match_in_saved_snapshot'
           WHEN reservation_sync.last_full_sync IS NULL
               OR reservation_sync.snapshot_metadata IS NULL
               OR reservation_sync.snapshot_metadata ->> 'coverage_unverified' = 'true'
               OR reservation_sync.checkpoint < b.day_end
               OR c.undated_count > 0 THEN 'coverage_unverified'
           ELSE 'no_match_in_verified_saved_snapshot'
       END AS result
FROM bounds b CROSS JOIN categories c
LEFT JOIN matches m ON m.match_basis = c.match_basis
LEFT JOIN pms_sync_checkpoints reservation_sync ON reservation_sync.scope = b.reservation_scope
LEFT JOIN pms_sync_checkpoints guest_sync ON guest_sync.scope = b.guest_scope
LEFT JOIN pms_integration_pauses cooldown ON cooldown.scope = b.reservation_scope AND cooldown.retry_at > now()
LEFT JOIN LATERAL (
    SELECT count(*) AS linked_count, count(g.record_id) AS saved_count
    FROM (
        SELECT nullif(m.payload ->> 'guest_id', '') AS id
        UNION
        SELECT nullif(value, '')
        FROM jsonb_array_elements_text(COALESCE(m.payload -> 'guest_ids', '[]'::jsonb))
    ) linked
    LEFT JOIN cloudbeds_guests g ON g.scope = b.guest_scope AND g.record_id = linked.id
    WHERE linked.id IS NOT NULL
) guest_status ON true
ORDER BY c.match_basis, m.record_id;
