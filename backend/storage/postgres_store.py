"""PostgreSQL cache connections, transactions, and retention."""
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Full, LifoQueue
from threading import BoundedSemaphore, Lock

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from storage.postgres_batch import COMMANDS, TransactionBatch
from storage.postgres_errors import StorageConflict, StorageError
from storage.postgres_lease import Lease
from storage.postgres_statements import Statements
from pms.pms_record_storage import RECORD_TABLES, record_statement


class PostgresStore:
    def __init__(self, connect, ttl, *, migration_connect=None, pool_size=8, pool_timeout=5):
        self.connect = connect
        self.migration_connect = migration_connect
        self.ttl_seconds = ttl
        self.idle = LifoQueue(maxsize=pool_size)
        self.capacity = BoundedSemaphore(pool_size)
        self.pool_timeout = pool_timeout
        self.schema_lock = Lock()
        self.initialized = False
        self.event_schema = False

    @contextmanager
    def transaction(self):
        if not self.capacity.acquire(timeout=self.pool_timeout):
            raise StorageError("PMS database connection pool exhausted")
        connection = None
        try:
            try:
                connection = self.idle.get_nowait()
            except Empty:
                connection = self.connect()
            with connection.transaction(), connection.cursor(row_factory=tuple_row) as cursor:
                yield cursor
        except (psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected) as exc:
            raise StorageConflict() from exc
        except psycopg.Error as exc:
            raise StorageError() from exc
        finally:
            try:
                if connection is not None:
                    if connection.closed or connection.broken:
                        connection.close()
                    else:
                        try:
                            self.idle.put_nowait(connection)
                        except Full:
                            connection.close()
            finally:
                self.capacity.release()

    def ensure_schema(self):
        if self.initialized:
            return
        with self.schema_lock:
            if not self.initialized:
                with self.transaction() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(67513914680342)")
                    entries, items, history, can_create = cursor.execute("""
                        SELECT to_regclass('pms_cache_entries'), to_regclass('pms_cache_items'),
                               to_regclass('pms_daily_metrics'),
                               has_schema_privilege(current_schema(), 'CREATE')
                    """).fetchone()
                    self.event_schema = self._has_event_schema(cursor)
                    records = cursor.execute("""
                        SELECT COALESCE(bool_and(
                            relation IS NOT NULL
                            AND has_table_privilege(relation, 'SELECT')
                            AND has_table_privilege(relation, 'INSERT')
                            AND has_table_privilege(relation, 'UPDATE')
                            AND has_table_privilege(relation, 'DELETE')
                            AND (name = ANY(%s) OR COALESCE(obj_description(relation, 'pg_class') IN (
                                'Canonical financial storage migrated by Virgo 014',
                                'Virgo operational storage migrated by 015'
                            ), false))), false)
                        FROM (SELECT name, to_regclass(name) AS relation FROM unnest(%s::text[]) AS names(name)) AS records
                    """, (["pms_records", "pms_sync_pages", "pms_refresh_requests", "mews_availability_days"],
                          ["pms_records", "pms_sync_pages", "pms_refresh_requests", "mews_availability_days",
                           *RECORD_TABLES.values()])).fetchone()[0]
                    storage_metadata = cursor.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('pms_sync_checkpoints')
                                AND attname = 'snapshot_metadata' AND NOT attisdropped
                        ) AND EXISTS (
                            SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('pms_records')
                                AND attname = 'source_payload' AND NOT attisdropped
                        )
                    """).fetchone()[0]
                    if None in (entries, items, history) or not self.event_schema or not records or not storage_metadata:
                        if self.migration_connect:
                            self._migrate_with_owner(cursor)
                        elif can_create:
                            self._apply_schema(cursor)
                        elif None in (entries, items, history) or not records or not storage_metadata:
                            raise StorageError("PMS cache setup requires a migration role for schema and record permissions")
                        self.event_schema = self._has_event_schema(cursor)
                self.initialized = True

    @staticmethod
    def _apply_schema(cursor):
        base = Path(__file__).resolve().parents[1]
        for script in (base / "postgres_cache.sql", base / "migrations" / "011_pms_records.sql",
                       base / "migrations" / "012_pms_snapshot_metadata.sql",
                       base / "migrations" / "013_pms_financial_source_payload.sql",
                       base / "migrations" / "014_dedicated_financial_tables.sql",
                       base / "migrations" / "015_durable_pms_sync.sql"):
            cursor.execute(script.read_text(encoding="utf-8"))

    def _migrate_with_owner(self, runtime):
        target_query = """SELECT current_database(), current_schema(),
                                 inet_server_addr(), inet_server_port()"""
        target = runtime.execute(target_query).fetchone()
        role = runtime.execute("SELECT current_user").fetchone()[0]
        # The runtime transaction holds the cross-process migration lock until
        # the owner transaction has committed and permissions have been checked.
        with self.migration_connect() as connection, connection.cursor(row_factory=tuple_row) as owner:
            if owner.execute(target_query).fetchone() != target:
                raise StorageError("PMS migration connection must target the runtime database and schema")
            owner.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(target[1])))
            self._apply_schema(owner)
            tables = ("pms_cache_entries", "pms_cache_items", "pms_daily_metrics", "pms_events",
                      "pms_sync_checkpoints", "pms_integration_pauses", "pms_ignored_events", "pms_records",
                      "pms_sync_pages", "pms_refresh_requests", "mews_availability_days", *RECORD_TABLES.values())
            owner.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                sql.SQL(", ").join(sql.Identifier(target[1], table) for table in tables), sql.Identifier(role),
            ))

    @staticmethod
    def _has_event_schema(cursor):
        return cursor.execute("""
            SELECT to_regclass('pms_events_terminal_idx') IS NOT NULL AND COALESCE(bool_and(
                relation IS NOT NULL
                AND has_table_privilege(relation, 'SELECT')
                AND has_table_privilege(relation, 'INSERT')
                AND has_table_privilege(relation, 'UPDATE')
                AND has_table_privilege(relation, 'DELETE')
            ), false)
            FROM unnest(ARRAY[to_regclass('pms_events'), to_regclass('pms_sync_checkpoints'),
                              to_regclass('pms_integration_pauses'), to_regclass('pms_ignored_events')]) AS tables(relation)
        """).fetchone()[0]

    def event_schema_ready(self):
        self.ensure_schema()
        if not self.event_schema:
            with self.transaction() as cursor:
                self.event_schema = self._has_event_schema(cursor)
        return self.event_schema

    def initialize_event_schema(self):
        if not self.event_schema_ready():
            raise StorageError("PMS webhook schema unavailable; configure PMS_MIGRATION_DATABASE_URL")

    @contextmanager
    def batch(self):
        self.ensure_schema()
        with self.transaction() as cursor:
            yield TransactionBatch(Statements(cursor, self.ttl_seconds))

    def __getattr__(self, name):
        if name not in COMMANDS:
            raise AttributeError(name)

        def call(*args, **kwargs):
            with self.batch() as batch:
                getattr(batch, name)(*args, **kwargs)
                return batch.execute()[0]

        return call

    def lock(self, name, *, timeout, blocking=True, blocking_timeout=None):
        return Lease(self, name, timeout, blocking, blocking_timeout)

    def purge_expired(self, limit=100):
        self.ensure_schema()
        with self.transaction() as cursor:
            cursor.execute("""
                WITH expired AS (
                    SELECT id FROM pms_cache_entries WHERE expires_at <= now()
                    ORDER BY expires_at LIMIT %s FOR UPDATE SKIP LOCKED
                )
                DELETE FROM pms_cache_entries WHERE id IN (SELECT id FROM expired)
            """, (limit,))
            removed = cursor.rowcount
            if cursor.execute("SELECT to_regclass('hotel_knowledge_corpora')").fetchone()[0]:
                cursor.execute("""
                    WITH expired AS (
                        SELECT scope FROM hotel_knowledge_corpora WHERE expires_at <= now()
                        ORDER BY expires_at LIMIT %s FOR UPDATE SKIP LOCKED
                    )
                    DELETE FROM hotel_knowledge_corpora WHERE scope IN (SELECT scope FROM expired)
                """, (limit,))
                removed += cursor.rowcount
            return removed

    def snapshot_metadata(self, key, summary_day):
        if self.event_schema_ready():
            pending_query = """SELECT count(*) FROM pms_events
                               WHERE scope = %s AND status IN ('pending', 'retry', 'processing')"""
            pending_key = key
        else:
            pending_query = """SELECT count(*) FROM entries e JOIN pms_cache_items i ON i.entry_id = e.id
                               WHERE e.name = %s"""
            pending_key = key + ":pending"
        names = (key, key + ":error", key + ":writer", pending_key,
                 f"{key}:daily:{summary_day}" if summary_day is not None else None)
        with self.batch() as batch:
            return batch.statements.run(f"""
                WITH entries AS (
                    SELECT * FROM pms_cache_entries
                    WHERE name = ANY(%s) AND expires_at > statement_timestamp()
                )
                SELECT COALESCE((
                    SELECT jsonb_object_agg(i.field, i.value)
                    FROM entries e JOIN pms_cache_items i ON i.entry_id = e.id
                    WHERE e.name = %s AND i.field IN ('@snapshot', '@event', '@polled_through', '@revision')
                ), '{{}}'::jsonb),
                (SELECT value FROM entries WHERE name = %s),
                EXISTS (SELECT 1 FROM entries WHERE name = %s),
                ({pending_query}),
                COALESCE((SELECT round(extract(epoch FROM expires_at - statement_timestamp()))::int
                          FROM entries WHERE name = %s), -2),
                (SELECT value FROM entries WHERE name = %s)
            """, (list(names), *names[:4], key, names[4])).fetchone()

    def dashboard_versions(self, snapshots, values, archive_scope, day):
        self.ensure_schema()
        with self.transaction() as cursor:
            return cursor.execute("""
                SELECT e.name, i.value
                FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
                WHERE e.name = ANY(%s) AND i.field = '@revision' AND e.expires_at > statement_timestamp()
                UNION ALL
                SELECT name, md5(value) FROM pms_cache_entries
                WHERE name = ANY(%s) AND expires_at > statement_timestamp()
                UNION ALL
                SELECT 'archive:' || metric, md5(payload::text || captured_at::text)
                FROM pms_daily_metrics WHERE property_scope = %s AND report_date = %s
                ORDER BY 1
            """, (snapshots, values, archive_scope, day)).fetchall()

    def snapshot_refresh_statuses(self, keys):
        if not self.event_schema_ready():
            return {key: self.snapshot_metadata(key, None) for key in keys}
        with self.batch() as batch:
            rows = batch.statements.run("""
                SELECT scope.key, COALESCE(fields.value, '{}'::jsonb), error.value,
                    writer.id IS NOT NULL,
                    (SELECT count(*) FROM pms_events
                     WHERE pms_events.scope = scope.key AND status IN ('pending', 'retry', 'processing')),
                    COALESCE(round(extract(epoch FROM entry.expires_at - statement_timestamp()))::int, -2),
                    NULL AS summary
                FROM unnest(%s::text[]) AS scope(key)
                LEFT JOIN pms_cache_entries entry ON entry.name = scope.key
                    AND entry.expires_at > statement_timestamp()
                LEFT JOIN pms_cache_entries error ON error.name = scope.key || ':error'
                    AND error.expires_at > statement_timestamp()
                LEFT JOIN pms_cache_entries writer ON writer.name = scope.key || ':writer'
                    AND writer.expires_at > statement_timestamp()
                LEFT JOIN LATERAL (
                    SELECT jsonb_object_agg(field, value) AS value
                    FROM pms_cache_items
                    WHERE entry_id = entry.id AND field IN ('@snapshot', '@polled_through', '@revision')
                ) fields ON true
            """, (list(keys),)).fetchall()
        return {key: values for key, *values in rows}

    def financial_day_records(self, key, revision, day, *, table=None):
        """Read one reporting day from the same published snapshot revision."""
        with self.batch() as batch:
            if table is not None:
                records = """
                    SELECT payload FROM {records} WHERE scope = s.name AND payload ->> 'day' = %s
                    UNION ALL
                    SELECT payload FROM {records} WHERE scope = s.name AND payload ->> 'day' IS NULL
                """
            else:
                records = """
                    SELECT i.value::jsonb AS payload
                    FROM pms_cache_items i
                    WHERE i.entry_id = s.id AND left(i.field, 1) <> '@'
                        AND CASE WHEN left(i.field, 1) <> '@' THEN
                            (i.value::jsonb ->> 'day' = %s OR i.value::jsonb ->> 'day' IS NULL)
                        ELSE false END
                """
            query = """
                WITH snapshot AS (
                    SELECT e.id, e.name FROM pms_cache_entries e
                    JOIN pms_cache_items r ON r.entry_id = e.id AND r.field = '@revision'
                    WHERE e.name = %s AND e.expires_at > statement_timestamp() AND r.value = %s
                )
                SELECT items.payload
                FROM snapshot s
                LEFT JOIN LATERAL (""" + records + """) items ON true
            """
            rows = batch.statements.run(
                record_statement(table, query) if table is not None else query, (key, revision, day),
            ).fetchall()
        if not rows:
            return None
        return [row[0] for row in rows if row[0] is not None]
