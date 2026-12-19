"""Durable normalized full-import pages scoped to a dataset writer."""

from datetime import datetime, timedelta
from hashlib import sha256
import json

from pms.snapshots.pms_cache_common import encode
from pms.pms_config import PMSError


class SnapshotJournal:
    def __init__(self, store, scope, lease, requested_at):
        self.store = store
        self.scope = scope
        self.lease = lease
        with store.batch() as batch:
            self.check_writer(batch)
            row = batch.statements.run("""
                SELECT payload FROM pms_sync_pages WHERE scope = %s AND page_key = '@run'
            """, (scope,)).fetchone()
            self.started_at = datetime.fromisoformat(row[0]["started_at"]) if row else requested_at
            if not row or requested_at - self.started_at >= timedelta(days=7):
                batch.statements.run("DELETE FROM pms_sync_pages WHERE scope = %s", (scope,))
                self.started_at = requested_at
                batch.statements.run("""
                    INSERT INTO pms_sync_pages(scope, page_key, payload) VALUES (%s, '@run', %s::jsonb)
                """, (scope, encode({"started_at": requested_at.isoformat()})))

    def check_writer(self, batch):
        batch.lock_keys(self.lease.name)
        if batch.get(self.lease.name) != self.lease.token:
            raise PMSError("sync_lease_lost")

    def page(self, request, load):
        key = sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.store.transaction() as cursor:
            row = cursor.execute("SELECT payload FROM pms_sync_pages WHERE scope = %s AND page_key = %s",
                                 (self.scope, key)).fetchone()
        if row:
            return row[0]
        payload = load()
        self.lease.renew(300)
        with self.store.batch() as batch:
            self.check_writer(batch)
            batch.statements.run("""
                INSERT INTO pms_sync_pages(scope, page_key, payload) VALUES (%s, %s, %s::jsonb)
                ON CONFLICT (scope, page_key) DO NOTHING
            """, (self.scope, key, encode(payload)))
        return payload
