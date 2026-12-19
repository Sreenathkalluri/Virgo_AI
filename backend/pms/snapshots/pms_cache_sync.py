"""Full and incremental PMS snapshot synchronization."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from itertools import chain
import json
import logging
from math import ceil
from time import monotonic, time
from uuid import uuid4

from pms.providers.pms_adapter_base import PMSAdapter, sync_metrics
from pms.providers.pms_adapters import adapter_type, capabilities
from pms.snapshots.pms_cache_common import encode, supports_incremental, timestamp_older
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.events.pms_event_inbox import pause, paused
from config.operational_settings import operational_settings
from pms.pms_config import PMSError
from pms.pms_resources import RESOURCES
from pms.pms_record_storage import record_statement, records_table
from pms.snapshots.pms_sync_journal import SnapshotJournal
from storage.postgres_store import StorageError


logger = logging.getLogger(__name__)
PERMANENT_PROVIDER_ERRORS = {"provider_http_400", "provider_http_401", "provider_http_403",
                             "provider_http_404", "provider_http_422", "mews_enterprise_token_required"}


def count_page(page):
    metrics = sync_metrics.get()
    if metrics is not None:
        metrics["pages"] += 1
        metrics["records"] += len(page)


@contextmanager
def measure_write(store):
    metrics = sync_metrics.get()
    started = monotonic()
    try:
        with store.batch() as batch:
            yield batch
    finally:
        if metrics is not None:
            metrics["database_write_seconds"] += monotonic() - started


class SnapshotSync:
    def persist_provider_cooldown(self, prop, error):
        if error == "provider_rate_limited" and self.http is not None:
            seconds = adapter_type(prop.provider).retry_after(self.http, prop)
            if seconds > 0 and self.store.event_schema_ready():
                pause(self, prop, error, seconds)

    def mews_refresh_queue(self, prop):
        return self.key(prop, "reservations") + ":snapshot-refresh"

    def request_mews_refresh(self, prop, entity):
        """Coalesce reads requesting the same PMS snapshot across API processes."""
        if not capabilities(prop.provider).queued_snapshots or not self.background_reads:
            return False
        self.enqueue_snapshot_refreshes(prop, (entity,))
        return True

    def enqueue_snapshot_refreshes(self, prop, entities, *, force=False):
        items = (f"force:{entity}" if force else entity for entity in entities)
        self.enqueue_snapshot_items(prop, items)

    def enqueue_snapshot_items(self, prop, items):
        queue = self.mews_refresh_queue(prop)
        self.store.ensure_schema()
        with self.store.transaction() as cursor:
            cursor.execute("""
                INSERT INTO pms_refresh_requests(queue_key, item)
                SELECT %s, item FROM unnest(%s::text[]) AS pending(item)
                ON CONFLICT DO NOTHING
            """, (queue, list(items)))

    def snapshot_request_time(self, queue, item):
        with self.store.transaction() as cursor:
            row = cursor.execute("""
                SELECT extract(epoch FROM available_at) FROM pms_refresh_requests WHERE queue_key = %s AND item = %s
            """, (queue, item)).fetchone()
        return row[0] if row else None

    def reschedule_snapshot_request(self, queue, item, when):
        with self.store.transaction() as cursor:
            cursor.execute("""
                UPDATE pms_refresh_requests SET available_at = to_timestamp(%s)
                WHERE queue_key = %s AND item = %s
            """, (when, queue, item))

    def finish_snapshot_request(self, queue, item):
        with self.store.transaction() as cursor:
            cursor.execute("DELETE FROM pms_refresh_requests WHERE queue_key = %s AND item = %s", (queue, item))

    def drain_mews_refreshes(self, prop):
        queue = self.mews_refresh_queue(prop)
        now = time()
        if self.http is not None and adapter_type(prop.provider).retry_after(self.http, prop):
            return
        self.store.ensure_schema()
        with self.store.transaction() as cursor:
            pending = cursor.execute("""
                SELECT item FROM pms_refresh_requests WHERE queue_key = %s AND available_at <= clock_timestamp()
                ORDER BY available_at, item LIMIT 1
            """, (queue,)).fetchone()
        if not pending:
            return
        with self.store.lock(queue + ":drain", timeout=300, blocking=False):
            item = pending[0]
            force = item.startswith("force:")
            entity = item.removeprefix("force:")
            with self.store.transaction() as cursor:
                due = cursor.execute("""
                    SELECT 1 FROM pms_refresh_requests
                    WHERE queue_key = %s AND item = %s AND available_at <= clock_timestamp()
                """, (queue, item)).fetchone()
            if not due:
                return
            if item.startswith("activity:"):
                activity_day = date.fromisoformat(item.removeprefix("activity:"))
                report = self.booking_activity(prop, activity_day, activity_day + timedelta(days=1), refresh=True)
                if report["status"].get("fresh") or report["status"].get("error") in PERMANENT_PROVIDER_ERRORS:
                    self.finish_snapshot_request(queue, item)
                else:
                    self.reschedule_snapshot_request(queue, item, time() + 60)
                return
            status = self.metadata(prop, entity)
            if status["writing"]:
                self.reschedule_snapshot_request(queue, item, now + 5)
                return
            day = pms_cache_common.now().astimezone(prop.timezone).date()
            if force or not status["fresh"] or not self.current_coverage(prop, entity, status, day):
                failed = self.sync(prop, entities=(entity,), force=force)
                status = self.metadata(prop, entity)
                if failed or not status["available"] or not self.current_coverage(prop, entity, status, day):
                    if status.get("error") in PERMANENT_PROVIDER_ERRORS:
                        self.finish_snapshot_request(queue, item)
                        return
                    delay = max(30, ceil(adapter_type(prop.provider).retry_after(self.http, prop))) if self.http is not None else 30
                    self.reschedule_snapshot_request(queue, item, time() + delay)
                    return
            self.finish_snapshot_request(queue, item)

    def sync_entity(self, prop, entity, *, force=False):
        spec = capabilities(prop.provider)
        if entity not in spec.resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        ttl = self.snapshot_idle_ttl
        table = records_table(prop.provider, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            previous = self.metadata(prop, entity)
            financial = entity in {"payments", "financial_transactions"}
            target = prop.history_start(entity).isoformat()
            local_day = pms_cache_common.now().astimezone(prop.timezone).date()
            if (not force and not self.full_snapshot_pending(key) and previous.get("reconciled_recently")
                    and self.current_coverage(prop, entity, previous, local_day)):
                return
            stage = key + ":staging:" + uuid4().hex
            started = pms_cache_common.now()
            adapter = None
            try:
                adapter = self.adapter(prop)
                if self.background_reads or force:
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                if isinstance(adapter, PMSAdapter):
                    adapter.snapshot_journal = SnapshotJournal(self.store, key, lock, started)
                    started = adapter.snapshot_journal.started_at
                with measure_write(self.store) as batch:
                    batch.set_fields(stage, "@staging", "1")
                    batch.expire(stage, ttl)
                    batch.execute()
                for page in adapter.fetch_initial_data(entity):
                    count_page(page)
                    lock.renew(300)
                    if page:
                        with measure_write(self.store) as batch:
                            batch.lock_keys(stage)
                            if not batch.has_field(stage, "@staging"):
                                raise PMSError("staging_cache_lost")
                            batch.defer()
                            batch.set_fields(stage, mapping={row["id"]: encode(row) for row in page},
                                             prefer_newer=RESOURCES[entity].financial)
                            batch.expire(stage, ttl)
                            inserted, _ = batch.execute()
                            if spec.unique_snapshot_pages and inserted != len(page):
                                raise PMSError(spec.snapshot_error_overlap)
                meta = {"reconciled_at": started.isoformat(), "provider": prop.provider}
                if RESOURCES[entity].financial:
                    meta["canonical_records"] = True
                if isinstance(adapter, PMSAdapter):
                    meta.update(adapter.snapshot_coverage(entity))
                if financial:
                    meta["coverage_from"] = target
                    local_day = started.astimezone(prop.timezone).date()
                    meta["coverage_until"] = (local_day + timedelta(days=1)).isoformat()
                    meta["coverage_as_of"] = started.isoformat()
                published_revision = uuid4().hex
                with measure_write(self.store) as batch:
                    batch.lock_keys(stage)
                    if not batch.has_field(stage, "@staging"):
                        raise PMSError("staging_cache_lost")
                    batch.defer()
                    batch.set_fields(stage, mapping={"@snapshot": encode(meta), "@revision": published_revision})
                    batch.expire(stage, ttl)
                    batch.execute()
                lock.renew(300)
                checkpoint_ready = self.store.event_schema_ready()
                with measure_write(self.store) as batch:
                    batch.lock_keys(key, lock.name, stage)
                    if batch.get(lock.name) != lock.token or not batch.has_field(stage, "@snapshot"):
                        raise PMSError("sync_lease_lost")
                    old_snapshot, revision, last_change, last_event = batch.get_fields(
                        key, ("@snapshot", "@revision", "@changed", "@event")
                    )
                    deadline = batch.statements.run(
                        "SELECT expires_at FROM pms_cache_entries WHERE name = %s", (key,),
                    ).fetchone() if old_snapshot else None
                    batch.statements.run("""
                        UPDATE pms_cache_items AS staged SET value = previous.value
                        FROM pms_cache_entries stage_entry, pms_cache_entries live_entry
                        JOIN pms_cache_items previous ON previous.entry_id = live_entry.id
                        WHERE stage_entry.name = %s AND live_entry.name = %s
                            AND staged.entry_id = stage_entry.id AND staged.field = previous.field
                            AND staged.field NOT LIKE '@%%'
                            AND (staged.value::jsonb ->> 'updated_at')::timestamptz
                                < (previous.value::jsonb ->> 'updated_at')::timestamptz
                    """, (stage, key))
                    batch.statements.run(record_statement(table, """
                        UPDATE pms_cache_items AS staged SET value =
                            CASE WHEN saved.source_payload IS NULL THEN saved.payload
                                 ELSE saved.payload || jsonb_build_object('_source', saved.source_payload) END::text
                        FROM pms_cache_entries AS entry, {records} AS saved
                        WHERE entry.name = %s AND saved.scope = %s
                            AND staged.entry_id = entry.id AND staged.field = saved.record_id
                            AND staged.field NOT LIKE '@%%'
                            AND (staged.value::jsonb ->> 'updated_at')::timestamptz
                                < (saved.payload ->> 'updated_at')::timestamptz
                    """), (stage, key))
                    batch.statements.run(record_statement(table, """
                        INSERT INTO {records} AS saved (scope, record_id, payload, source_payload)
                        SELECT %s, item.field, item.value::jsonb - '_source', item.value::jsonb -> '_source'
                        FROM pms_cache_entries AS entry
                        JOIN pms_cache_items AS item ON item.entry_id = entry.id
                        WHERE entry.name = %s AND item.field NOT LIKE '@%%'
                        ON CONFLICT (scope, record_id) DO UPDATE
                        SET payload = EXCLUDED.payload,
                            source_payload = COALESCE(EXCLUDED.source_payload,
                                CASE WHEN saved.payload = EXCLUDED.payload THEN saved.source_payload END),
                            synced_at = now()
                        WHERE saved.payload IS DISTINCT FROM EXCLUDED.payload
                            OR (EXCLUDED.source_payload IS NOT NULL
                                AND saved.source_payload IS DISTINCT FROM EXCLUDED.source_payload)
                    """), (key, stage))
                    if RESOURCES[entity].financial:
                        batch.statements.run("""
                            UPDATE pms_cache_items AS item SET value = (item.value::jsonb - '_source')::text
                            FROM pms_cache_entries AS entry
                            WHERE entry.name = %s AND item.entry_id = entry.id
                                AND CASE WHEN left(item.field, 1) <> '@'
                                    THEN item.value::jsonb ? '_source' ELSE false END
                        """, (stage,))
                    batch.statements.run(record_statement(table, """
                        DELETE FROM {records} AS saved WHERE saved.scope = %s AND NOT EXISTS (
                            SELECT 1 FROM pms_cache_entries AS entry
                            JOIN pms_cache_items AS item ON item.entry_id = entry.id
                            WHERE entry.name = %s AND item.field = saved.record_id
                        )
                    """), (key, stage))
                    if last_event:
                        batch.set_fields(stage, "@event", last_event)
                    comparable = {name: value for name, value in meta.items() if name != "reconciled_at"}
                    if old_snapshot and revision:
                        old_metadata = json.loads(old_snapshot)
                        old_metadata.pop("reconciled_at", None)
                        if old_metadata == comparable and batch.same_records(key, stage):
                            published_revision = revision
                            batch.set_fields(stage, "@revision", revision)
                            if last_change:
                                batch.set_fields(stage, "@changed", last_change)
                        else:
                            batch.set_fields(stage, "@changed", pms_cache_common.now().isoformat())
                    else:
                        batch.set_fields(stage, "@changed", pms_cache_common.now().isoformat())
                    batch.defer()
                    batch.delete_fields(stage, "@staging")
                    batch.rename(stage, key)
                    batch.delete(key + ":error")
                    batch.execute()
                    if deadline:
                        # Preserve the last read's idle deadline across provider refreshes.
                        batch.statements.run("""
                            UPDATE pms_cache_entries SET expires_at = %s
                            WHERE name = %s AND %s > clock_timestamp()
                        """, (deadline[0], key, deadline[0]))
                    if checkpoint_ready:
                        batch.statements.run("""
                            INSERT INTO pms_sync_checkpoints (scope, checkpoint, last_full_sync, snapshot_metadata)
                            VALUES (%s, %s, %s, %s::jsonb) ON CONFLICT (scope) DO UPDATE
                            SET checkpoint = EXCLUDED.checkpoint, last_full_sync = EXCLUDED.last_full_sync,
                                snapshot_metadata = EXCLUDED.snapshot_metadata, updated_at = now()
                        """, (key, started, started, encode(meta)))
                    batch.statements.run("DELETE FROM pms_sync_pages WHERE scope = %s", (key,))
                metrics = sync_metrics.get()
                if metrics is not None:
                    metrics.update(mode="full", checkpoint=started.isoformat(), snapshot_revision=published_revision)
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                if lock.owned():
                    error = str(exc) if isinstance(exc, PMSError) else "synchronization_failed"
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                    self.persist_provider_cooldown(prop, error)
                    if isinstance(adapter, PMSAdapter) and adapter.snapshot_journal and error in {
                        "invalid_mews_cursor", "provider_http_400", "invalid_cloudbeds_accounting_cursor",
                        "cloudbeds_overlapping_pages", "cloudbeds_pagination_total_changed",
                        "repeated_cloudbeds_page", "pagination_limit",
                    }:
                        with self.store.batch() as batch:
                            adapter.snapshot_journal.check_writer(batch)
                            batch.statements.run("DELETE FROM pms_sync_pages WHERE scope = %s", (key,))
                raise PMSError("synchronization_failed") from None
            finally:
                if isinstance(adapter, PMSAdapter):
                    adapter.snapshot_journal = None
                self.store.delete(stage)

    def poll_entity(self, prop, entity, *, expected_checkpoint=None):
        spec = capabilities(prop.provider)
        if entity not in spec.resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        table = records_table(prop.provider, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            meta = self.metadata(prop, entity)
            if not meta.get("can_poll"):
                return
            checkpoint = meta.get("polled_through") or meta["reconciled_at"]
            if expected_checkpoint is not None and checkpoint != expected_checkpoint:
                # A writer advanced the snapshot while this request waited for its lease.
                return
            stop = pms_cache_common.now()
            local_day = stop.astimezone(prop.timezone).date()
            rollover = self.financial_rollover_due(prop, entity, meta, local_day)
            # Overlap covers equal timestamps and short visibility delays.
            start = datetime.fromisoformat(checkpoint).astimezone(timezone.utc) - timedelta(
                seconds=operational_settings().PMS_RECONCILE_OVERLAP_SECONDS,
            )
            try:
                adapter = self.adapter(prop)
                if self.background_reads:
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                # Validate all provider pages before publishing records and the checkpoint.
                rows = {}
                pages = adapter.fetch_incremental_updates(entity, start, stop)
                if rollover:
                    pages = chain(pages, adapter.fetch_financial_rollover(
                        entity, date.fromisoformat(meta["coverage_until"]), stop,
                    ))
                for page in pages:
                    count_page(page)
                    lock.renew(300)
                    for row in page:
                        previous = rows.get(row["id"])
                        if previous and previous.get("updated_at") and (
                            not row.get("updated_at") or timestamp_older(row["updated_at"], previous["updated_at"])
                        ):
                            continue
                        rows[row["id"]] = row
                lock.renew(300)
                checkpoint_ready = self.store.event_schema_ready()
                with measure_write(self.store) as batch:
                    batch.lock_keys(key, lock.name)
                    snapshot, published_revision = batch.get_fields(key, ("@snapshot", "@revision"))
                    if not snapshot or batch.get(lock.name) != lock.token:
                        raise PMSError("poll_cache_lost")
                    if rows:
                        previous = batch.get_fields(key, rows)
                        changes = {}
                        durable_changes = {}
                        outside_coverage = []
                        for row, value in zip(rows.values(), previous):
                            old_record = json.loads(value) if value else None
                            old_version = old_record.get("updated_at") if old_record else None
                            if old_version and row.get("updated_at") and timestamp_older(row["updated_at"], old_version):
                                continue
                            if entity == "reservations" and spec.bounded_stays and (
                                row.get("end") and row["end"] < meta["coverage_from"]
                                or row.get("start") and row["start"] >= meta["coverage_until"]
                            ):
                                if value is not None:
                                    outside_coverage.append(row["id"])
                                continue
                            normalized = {field: value for field, value in row.items() if field != "_source"}
                            if normalized != old_record:
                                changes[row["id"]] = encode(normalized)
                            if row["id"] in changes or "_source" in row:
                                durable_changes[row["id"]] = encode(row)
                        if durable_changes:
                            batch.statements.run(record_statement(table, """
                                INSERT INTO {records} AS saved (scope, record_id, payload, source_payload)
                                SELECT %s, record_id, payload - '_source', payload -> '_source'
                                FROM unnest(%s::text[], %s::jsonb[]) AS incoming(record_id, payload)
                                ON CONFLICT (scope, record_id) DO UPDATE
                                SET payload = EXCLUDED.payload,
                                    source_payload = COALESCE(EXCLUDED.source_payload,
                                        CASE WHEN saved.payload = EXCLUDED.payload THEN saved.source_payload END),
                                    synced_at = now()
                                WHERE saved.payload IS DISTINCT FROM EXCLUDED.payload
                                    OR (EXCLUDED.source_payload IS NOT NULL
                                        AND saved.source_payload IS DISTINCT FROM EXCLUDED.source_payload)
                            """), (key, list(durable_changes), list(durable_changes.values())))
                        if outside_coverage:
                            batch.statements.run(record_statement(table, """
                                DELETE FROM {records} WHERE scope = %s AND record_id = ANY(%s)
                            """), (key, outside_coverage))
                        if changes or outside_coverage:
                            published_revision = uuid4().hex
                            batch.defer()
                            batch.set_fields(key, mapping={
                                "@revision": published_revision, "@changed": pms_cache_common.now().isoformat(), **changes,
                            })
                            if outside_coverage:
                                batch.delete_fields(key, *outside_coverage)
                            batch.execute()
                    batch.defer()
                    snapshot_meta = json.loads(snapshot)
                    recovered = snapshot_meta.pop("recovered_from_postgres", False)
                    if rollover:
                        snapshot_meta.update(coverage_until=(local_day + timedelta(days=1)).isoformat(),
                                             coverage_as_of=stop.isoformat())
                    if rollover or recovered:
                        published_revision = uuid4().hex
                        batch.set_fields(key, mapping={"@snapshot": encode(snapshot_meta),
                                                       "@revision": published_revision, "@changed": stop.isoformat()})
                    batch.set_fields(key, "@polled_through", stop.isoformat())
                    if checkpoint_ready:
                        batch.statements.run("""
                            INSERT INTO pms_sync_checkpoints (scope, checkpoint, snapshot_metadata)
                            VALUES (%s, %s, %s::jsonb) ON CONFLICT (scope) DO UPDATE
                            SET checkpoint = EXCLUDED.checkpoint, snapshot_metadata = EXCLUDED.snapshot_metadata,
                                updated_at = now()
                        """, (key, stop, encode(snapshot_meta)))
                    if meta["error"] in {"incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"}:
                        batch.delete(key + ":error")
                    batch.execute()
                metrics = sync_metrics.get()
                if metrics is not None:
                    metrics.update(mode="incremental", checkpoint=stop.isoformat(), snapshot_revision=published_revision)
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                error = "provider_rate_limited" if str(exc) == "provider_rate_limited" else "incremental_poll_failed"
                if lock.owned():
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                    self.persist_provider_cooldown(prop, error)
                raise PMSError(error) from None

    @staticmethod
    def financial_rollover_due(prop, entity, meta, local_day):
        return (entity in adapter_type(prop.provider).financial_rollover_resources
                and meta.get("coverage_from") == prop.history_start(entity).isoformat()
                and prop.history_start(entity).isoformat() < meta.get("coverage_until", "") <= local_day.isoformat())

    def full_snapshot_pending(self, key):
        with self.store.transaction() as cursor:
            return cursor.execute("""
                SELECT EXISTS (SELECT 1 FROM pms_sync_pages WHERE scope = %s AND page_key = '@run')
            """, (key,)).fetchone()[0]

    def sync(self, prop, *, force=False, entities=None):
        spec = capabilities(prop.provider)
        entities = spec.resources if entities is None else tuple(entities)
        if paused(self, prop, reason="provider_rate_limited" if force else None):
            return entities
        failed = []
        for index, entity in enumerate(entities):
            if self.http is not None and adapter_type(prop.provider).retry_after(self.http, prop):
                return (*failed, *entities[index:])
            metrics = dict(property_id=prop.id, provider=prop.provider, dataset=entity,
                           requests=0, retries=0, rate_limited=0, pages=0, records=0, provider_seconds=0.0,
                           database_write_seconds=0.0)
            token = sync_metrics.set(metrics)
            started = monotonic()
            logger.info("PMS reconciliation started property=%s provider=%s dataset=%s", prop.id, prop.provider, entity)
            try:
                if not force and supports_incremental(prop, entity) and not self.full_snapshot_pending(self.key(prop, entity)):
                    meta = self.metadata(prop, entity)
                    local_day = pms_cache_common.now().astimezone(prop.timezone).date()
                    if meta.get("can_poll") and (self.current_coverage(prop, entity, meta, local_day)
                                                 or self.financial_rollover_due(prop, entity, meta, local_day)):
                        try:
                            self.poll_entity(
                                prop, entity, expected_checkpoint=meta.get("polled_through") or meta["reconciled_at"],
                            )
                        except PMSError as exc:
                            # Retry a transient failure before rebuilding the snapshot.
                            if (not spec.incremental_until_expiry
                                    or meta["error"] != "incremental_poll_failed"
                                    or str(exc) != "incremental_poll_failed"):
                                raise
                        else:
                            continue
                self.sync_entity(prop, entity, force=force)
            except (PMSError, StorageError) as exc:
                metrics["error_type"] = type(exc).__name__
                failed.append(entity)
            finally:
                metrics["total_ms"] = round((monotonic() - started) * 1000, 2)
                metrics["provider_ms"] = round(metrics.pop("provider_seconds") * 1000, 2)
                metrics["database_write_ms"] = round(metrics.pop("database_write_seconds") * 1000, 2)
                sync_metrics.reset(token)
                logger.info("PMS reconciliation finished %s", json.dumps(metrics))
        return tuple(failed)
