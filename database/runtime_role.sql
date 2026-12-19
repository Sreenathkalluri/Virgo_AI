-- Run as the schema owner in each database used by Virgo.
-- Set a password on virgo_runtime separately using psql's \password command.
BEGIN;
SET LOCAL search_path TO public;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'virgo_runtime') THEN
        CREATE ROLE virgo_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'virgo_runtime'
               AND (NOT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                        OR rolreplication OR rolbypassrls)) THEN
        RAISE EXCEPTION 'virgo_runtime must be an unprivileged login';
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO virgo_runtime;

DO $$
DECLARE
    relation TEXT;
BEGIN
    IF to_regclass('public.app_users') IS NOT NULL THEN
        GRANT SELECT ON public.app_users, public.approved_emails TO virgo_runtime;
        GRANT INSERT (email, password_hash), UPDATE (display_name, default_property_id, password_hash)
            ON public.app_users TO virgo_runtime;
        GRANT USAGE ON SEQUENCE public.app_users_id_seq TO virgo_runtime;
    END IF;

    FOREACH relation IN ARRAY ARRAY[
        'app_sessions', 'chat_history_conversations', 'chat_exchanges',
        'pms_cache_entries', 'pms_cache_items', 'pms_daily_metrics', 'pms_events', 'pms_sync_checkpoints',
        'pms_integration_pauses', 'pms_ignored_events', 'pms_records',
        'mews_payments', 'mews_bills', 'mews_order_items', 'cloudbeds_payments', 'cloudbeds_financial_transactions',
        'mews_reservations', 'mews_guests', 'mews_rooms', 'mews_services',
        'cloudbeds_reservations', 'cloudbeds_guests', 'cloudbeds_rooms', 'cloudbeds_services',
        'mews_availability_days', 'pms_sync_pages', 'pms_refresh_requests',
        'hotel_knowledge_corpora', 'hotel_knowledge_chunks'
    ] LOOP
        IF to_regclass('public.' || relation) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO virgo_runtime', relation);
        END IF;
    END LOOP;
END
$$;

COMMIT;
