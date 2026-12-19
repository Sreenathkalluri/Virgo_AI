"""Webhook queues and point updates to cached PMS records."""
import hashlib
import json
import logging
from collections import defaultdict
from uuid import uuid4

from pms.providers.pms_adapter_base import PMSAdapter
import pms.events.pms_event_inbox as pms_event_inbox
from pms.snapshots.pms_cache_common import encode, timestamp_older
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.pms_record_storage import record_statement, records_table
from pms.pms_config import PMSError
from pms.providers.pms_adapters import capabilities
from pms.events.pms_webhook import WebhookChange
from storage.postgres_store import StorageConflict, StorageError

logger = logging.getLogger(__name__)


class EventUpdates:
    def update(self, prop, entity, record_id, event_id=None, *, event=False, adapter=None, delivery_ids=(), claim_token=None, deletion_hint=False):
        key = self.key(prop, entity)
        point = key + ":record:" + record_id
        deliveries = {*delivery_ids, event_id} - {None}
        dedup = [key + ":event:" + hashlib.sha256(delivery.encode()).hexdigest() for delivery in sorted(deliveries)]
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            if claim_token and not pms_event_inbox.owns_claim(self.store, key, claim_token, sorted(deliveries)):
                raise PMSError("event_claim_lost")
            if not claim_token and dedup and all(self.store.exists(delivery) for delivery in dedup):
                return
            try:
                adapter = adapter if adapter is not None else self.adapter(prop)
                adapter.validate_connection()
                row = adapter.fetch_record(entity, record_id)
                if claim_token and row is None and not deletion_hint:
                    raise PMSError("provider_record_not_visible")
            except (PMSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                rate_limited = str(exc) == "provider_rate_limited"
                if event and lock.owned():
                    error = "provider_rate_limited" if rate_limited else "event_refresh_failed"
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                if event and isinstance(exc, PMSError):
                    raise
                raise PMSError("record_refresh_failed") from None
            lock.renew(300)
            try:
                with self.store.batch() as batch:
                    batch.lock_keys(key, lock.name)
                    if batch.get(lock.name) != lock.token:
                        raise PMSError("update_lease_lost")
                    snapshot = batch.get_field(key, "@snapshot")
                    previous_snapshot_row = batch.get_field(key, record_id)
                    table = records_table(prop.provider, entity)
                    persisted = batch.statements.run(record_statement(table, """
                        SELECT payload::text FROM {records} WHERE scope = %s AND record_id = %s
                    """), (key, record_id)).fetchone()
                    previous = persisted[0] if persisted else previous_snapshot_row or batch.get(point)
                    previous_version = json.loads(previous).get("updated_at") if previous else None
                    if previous and row and "housekeeping" in row:
                        row = {**json.loads(previous), "housekeeping": row["housekeeping"]}
                    version = row.get("updated_at") if row else None
                    if version and previous_version and timestamp_older(version, previous_version):
                        raise PMSError("provider_record_version_regressed")
                    source = row.get("_source") if row else None
                    if source is not None:
                        row = {field: value for field, value in row.items() if field != "_source"}
                    encoded = encode(row) if row else None
                    if encoded is not None:
                        batch.statements.run(record_statement(table, """
                            INSERT INTO {records} AS saved (scope, record_id, payload, source_payload)
                            VALUES (%s, %s, %s::jsonb, %s::jsonb)
                            ON CONFLICT (scope, record_id) DO UPDATE
                            SET payload = EXCLUDED.payload,
                                source_payload = COALESCE(EXCLUDED.source_payload,
                                    CASE WHEN saved.payload = EXCLUDED.payload THEN saved.source_payload END),
                                synced_at = now()
                            WHERE saved.payload IS DISTINCT FROM EXCLUDED.payload
                                OR (EXCLUDED.source_payload IS NOT NULL
                                    AND saved.source_payload IS DISTINCT FROM EXCLUDED.source_payload)
                        """), (key, record_id, encoded, encode(source) if source is not None else None))
                    else:
                        batch.statements.run(record_statement(table, """
                            DELETE FROM {records} WHERE scope = %s AND record_id = %s
                        """), (key, record_id))
                    batch.defer()
                    if snapshot and encoded != previous_snapshot_row:
                        fields = {"@revision": uuid4().hex, "@changed": pms_cache_common.now().isoformat()}
                        if event:
                            fields["@event"] = fields["@changed"]
                        if row:
                            fields[record_id] = encoded
                        batch.set_fields(key, mapping=fields)
                        if not row:
                            batch.delete_fields(key, record_id)
                    if row and not snapshot:
                        batch.set(point, encode(row), ttl_seconds=min(self.ttl, self.fresh_for))
                    else:
                        batch.delete(point)
                    if claim_token:
                        pms_event_inbox.complete(batch, key, claim_token, sorted(deliveries))
                    for delivery in dedup if not claim_token else ():
                        batch.set(delivery, "1", ttl_seconds=min(300, self.fresh_for))
                    batch.execute()
            except StorageConflict:
                raise PMSError("cache_changed_during_update") from None
            return row

    def enqueue_events(self, prop, changes, ignored=()):
        pms_event_inbox.enqueue(self, prop, changes, ignored)

    def enqueue_event(self, prop, entity, record_id, event_id):
        self.enqueue_events(prop, [WebhookChange(entity, record_id, event_id)])

    def drain_events(self, prop):
        if not self.store.event_schema_ready() or pms_event_inbox.paused(self, prop):
            return
        adapter = None
        for entity in capabilities(prop.provider).resources:
            if isinstance(adapter, PMSAdapter) and adapter.retry_after(self.http, prop):
                return
            scope = self.key(prop, entity)
            token, pending = pms_event_inbox.claim(self.store, scope)
            records = defaultdict(list)
            for record_id, delivery_id, deletion_hint in pending:
                records[record_id].append((delivery_id, deletion_hint))
            for record_id, items in records.items():
                deliveries = [delivery_id for delivery_id, _ in items]
                try:
                    if adapter is None:
                        adapter = self.adapter(prop)
                    self.update(prop, entity, record_id, event=True, adapter=adapter,
                                delivery_ids=deliveries, claim_token=token,
                                deletion_hint=any(hint for _, hint in items))
                except (PMSError, StorageError) as exc:
                    retry_after = adapter.retry_after(self.http, prop) if isinstance(adapter, PMSAdapter) else 0
                    pms_event_inbox.fail(self.store, prop, scope, token, deliveries, exc, retry_after)
                    if isinstance(exc, PMSError) and str(exc) in pms_event_inbox.AUTH_ERRORS:
                        retry_after = max(retry_after, 300)
                        pause_reason = "integration_authentication_failed"
                    else:
                        pause_reason = "provider_rate_limited"
                    if retry_after:
                        pms_event_inbox.pause(self, prop, pause_reason, retry_after)
                        pms_event_inbox.defer_claim(self.store, scope, token, retry_after)
                        return
                else:
                    logger.info("PMS record refresh completed", extra={
                        "property_id": prop.id, "provider": prop.provider, "resource_type": entity,
                        "event_id": deliveries[0], "completed_count": len(deliveries),
                        "processing_status": "completed",
                    })
