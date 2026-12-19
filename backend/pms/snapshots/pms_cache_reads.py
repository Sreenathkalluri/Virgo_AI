"""Snapshot freshness, record lookup, and revision-safe reads."""
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from pms.providers.pms_adapters import ADAPTERS, capabilities
from pms.snapshots.pms_cache_common import encode
import pms.snapshots.pms_cache_common as pms_cache_common
from pms.pms_config import PMSError
from storage.postgres_errors import StorageConflict
from pms.pms_resources import RESOURCES
from pms.pms_record_storage import record_statement, records_table


class SnapshotReads:
    def query_summary(self, key, summary=None):
        with self._summary_lock:
            if summary is not None:
                self._query_summaries[key] = {**self._query_summaries.get(key, {}), **summary}
            result = self._query_summaries.get(key)
            if result is not None:
                self._query_summaries.move_to_end(key)
            if len(self._query_summaries) > 128:
                self._query_summaries.popitem(last=False)
            return result

    def save_daily_query_summary(self, key, day, revision, summary):
        summary_key = f"{key}:daily:{day}"
        try:
            with self.store.batch() as batch:
                batch.lock_keys(key)
                if batch.get_field(key, "@revision") != revision:
                    return
                batch.defer()
                batch.set(summary_key, encode({"revision": revision, "summary": summary,
                                               "summarized_at": pms_cache_common.now().isoformat()}),
                          ttl_seconds=self.snapshot_idle_ttl)
                batch.execute()
        except StorageConflict:
            # The background worker will summarize the newer revision.
            return

    def metadata(self, prop, entity):
        return self.read_snapshot(prop, entity)[0]

    def read_snapshot(self, prop, entity, *, summary_day=None):
        key = self.key(prop, entity)
        meta, revision = self._read_metadata(key, summary_day=summary_day)
        if not meta["available"] and self.restore_snapshot(prop, entity):
            return self._read_metadata(key, summary_day=summary_day)
        return meta, revision

    def restore_snapshot(self, prop, entity):
        """Rebuild the expiring read projection from a completed, logged generation."""
        if not self.store.event_schema_ready():
            return False
        key = self.key(prop, entity)
        try:
            with self.store.batch() as batch:
                # Publisher, poller and point writers all take this same transaction lock.
                batch.lock_keys(key)
                if batch.has_field(key, "@snapshot"):
                    return True
                saved = batch.statements.run("""
                    SELECT checkpoint, last_full_sync, snapshot_metadata
                    FROM pms_sync_checkpoints WHERE scope = %s
                """, (key,)).fetchone()
                if saved is None:
                    return False
                checkpoint, full, snapshot = saved
                if full is None and snapshot is None:
                    # Legacy reservation polls recorded a checkpoint but did not retain
                    # the full generation boundary. Expose observed rows as partial.
                    if entity != "reservations" or not batch.statements.run(
                        record_statement(records_table(prop.provider, entity),
                                         "SELECT EXISTS (SELECT 1 FROM {records} WHERE scope = %s)"),
                        (key,),
                    ).fetchone()[0]:
                        return False
                    snapshot = {"reconciled_at": checkpoint.astimezone(timezone.utc).isoformat(), "provider": prop.provider,
                                "coverage_unverified": True}
                if snapshot is None:
                    snapshot = {"reconciled_at": full.astimezone(timezone.utc).isoformat(), "provider": prop.provider}
                    day = full.astimezone(prop.timezone).date()
                    if entity in {"payments", "financial_transactions"}:
                        snapshot.update(coverage_from=prop.history_start(entity).isoformat(),
                                        coverage_until=(day + timedelta(days=1)).isoformat(),
                                        coverage_as_of=full.astimezone(timezone.utc).isoformat())
                    if entity == "reservations" and capabilities(prop.provider).bounded_stays:
                        # Legacy checkpoints prove the configured horizon at the start of the full fetch.
                        snapshot.update(coverage_from=prop.history_from.isoformat(),
                                        coverage_until=(day + timedelta(days=prop.reservation_future_days)).isoformat())
                snapshot["recovered_from_postgres"] = True
                if RESOURCES[entity].financial:
                    snapshot["canonical_records"] = True
                batch.delete(key)
                batch.set_fields(key, mapping={"@snapshot": encode(snapshot), "@revision": uuid4().hex,
                                               "@polled_through": checkpoint.astimezone(timezone.utc).isoformat()})
                batch.expire(key, self.snapshot_idle_ttl)
                batch.statements.run(record_statement(records_table(prop.provider, entity), """
                    INSERT INTO pms_cache_items (entry_id, field, value)
                    SELECT entry.id, record.record_id, record.payload::text
                    FROM pms_cache_entries AS entry
                    JOIN {records} AS record ON record.scope = entry.name
                    WHERE entry.name = %s AND left(record.record_id, 1) <> '@'
                """), (key,))
                return True
        except StorageConflict:
            return False

    def _read_metadata(self, key, *, summary_day=None):
        return self._parse_snapshot_metadata(key, *self.store.snapshot_metadata(key, summary_day))

    def _parse_snapshot_metadata(self, key, values, error, writing, pending, expires_in, summary):
        fields = ("@snapshot", "@event", "@polled_through", "@revision")
        snapshot, last_event, polled, revision = (values.get(field) for field in fields)
        if not snapshot:
            return {"available": False, "complete": False, "fresh": False,
                    "error": error or ("cache_warming" if self.background_reads else None),
                    "writing": bool(writing), "pending_events": pending}, revision
        meta = json.loads(snapshot)
        if summary:
            meta["_daily_summary"] = json.loads(summary)
        checked_at = pms_cache_common.now()
        age = (checked_at - datetime.fromisoformat(meta["reconciled_at"])).total_seconds()
        reconciled_recently = age <= self.fresh_for and not error
        adapter = ADAPTERS.get(meta.get("provider"))
        spec = adapter.capabilities if adapter else None
        long_poll_window = bool(spec and spec.incremental_until_expiry)
        recovered = bool(meta.get("recovered_from_postgres"))
        last_sync_age = (checked_at - datetime.fromisoformat(polled)).total_seconds() if long_poll_window and polled else age
        # Leave time for a periodic full rebuild while the current snapshot is still readable.
        snapshot_ttl = self.mews_reservation_ttl if spec and spec.extended_reservation_cache and key.endswith(":reservations") else self.ttl
        rebuild_margin = min(self.fresh_for, snapshot_ttl // 2)
        poll_window = snapshot_ttl - rebuild_margin if long_poll_window else self.fresh_for
        return {**meta, "available": True, "complete": not bool(error or pending or recovered),
                "snapshot_revision": revision,
                "fresh": last_sync_age <= self.fresh_for and not error and not pending and not recovered,
                "reconciled_recently": reconciled_recently and not recovered,
                "can_poll": not meta.get("coverage_unverified") and (recovered or age <= poll_window)
                and (not long_poll_window or expires_in > rebuild_margin) and error in (
                    None, "incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"),
                "last_event_at": last_event, "polled_through": polled, "error": error,
                "writing": bool(writing), "pending_events": pending, "expires_in_seconds": expires_in}, revision

    def status(self, prop):
        day = pms_cache_common.now().astimezone(prop.timezone).date()
        statuses = {}
        for entity in capabilities(prop.provider).resources:
            meta = self.metadata(prop, entity)
            statuses[entity] = {**meta, "reporting_date": day.isoformat(),
                                "reporting_coverage_current": bool(
                                    meta["available"] and self.current_coverage(prop, entity, meta, day)
                                )}
        return statuses

    def dashboard_sync_candidates(self, prop, today):
        """Identify overdue datasets without rebuilding projections on the request thread."""
        overdue = []
        entities = {self.key(prop, entity): entity for entity in capabilities(prop.provider).resources}
        for key, values in self.store.snapshot_refresh_statuses(entities).items():
            entity = entities[key]
            meta, _ = self._parse_snapshot_metadata(key, *values)
            if not meta["fresh"] or not self.current_coverage(prop, entity, meta, today):
                overdue.append(entity)
        return tuple(overdue)

    @staticmethod
    def current_coverage(prop, entity, meta, local_day):
        if meta.get("coverage_unverified"):
            return False
        if entity in {"payments", "financial_transactions"}:
            return (meta.get("coverage_from") == prop.history_start(entity).isoformat()
                    and meta.get("coverage_until", "") > local_day.isoformat())
        if capabilities(prop.provider).bounded_stays and entity == "reservations" and "coverage_until" in meta:
            horizon = local_day + timedelta(days=prop.reservation_future_days)
            return (meta.get("coverage_from", prop.history_from.isoformat()) <= prop.history_from.isoformat()
                    and meta["coverage_until"] >= horizon.isoformat())
        return True

    def record(self, prop, entity, record_id, *, allow_stale=False):
        if entity not in capabilities(prop.provider).resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        meta = self.metadata(prop, entity)
        serve_saved = (allow_stale and self.background_reads and capabilities(prop.provider).queued_snapshots
                       and meta["available"] and not meta["writing"])
        row = self.store.get_field(key, record_id) if meta["fresh"] or serve_saved else None
        if row is not None:
            self.store.expire(key, self.snapshot_idle_ttl)
        if row is not None and serve_saved and not meta["fresh"]:
            self.request_mews_refresh(prop, entity)
        if row is None and not meta["available"] and not meta["pending_events"]:
            row = self.store.get(key + ":record:" + record_id)
        if row is not None:
            if not meta["available"]:
                meta = {"available": True, "complete": True, "fresh": True,
                        "scope": "single_record", "max_age_seconds": self.fresh_for}
            return json.loads(row), meta
        row = self.update(prop, entity, record_id)
        return row, {"available": True, "complete": True, "fresh": True,
                     "scope": "single_record", "fetched_at": pms_cache_common.now().isoformat()}

    def scan(self, prop, entity, *, allow_stale=False, include_revision=False, summary_day=None, cached_only=False,
             track_access=True):
        if entity not in capabilities(prop.provider).resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        meta, revision = self.read_snapshot(prop, entity, summary_day=summary_day)
        if not meta["fresh"] and not meta["writing"]:
            self.request_mews_refresh(prop, entity)
        if meta["pending_events"] and not (allow_stale and meta["available"]):
            if self.background_reads and not meta["available"] and meta["error"] != "cache_warming":
                raise PMSError(meta["error"])
            raise PMSError("event_refresh_pending")
        if not meta["fresh"] and not (allow_stale and meta["available"]):
            if self.background_reads or cached_only:
                raise PMSError(meta["error"] or "cache_warming")
            self.sync_entity(prop, entity)
            meta, revision = self._read_metadata(key, summary_day=summary_day)
        if meta["pending_events"] and not allow_stale:
            raise PMSError("event_refresh_pending")
        if not revision or not (meta["fresh"] or allow_stale and meta["available"]):
            raise PMSError("cache_unavailable")
        if track_access:
            self.store.expire(key, self.snapshot_idle_ttl)
            if summary_day is not None and meta.get("_daily_summary"):
                self.store.expire(f"{key}:daily:{summary_day}", self.snapshot_idle_ttl)
        if include_revision:
            meta["_revision"] = revision
        return meta, self.pages(key, revision, allow_stale=allow_stale)

    def pages(self, key, revision, *, allow_stale=False):
        cursor = 0
        while True:
            cursor, batch = self.store.scan_fields(key, cursor=cursor, count=1000)
            # PostgreSQL advances a strictly increasing field cursor under a unique key.
            rows = [json.loads(value) for record_id, value in batch.items() if not record_id.startswith("@")]
            if rows:
                yield rows
            if cursor == 0:
                break
        if self.store.event_schema_ready():
            with self.store.batch() as batch:
                current, pending = batch.statements.run("""
                    SELECT (
                        SELECT i.value FROM pms_cache_entries e
                        JOIN pms_cache_items i ON i.entry_id = e.id
                        WHERE e.name = %s AND e.expires_at > statement_timestamp() AND i.field = '@revision'
                    ), EXISTS (SELECT 1 FROM pms_events WHERE scope = %s
                        AND status IN ('pending', 'retry', 'processing'))
                """, (key, key)).fetchone()
        else:
            with self.store.batch() as batch:
                batch.get_field(key, "@revision")
                batch.queue_size(key + ":pending")
                current, pending = batch.execute()
        if current != revision or pending and not allow_stale:
            raise PMSError("cache_changed_during_read")
