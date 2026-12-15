"""Full and incremental PMS snapshot synchronization."""
from datetime import datetime, timedelta
import json
from math import ceil
from time import time
from uuid import uuid4

from pms_adapter_base import PMSAdapter
from pms_adapters import adapter_type, capabilities
from pms_cache_common import encode, supports_incremental, timestamp_older
import pms_cache_common
from pms_event_inbox import paused
from operational_settings import operational_settings
from pms_config import PMSError
from postgres_store import StorageError


class SnapshotSync:
    def mews_refresh_queue(self, prop):
        return self.key(prop, "reservations") + ":snapshot-refresh"

    def request_mews_refresh(self, prop, entity):
        """Coalesce reads requesting the same PMS snapshot across API processes."""
        if not capabilities(prop.provider).queued_snapshots or not self.background_reads:
            return False
        queue = self.mews_refresh_queue(prop)
        with self.store.batch() as batch:
            batch.put_queue_item(queue, {entity: time()}, only_if_absent=True)
            batch.expire(queue, 3600)
            batch.execute()
        return True

    def drain_mews_refreshes(self, prop):
        queue = self.mews_refresh_queue(prop)
        now = time()
        if self.http is not None and adapter_type(prop.provider).retry_after(self.http):
            return
        pending = self.store.queue_items_by_score(queue, "-inf", now, start=0, num=1)
        if not pending:
            return
        with self.store.lock(queue + ":drain", timeout=300, blocking=False):
            entity = pending[0]
            score = self.store.queue_score(queue, entity)
            if score is None or score > now:
                return
            status = self.metadata(prop, entity)
            if status["writing"]:
                self.store.put_queue_item(queue, {entity: now + 5}, only_if_present=True)
                return
            day = pms_cache_common.now().astimezone(prop.timezone).date()
            if not status["fresh"] or not self.current_coverage(prop, entity, status, day):
                failed = self.sync(prop, entities=(entity,))
                status = self.metadata(prop, entity)
                if failed or not status["available"] or not self.current_coverage(prop, entity, status, day):
                    delay = max(30, ceil(adapter_type(prop.provider).retry_after(self.http))) if self.http is not None else 30
                    self.store.put_queue_item(queue, {entity: time() + delay}, only_if_present=True)
                    return
            self.store.delete_fields(queue, entity)

    def sync_entity(self, prop, entity, *, force=False):
        spec = capabilities(prop.provider)
        if entity not in spec.resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        ttl = self.snapshot_ttl(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            previous = self.metadata(prop, entity)
            financial = entity in {"payments", "financial_transactions"}
            target = prop.history_start(entity).isoformat()
            local_day = pms_cache_common.now().astimezone(prop.timezone).date()
            if (not force and previous.get("reconciled_recently")
                    and self.current_coverage(prop, entity, previous, local_day)):
                return
            stage = key + ":staging:" + uuid4().hex
            started = pms_cache_common.now()
            try:
                adapter = self.adapter(prop)
                if self.background_reads or force:
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                with self.store.batch() as batch:
                    batch.set_fields(stage, "@staging", "1")
                    batch.expire(stage, ttl)
                    batch.execute()
                for page in adapter.fetch_initial_data(entity):
                    lock.renew(300)
                    if page:
                        with self.store.batch() as batch:
                            batch.lock_keys(stage)
                            if not batch.has_field(stage, "@staging"):
                                raise PMSError("staging_cache_lost")
                            batch.defer()
                            batch.set_fields(stage, mapping={row["id"]: encode(row) for row in page})
                            batch.expire(stage, ttl)
                            inserted, _ = batch.execute()
                            if spec.unique_snapshot_pages and inserted != len(page):
                                raise PMSError(spec.snapshot_error_overlap)
                meta = {"reconciled_at": started.isoformat(), "provider": prop.provider}
                if isinstance(adapter, PMSAdapter):
                    meta.update(adapter.snapshot_coverage(entity))
                if financial:
                    meta["coverage_from"] = target
                    local_day = started.astimezone(prop.timezone).date()
                    meta["coverage_until"] = (local_day + timedelta(days=1)).isoformat()
                    meta["coverage_as_of"] = started.isoformat()
                with self.store.batch() as batch:
                    batch.lock_keys(stage)
                    if not batch.has_field(stage, "@staging"):
                        raise PMSError("staging_cache_lost")
                    batch.defer()
                    batch.set_fields(stage, mapping={"@snapshot": encode(meta), "@revision": uuid4().hex})
                    batch.expire(stage, ttl)
                    batch.execute()
                lock.renew(300)
                with self.store.batch() as batch:
                    batch.lock_keys(key, lock.name, stage)
                    if batch.get(lock.name) != lock.token or not batch.has_field(stage, "@snapshot"):
                        raise PMSError("sync_lease_lost")
                    old_snapshot, revision, last_change, last_event = batch.get_fields(
                        key, ("@snapshot", "@revision", "@changed", "@event")
                    )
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
                    batch.statements.run("""
                        UPDATE pms_cache_items AS staged SET value = saved.payload::text
                        FROM pms_cache_entries AS entry, pms_records AS saved
                        WHERE entry.name = %s AND saved.scope = %s
                            AND staged.entry_id = entry.id AND staged.field = saved.record_id
                            AND staged.field NOT LIKE '@%%'
                            AND (staged.value::jsonb ->> 'updated_at')::timestamptz
                                < (saved.payload ->> 'updated_at')::timestamptz
                    """, (stage, key))
                    batch.statements.run("""
                        INSERT INTO pms_records (scope, record_id, payload)
                        SELECT %s, item.field, item.value::jsonb
                        FROM pms_cache_entries AS entry
                        JOIN pms_cache_items AS item ON item.entry_id = entry.id
                        WHERE entry.name = %s AND item.field NOT LIKE '@%%'
                        ON CONFLICT (scope, record_id) DO UPDATE
                        SET payload = EXCLUDED.payload, synced_at = now()
                        WHERE pms_records.payload IS DISTINCT FROM EXCLUDED.payload
                    """, (key, stage))
                    batch.statements.run("""
                        DELETE FROM pms_records AS saved WHERE saved.scope = %s AND NOT EXISTS (
                            SELECT 1 FROM pms_cache_entries AS entry
                            JOIN pms_cache_items AS item ON item.entry_id = entry.id
                            WHERE entry.name = %s AND item.field = saved.record_id
                        )
                    """, (key, stage))
                    if last_event:
                        batch.set_fields(stage, "@event", last_event)
                    comparable = {name: value for name, value in meta.items() if name != "reconciled_at"}
                    if old_snapshot and revision:
                        old_metadata = json.loads(old_snapshot)
                        old_metadata.pop("reconciled_at", None)
                        if old_metadata == comparable and batch.same_records(key, stage):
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
                    if self.store.event_schema_ready():
                        batch.statements.run("""
                            INSERT INTO pms_sync_checkpoints (scope, checkpoint, last_full_sync)
                            VALUES (%s, %s, %s) ON CONFLICT (scope) DO UPDATE
                            SET checkpoint = EXCLUDED.checkpoint, last_full_sync = EXCLUDED.last_full_sync,
                                updated_at = now()
                        """, (key, started, started))
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                if lock.owned():
                    error = str(exc) if isinstance(exc, PMSError) else "synchronization_failed"
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                raise PMSError("synchronization_failed") from None
            finally:
                self.store.delete(stage)

    def poll_entity(self, prop, entity):
        spec = capabilities(prop.provider)
        if entity not in spec.resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            meta = self.metadata(prop, entity)
            if not meta.get("can_poll"):
                return
            stop = pms_cache_common.now()
            checkpoint = meta.get("polled_through") or meta["reconciled_at"]
            # Overlap covers equal timestamps and short visibility delays.
            start = datetime.fromisoformat(checkpoint) - timedelta(seconds=operational_settings().PMS_RECONCILE_OVERLAP_SECONDS)
            try:
                adapter = self.adapter(prop)
                if self.background_reads:
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                # Validate all provider pages before publishing records and the checkpoint.
                rows = {}
                for page in adapter.fetch_incremental_updates(entity, start, stop):
                    lock.renew(300)
                    for row in page:
                        previous = rows.get(row["id"])
                        if previous and previous.get("updated_at") and (
                            not row.get("updated_at") or timestamp_older(row["updated_at"], previous["updated_at"])
                        ):
                            continue
                        rows[row["id"]] = row
                lock.renew(300)
                with self.store.batch() as batch:
                    batch.lock_keys(key, lock.name)
                    if not batch.has_field(key, "@snapshot") or batch.get(lock.name) != lock.token:
                        raise PMSError("poll_cache_lost")
                    if rows:
                        previous = batch.get_fields(key, rows)
                        changes = {}
                        outside_coverage = []
                        for row, value in zip(rows.values(), previous):
                            old_version = json.loads(value).get("updated_at") if value else None
                            if old_version and row.get("updated_at") and timestamp_older(row["updated_at"], old_version):
                                continue
                            if entity == "reservations" and spec.bounded_stays and (
                                row.get("end") and row["end"] < meta["coverage_from"]
                                or row.get("start") and row["start"] >= meta["coverage_until"]
                            ):
                                if value is not None:
                                    outside_coverage.append(row["id"])
                                continue
                            encoded = encode(row)
                            if encoded != value:
                                changes[row["id"]] = encoded
                        if changes:
                            batch.statements.run("""
                                INSERT INTO pms_records (scope, record_id, payload)
                                SELECT %s, record_id, payload
                                FROM unnest(%s::text[], %s::jsonb[]) AS incoming(record_id, payload)
                                ON CONFLICT (scope, record_id) DO UPDATE
                                SET payload = EXCLUDED.payload, synced_at = now()
                                WHERE pms_records.payload IS DISTINCT FROM EXCLUDED.payload
                            """, (key, list(changes), list(changes.values())))
                        if outside_coverage:
                            batch.statements.run("""
                                DELETE FROM pms_records WHERE scope = %s AND record_id = ANY(%s)
                            """, (key, outside_coverage))
                        if changes or outside_coverage:
                            batch.defer()
                            batch.set_fields(key, mapping={
                                "@revision": uuid4().hex, "@changed": pms_cache_common.now().isoformat(), **changes,
                            })
                            if outside_coverage:
                                batch.delete_fields(key, *outside_coverage)
                            batch.execute()
                    batch.defer()
                    batch.set_fields(key, "@polled_through", stop.isoformat())
                    if self.store.event_schema_ready():
                        batch.statements.run("""
                            INSERT INTO pms_sync_checkpoints (scope, checkpoint)
                            VALUES (%s, %s) ON CONFLICT (scope) DO UPDATE
                            SET checkpoint = EXCLUDED.checkpoint, updated_at = now()
                        """, (key, stop))
                    if meta["error"] in {"incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"}:
                        batch.delete(key + ":error")
                    batch.execute()
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                error = "provider_rate_limited" if str(exc) == "provider_rate_limited" else "incremental_poll_failed"
                if lock.owned():
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                raise PMSError(error) from None

    def sync(self, prop, *, force=False, entities=None):
        spec = capabilities(prop.provider)
        entities = spec.resources if entities is None else tuple(entities)
        if not force and paused(self, prop):
            return entities
        failed = []
        for index, entity in enumerate(entities):
            if self.http is not None and adapter_type(prop.provider).retry_after(self.http):
                return (*failed, *entities[index:])
            try:
                if not force and supports_incremental(prop, entity):
                    meta = self.metadata(prop, entity)
                    local_day = pms_cache_common.now().astimezone(prop.timezone).date()
                    if meta.get("can_poll") and self.current_coverage(prop, entity, meta, local_day):
                        try:
                            self.poll_entity(prop, entity)
                        except PMSError as exc:
                            # Retry a transient failure before rebuilding the snapshot.
                            if (not spec.incremental_until_expiry
                                    or meta["error"] != "incremental_poll_failed"
                                    or str(exc) != "incremental_poll_failed"):
                                raise
                        else:
                            continue
                self.sync_entity(prop, entity, force=force)
            except (PMSError, StorageError):
                failed.append(entity)
        return tuple(failed)
