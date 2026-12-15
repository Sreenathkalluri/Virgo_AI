"""Snapshot freshness, record lookup, and revision-safe reads."""
from datetime import datetime, timedelta
import json

from pms_adapters import ADAPTERS, capabilities
from pms_cache_common import encode
import pms_cache_common
from pms_config import PMSError
from postgres_errors import StorageConflict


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
                batch.set(summary_key, encode({"revision": revision, "summary": summary}), ttl_seconds=self.ttl)
                batch.execute()
        except StorageConflict:
            # The background worker will summarize the newer revision.
            return

    def metadata(self, prop, entity):
        return self._read_metadata(self.key(prop, entity))[0]

    def _read_metadata(self, key, *, summary_day=None):
        fields = ("@snapshot", "@event", "@polled_through", "@revision")
        values, error, writing, pending, expires_in, summary = self.store.snapshot_metadata(key, summary_day)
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
        last_sync_age = (checked_at - datetime.fromisoformat(polled)).total_seconds() if long_poll_window and polled else age
        # Leave time for a periodic full rebuild while the current snapshot is still readable.
        snapshot_ttl = self.mews_reservation_ttl if spec and spec.extended_reservation_cache and key.endswith(":reservations") else self.ttl
        rebuild_margin = min(self.fresh_for, snapshot_ttl // 2)
        poll_window = snapshot_ttl - rebuild_margin if long_poll_window else self.fresh_for
        return {**meta, "available": True, "complete": not bool(error or pending),
                "fresh": last_sync_age <= self.fresh_for and not error and not pending,
                "reconciled_recently": reconciled_recently,
                "can_poll": age <= poll_window and (not long_poll_window or expires_in > rebuild_margin) and error in (
                    None, "incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"),
                "last_event_at": last_event, "polled_through": polled, "error": error,
                "writing": bool(writing), "pending_events": pending, "expires_in_seconds": expires_in}, revision

    def status(self, prop):
        return {entity: self.metadata(prop, entity) for entity in capabilities(prop.provider).resources}

    @staticmethod
    def current_coverage(prop, entity, meta, local_day):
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

    def scan(self, prop, entity, *, allow_stale=False, include_revision=False, summary_day=None, cached_only=False):
        if entity not in capabilities(prop.provider).resources:
            raise PMSError("unsupported_entity")
        key = self.key(prop, entity)
        meta, revision = self._read_metadata(key, summary_day=summary_day)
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
        if include_revision:
            meta["_revision"] = revision
        return meta, self.pages(key, revision, allow_stale=allow_stale)

    def pages(self, key, revision, *, allow_stale=False):
        cursor = 0
        seen = set()
        while True:
            cursor, batch = self.store.scan_fields(key, cursor=cursor, count=1000)
            rows = []
            for record_id, value in batch.items():
                if not record_id.startswith("@") and record_id not in seen:
                    seen.add(record_id)
                    rows.append(json.loads(value))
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
