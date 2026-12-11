"""Exact daily counts should work from a warm cache without provider or model calls."""

from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from postgres_fixture import PostgresTestCase
from fastapi.testclient import TestClient
from postgres_store import StorageError

from main import app, require_user
from pms_cache import PMSCache, encode
from pms_config import Property
from pms_queries import PMSQueries


class ChatFastPathTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        email = "operator@example.com"
        self.prop = Property(
            id="test-property", provider="cloudbeds", source_id="test-source",
            name="Test Hotel", timezone=ZoneInfo("UTC"),
            emails=frozenset({email}), token_env="TEST_PMS_TOKEN",
        )
        app.dependency_overrides[require_user] = lambda: {"email": email}
        self.addCleanup(app.dependency_overrides.pop, require_user, None)
        self.cache = PMSCache(self.store, None)
        self.key = self.cache.key(self.prop, "reservations")
        self.store.set_fields(self.key, mapping={
            "@snapshot": encode({
                "reconciled_at": datetime.now(timezone.utc).isoformat(),
                "coverage_from": "2026-11-01", "coverage_until": "2026-12-01",
            }),
            "@revision": "test-revision",
            "eligible": encode({"start": "2026-11-24", "end": "2026-11-26", "status": "confirmed"}),
            "canceled": encode({"start": "2026-11-24", "end": "2026-11-26", "status": "canceled"}),
            "other-day": encode({"start": "2026-11-25", "end": "2026-11-26", "status": "confirmed"}),
        })
        for mock in (
            patch("pms_config.properties", return_value={self.prop.id: self.prop}),
            patch("pms_cache.cache", return_value=self.cache),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def ask(self, question, **fields):
        return self.client.post(f"/hotels/{self.prop.id}/chat", json={
            "question": question, "snapshot_date": "2026-11-24", **fields,
        })

    def test_explicit_daily_count_uses_warm_cache_without_model_or_provider(self):
        with patch("orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider:
            response = self.ask("How many arrivals on 2026-11-24?")
        self.assertEqual(response.status_code, 200)
        usage = response.json()["tool_calls"][0]
        self.assertEqual(usage["access"], "cache")
        self.assertEqual(usage["movement"]["count"], 1)
        self.assertEqual(usage["movement"]["end"], "2026-11-25")
        model.assert_not_called()
        provider.assert_not_called()

    def test_date_outside_coverage_is_unavailable_instead_of_zero(self):
        with patch("orchestrator.run_chat") as model:
            response = self.ask("How many arrivals on 2026-12-01?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data_status"]["get_arrivals"]["error"],
                         "dates_outside_cached_provider_coverage")
        self.assertIsNone(response.json()["tool_calls"][0]["movement"])
        model.assert_not_called()

    def test_booking_fast_path_reuses_postgres_summary_without_a_scan(self):
        args = {"start": "2026-11-24", "end": "2026-11-25"}
        row = {"start": "2026-11-24", "end": "2026-11-26", "status": "confirmed",
               "created_at": "2026-11-24T12:00:00+00:00"}
        self.store.set_fields(self.key, mapping={"eligible": encode(row), "@revision": "booking-revision"})
        worker = PMSQueries(PMSCache(self.store, None), self.prop, warm_daily=True)
        self.assertEqual(worker.execute("get_booking_activity", args)["count"], 1)
        with patch("orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider, \
                patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan:
            response = self.ask("How many new bookings on 2026-11-24?")
        self.assertIn("**1**", response.json()["answer"])
        model.assert_not_called()
        provider.assert_not_called()
        scan.assert_not_called()

    def test_cold_revenue_does_not_call_provider_or_model(self):
        with patch("orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider:
            response = self.ask("How much revenue on 2026-11-24?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data_status"]["calculate_revenue"],
                         {"available": False, "complete": False, "error": "cache_warming"})
        model.assert_not_called()
        provider.assert_not_called()

    def test_warm_occupancy_and_revenue_use_the_workers_summaries(self):
        prop = replace(self.prop, room_ids=frozenset({"room-a", "room-b"}))
        stay = {"start": "2026-11-24", "end": "2026-11-26", "room_id": "room-a"}
        self.store.set_fields(self.key, mapping={
            "@revision": "room-revision",
            "eligible": encode({**stay, "status": "confirmed", "room_stays": [stay]}),
            "other-day": encode({"start": "2026-11-25", "end": "2026-11-26", "status": "confirmed"}),
        })
        self.store.set_fields(self.cache.key(prop, "financial_transactions"), mapping={
            "@snapshot": encode({"reconciled_at": datetime.now(timezone.utc).isoformat()}),
            "@revision": "finance-revision",
            "posted": encode({"category": "REVENUE", "day": "2026-11-24", "amount": "125.50", "currency": "USD"}),
        })
        args = {"start": "2026-11-24", "end": "2026-11-25"}
        worker = PMSQueries(PMSCache(self.store, None), prop, dashboard=True, warm_daily=True)
        self.assertEqual(worker.execute("get_occupancy", args)["booked_occupancy_percent"], 50)
        self.assertEqual(worker.execute("calculate_revenue", args)["totals"], {"USD": "125.50"})
        with patch("pms_config.properties", return_value={prop.id: prop}), \
                patch("orchestrator.run_chat") as model, \
                patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan:
            occupancy = self.ask("What's the booked occupancy on 2026-11-24?")
            revenue = self.ask("How much revenue on 2026-11-24?")
        self.assertIn("**50.0%**", occupancy.json()["answer"])
        self.assertIn("**USD 125.50**", revenue.json()["answer"])
        model.assert_not_called()
        scan.assert_not_called()

    def test_daily_movement_reuses_counts_until_reservation_revision_changes(self):
        self.ask("How many scheduled check-ins on 2026-11-24?")
        with patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan, \
                patch("orchestrator.run_chat") as model:
            warm = self.ask("How many arrivals on 2026-11-24?")
            self.assertEqual(warm.json()["tool_calls"][0]["movement"]["count"], 1)
            scan.assert_not_called()
            self.store.set_fields(self.key, mapping={
                "@revision": "new-revision",
                "eligible": encode({"start": "2026-11-24", "end": "2026-11-26", "status": "canceled"}),
            })
            changed = self.ask("How many arrivals on 2026-11-24?")
            self.assertEqual(changed.json()["tool_calls"][0]["movement"]["count"], 0)
            scan.assert_called_once()
            model.assert_not_called()

    def test_cache_connection_error_is_reported_without_model_call(self):
        with patch.object(self.cache, "scan", side_effect=StorageError), \
                patch("orchestrator.run_chat") as model:
            response = self.ask("How many departures on 2026-11-24?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data_status"]["get_departures"]["error"], "pms_cache_unavailable")
        self.assertIn("cache is temporarily unavailable", response.json()["answer"])
        model.assert_not_called()

    def test_followup_without_explicit_date_preserves_model_workflow(self):
        with patch("orchestrator.run_chat", return_value={"answer": "Follow-up result."}) as model:
            response = self.ask("How many departures?", history=[{"role": "user", "text": "Show November 19."}])
        self.assertEqual(response.status_code, 200)
        model.assert_called_once()
        self.assertEqual(model.call_args.kwargs["history"][0]["content"], "Show November 19.")

    def test_yes_after_two_offers_asks_which_one(self):
        history = [{
            "role": "assistant",
            "text": "Would you like a list of reservations for another date or a breakdown by reservation status?",
        }]
        with patch("orchestrator.run_chat") as model, patch("pms_cache.cache") as cache:
            response = self.ask("yes", history=history)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"],
                         "Which would you prefer: a list of reservations for another date or a breakdown by reservation status?")
        model.assert_not_called()
        cache.assert_not_called()
