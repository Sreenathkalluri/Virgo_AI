"""PostgreSQL cache connections, transactions, and retention."""
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Full, LifoQueue
from threading import Lock

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from postgres_batch import COMMANDS, TransactionBatch
from postgres_errors import StorageConflict, StorageError
from postgres_lease import Lease
from postgres_statements import Statements


class PostgresStore:
    def __init__(self, connect, ttl, *, migration_connect=None):
        self.connect = connect
        self.migration_connect = migration_connect
        self.ttl_seconds = ttl
        self.idle = LifoQueue(maxsize=8)
        self.schema_lock = Lock()
        self.initialized = False
        self.event_schema = False

    @contextmanager
    def transaction(self):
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
            if connection is not None:
                if connection.closed or connection.broken:
                    connection.close()
                else:
                    try:
                        self.idle.put_nowait(connection)
                    except Full:
                        connection.close()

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
                        SELECT COALESCE(
                            has_table_privilege(relation, 'SELECT')
                            AND has_table_privilege(relation, 'INSERT')
                            AND has_table_privilege(relation, 'UPDATE')
                            AND has_table_privilege(relation, 'DELETE'), false)
                        FROM to_regclass('pms_records') AS records(relation)
                    """).fetchone()[0]
                    if None in (entries, items, history) or not self.event_schema or not records:
                        if self.migration_connect:
                            self._migrate_with_owner(cursor)
                        elif can_create:
                            self._apply_schema(cursor)
                        elif None in (entries, items, history) or not records:
                            raise StorageError("PMS cache setup requires a migration role for schema and record permissions")
                        self.event_schema = self._has_event_schema(cursor)
                self.initialized = True

    @staticmethod
    def _apply_schema(cursor):
        base = Path(__file__).parent
        for script in (base / "postgres_cache.sql", base / "migrations" / "011_pms_records.sql"):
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
                      "pms_sync_checkpoints", "pms_integration_pauses", "pms_ignored_events", "pms_records")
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

    def dashboard_versions(self, snapshots, values):
        self.ensure_schema()
        with self.transaction() as cursor:
            return cursor.execute("""
                SELECT e.name, i.value
                FROM pms_cache_entries e JOIN pms_cache_items i ON i.entry_id = e.id
                WHERE e.name = ANY(%s) AND i.field = '@revision' AND e.expires_at > statement_timestamp()
                UNION ALL
                SELECT name, md5(value) FROM pms_cache_entries
                WHERE name = ANY(%s) AND expires_at > statement_timestamp()
                ORDER BY 1
            """, (snapshots, values)).fetchall()
