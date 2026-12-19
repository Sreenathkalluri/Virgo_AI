"""Exercise provider decoding and the durable inbox without live PMS credentials."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from psycopg import sql

from pms.providers.pms_adapter_cloudbeds import CloudbedsAdapter
from pms.providers.pms_adapter_mews import MewsAdapter
from pms.pms_config import PMSError
from pms.events.pms_event_inbox import claim, purge
from pms.events.pms_webhook import InvalidWebhook, WebhookChange
from postgres_fixture import PostgresTestCase
from test_pms_live import property_context, reservation
from pms.snapshots.pms_cache import PMSCache
from storage.postgres_store import PostgresStore, StorageError


class ProviderWebhookTests(TestCase):
    def test_cloudbeds_routes_known_topics_and_validates_identifiers(self):
        event = {"propertyID_str": "123", "event": "reservation/custom_action",
                 "reservationID": "456", "eventId": "abc"}
        self.assertEqual(CloudbedsAdapter.webhook_source(event), "123")
        change, = CloudbedsAdapter.webhook_changes(event)
        self.assertEqual((change.entity, change.record_id), ("reservations", "456"))
        self.assertEqual(change, CloudbedsAdapter.webhook_changes(event)[0])
        self.assertEqual(CloudbedsAdapter.webhook_changes({**event, "event": "future/updated"}), [])
        with self.assertRaises(InvalidWebhook):
            CloudbedsAdapter.webhook_changes({**event, "reservationID": None})

    def test_mews_coalesces_packet_entries_and_preserves_delete_hint(self):
        event = {"Discriminator": "ResourceDeleted", "Value": {"Id": "room"}}
        packet = {"EnterpriseId": "enterprise", "Events": [event, event]}
        self.assertEqual(MewsAdapter.webhook_source(packet), "enterprise")
        self.assertEqual(MewsAdapter.webhook_changes(packet), [WebhookChange("rooms", "room", deletion_hint=True, event_type="record.deleted")])

    def test_cloudbeds_429_honors_retry_after_before_sending_another_request(self):
        transport = Mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
        with httpx.Client(transport=httpx.MockTransport(transport)) as http:
            adapter = CloudbedsAdapter(property_context("hotel"), http)
            for _ in range(2):
                with self.assertRaisesRegex(PMSError, "provider_rate_limited"):
                    adapter.request("GET", "https://example.invalid/records")
            self.assertGreater(CloudbedsAdapter.retry_after(http), 58)
        transport.assert_called_once()


class DurableInboxTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.prop = property_context("hotel")
        self.service = PMSCache(self.store, None)
        self.adapter = Mock()
        self.adapter.fetch_record.return_value = reservation(self.prop, "first")
        self.service.adapter = Mock(return_value=self.adapter)
        self.scope = self.service.key(self.prop, "reservations")

    def enqueue(self, event_id="delivery"):
        self.service.enqueue_event(self.prop, "reservations", "first", event_id)

    def saved_record(self):
        with self.store.transaction() as cursor:
            return cursor.execute("""
                SELECT payload FROM cloudbeds_reservations WHERE scope = %s AND record_id = 'first'
            """, (self.scope,)).fetchone()[0]

    def test_snapshot_poll_and_webhook_persist_beyond_cache(self):
        initial = reservation(self.prop, "first")
        polled = reservation(self.prop, "first", version="2026-08-02T00:00:00+00:00")
        changed = reservation(self.prop, "first", version="2026-08-03T00:00:00+00:00", status="canceled")
        self.adapter.fetch_initial_data.return_value = [[initial]]
        self.service.sync_entity(self.prop, "reservations")
        self.assertEqual(self.saved_record(), initial)
        self.adapter.fetch_incremental_updates.return_value = [[polled]]
        self.service.poll_entity(self.prop, "reservations")
        self.assertEqual(self.saved_record(), polled)

        self.store.delete(self.scope)
        self.adapter.fetch_record.return_value = changed
        self.enqueue()
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[0], "completed")
        self.store.delete(self.scope + ":record:first")
        self.assertEqual(self.saved_record(), changed)

    def test_initializes_cache_only_install_and_preserves_events_on_restart(self):
        with self.store.transaction() as cursor:
            cursor.execute("""
                CREATE UNLOGGED TABLE pms_cache_entries (
                    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL UNIQUE,
                    value text, expires_at timestamptz NOT NULL
                );
                CREATE UNLOGGED TABLE pms_cache_items (
                    entry_id bigint REFERENCES pms_cache_entries(id) ON DELETE CASCADE,
                    field text COLLATE "C", value text, score double precision, PRIMARY KEY (entry_id, field)
                )
            """)
            self.assertIsNone(cursor.execute("SELECT to_regclass('pms_events')").fetchone()[0])
        self.store.initialize_event_schema()
        self.enqueue()
        restarted = PostgresStore(self.open_connection, 21600)
        restarted.initialize_event_schema()
        self.assertEqual(self.state()[0], "pending")
        self.service.store = restarted
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[0], "completed")

    def test_migration_owner_bootstraps_restricted_runtime_and_upgrades_legacy_events(self):
        runtime_role = sql.Identifier(self.schema + "_runtime")
        with self.open_connection() as connection:
            can_create = connection.execute("""
                SELECT rolsuper OR rolcreaterole AS allowed FROM pg_roles WHERE rolname = current_user
            """).fetchone()["allowed"]
            if not can_create:
                self.skipTest("Requires a test database role that can create roles")
            connection.execute(sql.SQL("CREATE ROLE {}").format(runtime_role))
            connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(self.schema), runtime_role,
            ))
            legacy = Path(__file__).resolve().parents[1] / "migrations" / "007_pms_events.sql"
            connection.execute(legacy.read_text(encoding="utf-8"))
            connection.execute("""
                INSERT INTO pms_events (scope, delivery_id, record_id, status, finished_at)
                VALUES (%s, 'legacy', 'first', 'dead_letter', now())
            """, (self.scope,))

        def drop_role():
            with self.open_connection() as connection:
                connection.execute(sql.SQL("DROP OWNED BY {}").format(runtime_role))
                connection.execute(sql.SQL("DROP ROLE {}").format(runtime_role))

        self.addCleanup(drop_role)

        def restricted_connection():
            connection = self.open_connection()
            connection.execute(sql.SQL("SET ROLE {}").format(runtime_role))
            connection.commit()
            return connection

        with self.assertRaisesRegex(StorageError, "requires a migration role"):
            PostgresStore(restricted_connection, 21600).initialize_event_schema()
        self.service.store = PostgresStore(restricted_connection, 21600, migration_connect=self.open_connection)
        self.service.store.initialize_event_schema()
        self.assertEqual(self.state("legacy")[0], "dead_letter")
        self.enqueue()
        self.adapter.fetch_record.side_effect = PMSError("provider_http_401")
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[0], "failed")
        PostgresStore(restricted_connection, 21600).initialize_event_schema()

    def test_webhooks_acknowledge_after_enqueue_for_both_providers(self):
        import main

        cloudbeds = replace(self.prop, source_id="123")
        mews = replace(self.prop, id="other", provider="mews", source_id="enterprise")
        cases = (
            ("cloudbeds", {"propertyID_str": "123", "event": "reservation/custom_action",
                           "reservationID": "first", "eventId": "event"}),
            ("mews", {"EnterpriseId": "enterprise", "Events": [
                {"Discriminator": "ServiceOrderUpdated", "EventId": "event", "Value": {"Id": "first"}},
            ]}),
        )
        with (patch("routes.pms.properties", return_value={"hotel": cloudbeds, "other": mews}),
              patch("routes.pms.cache", return_value=self.service),
              patch("pms.pms_worker.properties", return_value={"hotel": cloudbeds, "other": mews}),
              patch("pms.pms_worker.cache", return_value=self.service),
              patch.dict("os.environ", {"PMS_BACKGROUND_WORKER": "0"}),
              patch("pms.providers.pms_adapter_base.PMSAdapter.verify_webhook", return_value=True)):
            with TestClient(main.app) as client:
                with self.store.transaction() as cursor:
                    self.assertIsNotNone(cursor.execute("SELECT to_regclass('pms_events')").fetchone()[0])
                for provider, payload in cases:
                    for _ in range(2):
                        response = client.post(f"/webhooks/{provider}", json=payload,
                                               headers={"X-PMS-Webhook-Secret": "test"})
                        self.assertEqual(response.status_code, 204, response.text)
                response = client.post("/webhooks/mews", json={"EnterpriseId": "enterprise", "Events": []},
                                       headers={"X-PMS-Webhook-Secret": "test"})
                self.assertEqual(response.status_code, 204, response.text)
                with self.store.transaction() as cursor:
                    self.assertEqual(cursor.execute("""
                        SELECT classification FROM pms_ignored_events WHERE scope = %s
                    """, (self.service.key(mews, "reservations"),)).fetchall(), [("unsupported",)])
                with patch.object(self.store, "event_schema_ready", return_value=False):
                    response = client.post("/webhooks/cloudbeds", json=cases[0][1],
                                           headers={"X-PMS-Webhook-Secret": "test"})
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json()["detail"], "pms_event_schema_unavailable")
        self.adapter.fetch_record.assert_not_called()
        self.assertEqual(self.service.metadata(cloudbeds, "reservations")["pending_events"], 1)
        self.assertEqual(self.service.metadata(mews, "reservations")["pending_events"], 1)
        self.adapter.fetch_record.return_value = reservation(cloudbeds, "first")
        self.service.drain_events(cloudbeds)
        self.assertEqual(self.service.metadata(cloudbeds, "reservations")["pending_events"], 0)
        self.assertEqual(self.service.metadata(mews, "reservations")["pending_events"], 1)
        self.adapter.fetch_record.return_value = reservation(mews, "first")
        self.service.drain_events(mews)
        self.assertEqual(self.service.metadata(mews, "reservations")["pending_events"], 0)

    def test_transient_failure_recovers_after_retry_time(self):
        self.enqueue()
        self.adapter.fetch_record.side_effect = [
            PMSError("provider_retry_exhausted"), reservation(self.prop, "first"),
        ]
        self.service.drain_events(self.prop)
        self.service.drain_events(self.prop)
        self.adapter.fetch_record.assert_called_once()
        self.assertEqual(self.state()[:3], ("retry", 1, "provider_retry_exhausted"))
        with self.store.transaction() as cursor:
            cursor.execute("UPDATE pms_events SET available_at = now() WHERE scope = %s", (self.scope,))
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[:3], ("completed", 2, None))

    def test_concurrent_deliveries_and_claims_are_exclusive(self):
        self.store.initialize_event_schema()
        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(self.enqueue, ["duplicate"] * 12 + [f"event-{n}" for n in range(20)]))
            claims = list(workers.map(lambda _: claim(self.store, self.scope)[1], range(8)))
        ids = [delivery for rows in claims for _, delivery, _ in rows]
        self.assertEqual(len(ids), 21)
        self.assertEqual(len(set(ids)), 21)

    def test_cleanup_batches_keep_active_jobs_and_recent_failures(self):
        self.store.initialize_event_schema()
        with self.store.transaction() as cursor:
            cursor.execute("""
                INSERT INTO pms_events (scope, delivery_id, record_id, status, finished_at)
                SELECT %s, n::text, 'first', 'completed', now() - interval '31 days'
                FROM generate_series(1, 2100) AS n
            """, (self.scope,))
            cursor.execute("""
                INSERT INTO pms_events (scope, delivery_id, record_id, status, finished_at)
                SELECT %s, state, 'first', state, now() - make_interval(days => age)
                FROM (VALUES ('pending', 200), ('processing', 200), ('retry', 200),
                             ('failed', 45), ('dead_letter', 91)) AS rows(state, age)
            """, (self.scope,))
        self.assertEqual(purge(self.store, limit=250), 250)
        self.assertEqual(sum(purge(self.store, limit=250) for _ in range(8)), 1851)
        self.assertEqual(purge(self.store, limit=250), 0)
        for status in ("pending", "processing", "retry", "failed"):
            self.assertEqual(self.state(status)[0], status)

    def state(self, event_id="delivery"):
        with self.store.transaction() as cursor:
            return cursor.execute("""
                SELECT status, attempts, last_error, attempt_history FROM pms_events
                WHERE scope = %s AND delivery_id = %s
            """, (self.scope, event_id)).fetchone()

    def test_deduplication_survives_completion_and_is_scoped(self):
        self.enqueue()
        self.enqueue()
        other = replace(self.prop, id="other")
        self.service.enqueue_event(other, "reservations", "first", "delivery")
        self.service.drain_events(self.prop)
        self.enqueue()
        self.service.drain_events(self.prop)
        self.adapter.fetch_record.assert_called_once_with("reservations", "first")
        self.assertEqual(self.state()[:3], ("completed", 1, None))
        self.assertEqual(self.service.metadata(other, "reservations")["pending_events"], 1)

    def test_unexpired_claim_is_exclusive_and_expired_claim_recovers(self):
        self.enqueue()
        old_token, rows = claim(self.store, self.scope)
        self.assertEqual(rows, [("first", "delivery", False)])
        self.assertEqual(claim(self.store, self.scope)[1], [])
        with self.store.transaction() as cursor:
            cursor.execute("UPDATE pms_events SET lease_until = now() - interval '1 second'")
        with self.assertRaisesRegex(PMSError, "event_claim_lost"):
            new_token, rows = claim(self.store, self.scope)
            self.assertNotEqual(old_token, new_token)
            self.service.update(self.prop, "reservations", "first", event=True, claim_token=old_token,
                                delivery_ids=["delivery"])
        self.adapter.fetch_record.assert_not_called()
        self.assertFalse(self.store.exists(self.scope + ":record:first"))
        with self.store.transaction() as cursor:
            cursor.execute("UPDATE pms_events SET lease_until = now() - interval '1 second'")
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[0], "completed")

    def test_transient_retries_and_terminal_history(self):
        self.enqueue()
        self.adapter.fetch_record.side_effect = PMSError("provider_retry_exhausted")
        with patch.dict("os.environ", {"PMS_EVENT_MAX_ATTEMPTS": "2"}):
            self.service.drain_events(self.prop)
            self.assertEqual(self.state()[:3], ("retry", 1, "provider_retry_exhausted"))
            with self.store.transaction() as cursor:
                cursor.execute("UPDATE pms_events SET available_at = now()")
            self.service.drain_events(self.prop)
        status, attempts, error, history = self.state()
        self.assertEqual((status, attempts, error), ("failed", 2, "provider_retry_exhausted"))
        self.assertEqual(len(history), 2)

    def test_missing_row_preserves_snapshot_until_confirmed_deletion(self):
        self.adapter.fetch_initial_data.return_value = [[reservation(self.prop, "first")]]
        self.service.sync_entity(self.prop, "reservations")
        self.adapter.fetch_record.return_value = None
        self.enqueue()
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[:3], ("retry", 1, "provider_record_not_visible"))
        self.assertTrue(self.store.has_field(self.scope, "first"))
        self.service.enqueue_events(self.prop, [WebhookChange("reservations", "first", "delete", deletion_hint=True)])
        self.service.drain_events(self.prop)
        self.assertEqual(self.state("delete")[0], "completed")
        self.assertFalse(self.store.has_field(self.scope, "first"))

    def test_authentication_error_pauses_only_affected_property(self):
        self.enqueue()
        self.adapter.fetch_record.side_effect = PMSError("provider_http_401")
        self.service.drain_events(self.prop)
        self.assertEqual(self.state()[:3], ("failed", 1, "provider_http_401"))
        self.enqueue("next")
        self.adapter.fetch_record.side_effect = None
        self.service.drain_events(self.prop)
        self.assertEqual(self.state("next")[0], "pending")
        other = replace(self.prop, id="other")
        self.adapter.fetch_record.return_value = reservation(other, "first")
        self.service.enqueue_event(other, "reservations", "first", "next")
        self.service.drain_events(other)
        self.assertEqual(self.service.metadata(other, "reservations")["pending_events"], 0)

    def test_full_reconciliation_preserves_newer_cached_record(self):
        self.adapter.fetch_initial_data.return_value = [[reservation(
            self.prop, "first", status="confirmed", version="2026-08-02T00:00:00+00:00",
        )]]
        self.service.sync_entity(self.prop, "reservations")
        self.adapter.fetch_initial_data.return_value = [[reservation(
            self.prop, "first", status="canceled", version="2026-08-01T00:00:00+00:00",
        )]]
        self.service.sync_entity(self.prop, "reservations", force=True)
        self.assertIn('"status":"confirmed"', self.store.get_field(self.scope, "first"))
