"""Provider registration, capability dispatch and durable webhook admission."""
import asyncio
import json
from dataclasses import replace
from datetime import date
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import ANY, AsyncMock, patch

from fastapi.testclient import TestClient

from accounts.api_dependencies import require_user
from main import app
from pms.providers.pms_adapter_base import PMSAdapter, identifier
from pms.providers.pms_adapters import ADAPTERS, _registry, register_adapter
from pms.snapshots.pms_cache import PMSCache
from pms.providers.pms_capabilities import IntegrationCapabilities
from pms.pms_config import PMSError, properties
from pms.events.pms_event_inbox import health
from pms.reporting.pms_queries import PMSQueries
from pms.events.pms_webhook import IgnoredWebhook, WebhookChange
from pms.pms_worker import start_tasks, supervise
from postgres_fixture import PostgresTestCase
from test_pms_live import property_context, reservation


class ExampleAdapter(PMSAdapter):
    capabilities = IntegrationCapabilities("Example Stay", "EXAMPLE_TOKEN", ("reservations",), webhooks=True)

    def validate_connection(self):
        return None

    def fetch_initial_data(self, entity):
        yield [self.fetch_record(entity, "same-id")]

    def fetch_record(self, entity, record_id):
        record = reservation(self.prop, record_id, status="occupied_external")
        return {**record, "reservation_class": "booked"}

    @staticmethod
    def webhook_source(event):
        return event.get("hotel")

    @staticmethod
    def webhook_changes(event):
        if event.get("kind") != "booking.changed":
            return []
        return [WebhookChange("reservations", identifier(event.get("booking")), "mock-delivery")]

    @staticmethod
    def webhook_observations(event, changes):
        return [] if changes else [IgnoredWebhook.from_type("unknown", event.get("kind"))]


class RegistryTests(TestCase):
    def test_property_history_uses_configured_date_or_shared_default(self):
        configured = {"hotel": {"provider": "cloudbeds", "source_id": "123", "timezone": "UTC"}}
        with patch.dict("os.environ", {"PMS_PROPERTIES": json.dumps(configured)}, clear=True):
            with self.assertRaisesRegex(PMSError, "missing_property_history_from"):
                properties.__wrapped__()
        with patch.dict("os.environ", {"PMS_PROPERTIES": json.dumps(configured),
                                       "PMS_DEFAULT_HISTORY_FROM": "2025-07-01"}):
            self.assertEqual(properties.__wrapped__()["hotel"].history_from, date(2025, 7, 1))
        configured["hotel"]["history_from"] = "2026-01-01"
        with patch.dict("os.environ", {"PMS_PROPERTIES": json.dumps(configured),
                                       "PMS_DEFAULT_HISTORY_FROM": "2025-07-01"}):
            self.assertEqual(properties.__wrapped__()["hotel"].history_from, date(2026, 1, 1))

    def test_builtins_and_third_adapter_validate(self):
        self.assertTrue(ADAPTERS["mews"].capabilities.provider_availability)
        self.assertTrue(ADAPTERS["cloudbeds"].capabilities.daily_provider_report)
        with patch.dict(_registry):
            register_adapter("example", ExampleAdapter)
            self.assertEqual(ADAPTERS["example"].capabilities.resources, ("reservations",))
            with self.assertRaises(ValueError):
                register_adapter("example", ExampleAdapter)
            with self.assertRaises(TypeError):
                register_adapter("invalid", object)


class WorkerCapabilityTests(IsolatedAsyncioTestCase):
    async def test_failed_worker_restarts_without_interrupting_another_loop(self):
        broken = AsyncMock(side_effect=[RuntimeError("private error"), None])
        healthy = AsyncMock()
        with patch("pms.pms_worker.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await asyncio.gather(supervise(broken), supervise(healthy))
        self.assertEqual(broken.await_count, 2)
        healthy.assert_awaited_once()
        sleep.assert_awaited_once()

    async def test_third_provider_runs_its_declared_resources_only(self):
        prop = replace(property_context("example"), provider="example")
        with patch.dict(_registry), patch.dict("os.environ", {"PMS_BACKGROUND_WORKER": "1", "PMS_SERVICE_BUS_NAMESPACE": ""}):
            register_adapter("example", ExampleAdapter)
            with (
                patch("pms.pms_worker.reconcile", new_callable=AsyncMock) as reconcile,
                patch("pms.pms_worker.clean_expired_cache", new_callable=AsyncMock),
                patch("pms.pms_worker.refresh_daily_reservations", new_callable=AsyncMock),
                patch("pms.pms_worker.persist_daily_metrics", new_callable=AsyncMock),
                patch("pms.pms_worker.refresh_requested_mews_snapshots", new_callable=AsyncMock) as refresh,
                patch("pms.pms_worker.consume_events", new_callable=AsyncMock),
                patch("pms.pms_worker.listen_provider", new_callable=AsyncMock) as stream,
                patch("pms.pms_worker.warm_mews_availability", new_callable=AsyncMock) as availability,
            ):
                await asyncio.gather(*start_tasks({prop.id: prop}))
            reconcile.assert_awaited_once_with(prop, ("reservations",), ANY, initial_delay=0)
            self.assertIsInstance(reconcile.await_args.args[2], asyncio.Semaphore)
            refresh.assert_awaited_once_with(prop)
            stream.assert_not_called()
            availability.assert_not_called()


class ProviderAdmissionTests(PostgresTestCase):
    def test_mock_webhook_dashboard_metadata_and_isolation(self):
        prop = replace(property_context("example"), provider="example", webhook_env="EXAMPLE_WEBHOOK")
        other = replace(prop, id="other", source_id="other-hotel")
        service = PMSCache(self.store, None)
        client = TestClient(app)
        with patch.dict(_registry), patch.dict("os.environ", {"EXAMPLE_WEBHOOK": "verified"}):
            register_adapter("example", ExampleAdapter)
            payload = {"hotel": prop.source_id, "booking": "same-id", "kind": "booking.changed"}
            headers = {"X-PMS-Webhook-Secret": "verified"}
            with patch("routes.pms.properties", return_value={prop.id: prop, other.id: other}),                     patch("routes.pms.cache", return_value=service):
                try:
                    app.dependency_overrides[require_user] = lambda: {"email": next(iter(prop.emails))}
                    catalog = client.get("/hotels").json()
                    self.assertEqual(catalog[0]["integration"]["display_name"], "Example Stay")
                    self.assertFalse(catalog[0]["integration"]["capabilities"]["availability_sync"])
                    self.assertNotIn("token_env", catalog[0]["integration"])
                finally:
                    app.dependency_overrides.pop(require_user, None)
                self.assertEqual(client.post("/webhooks/example", json=payload).status_code, 403)
                for _ in range(2):
                    self.assertEqual(client.post("/webhooks/example", json=payload, headers=headers).status_code, 204)
                self.assertEqual(client.post("/webhooks/example", json={**payload, "kind": "new.event"},
                                             headers=headers).status_code, 204)
                self.assertEqual(client.post("/webhooks/example", json={**payload, "hotel": other.source_id},
                                             headers=headers).status_code, 204)
            service.drain_events(prop)
            record, _ = service.record(prop, "reservations", "same-id")
            self.assertEqual(record["property_id"], prop.id)
            self.assertEqual(PMSQueries(service, prop).cache.status(prop).keys(), {"reservations"})
            self.assertEqual(health(service, prop)["ignored"], {"unknown": 1})
            self.assertEqual(health(service, other)["ignored"], {})
            self.assertEqual(service.metadata(other, "reservations")["pending_events"], 1)
