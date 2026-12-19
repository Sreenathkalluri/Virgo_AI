"""Verify that model synthesis uses exact data from warm PostgreSQL snapshots."""

from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from postgres_fixture import PostgresTestCase
from fastapi.testclient import TestClient
from storage.postgres_store import StorageError

from main import app, require_user
from pms.snapshots.pms_cache import PMSCache, encode
from pms.pms_config import Property
from pms.reporting.pms_queries import PMSQueries


class ChatFastPathTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        email = "operator@example.com"
        self.prop = Property(
            id="test-property", provider="cloudbeds", source_id="test-source",
            name="Test Hotel", timezone=ZoneInfo("UTC"),
            emails=frozenset({email}), token_env="TEST_PMS_TOKEN", history_from=date(2024, 1, 1),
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
        composition = patch("chat.llm.grounded_answer", return_value="Model reply.")
        self.compose = composition.start()
        self.addCleanup(composition.stop)
        for mock in (
            patch("pms.pms_config.properties", return_value={self.prop.id: self.prop}),
            patch("pms.snapshots.pms_cache.cache", return_value=self.cache),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def ask(self, question, **fields):
        return self.client.post(f"/hotels/{self.prop.id}/chat", json={
            "question": question, "snapshot_date": "2026-11-24", **fields,
        })

    def test_explicit_daily_count_uses_warm_cache_as_model_evidence(self):
        with patch("chat.orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider:
            response = self.ask("How many arrivals on 2026-11-24?")
        self.assertEqual(response.status_code, 200)
        usage = response.json()["tool_calls"][0]
        self.assertEqual(usage["access"], "cache")
        self.assertEqual(usage["movement"]["count"], 1)
        self.assertEqual(usage["movement"]["end"], "2026-11-25")
        model.assert_not_called()
        provider.assert_not_called()

    def test_date_outside_coverage_is_unavailable_instead_of_zero(self):
        with patch("chat.orchestrator.run_chat") as model:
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
        with patch("chat.orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider, \
                patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan:
            response = self.ask("How many new bookings on 2026-11-24?")
        self.assertIn("Model reply.", response.json()["answer"])
        self.assertEqual(self.compose.call_args.args[1]["results"]["tool_results"][0]["result"]["count"], 1)
        model.assert_not_called()
        provider.assert_not_called()
        scan.assert_not_called()

    def test_booking_order_uses_creation_time_in_the_property_timezone(self):
        prop = replace(self.prop, timezone=ZoneInfo("Asia/Kolkata"))
        key = self.cache.key(prop, "reservations")
        record = {"start": "2026-12-21", "end": "2026-12-24", "status": "Confirmed"}
        self.store.set_fields(key, mapping={
            "@snapshot": encode({"reconciled_at": datetime.now(timezone.utc).isoformat(),
                                 "coverage_from": "2026-11-01", "coverage_until": "2027-01-01"}),
            "@revision": "order-revision",
            "earlier": encode({**record, "created_at": "2026-12-11T01:00:00+00:00",
                               "updated_at": "2026-12-15T10:00:00+00:00"}),
            "latest": encode({**record, "created_at": "2026-12-11T18:10:00+00:00",
                              "guest_id": "private-guest", "id": "private-reservation"}),
            "next-day": encode({**record, "created_at": "2026-12-11T18:45:00+00:00"}),
            "missing": encode(record),
        })
        with (patch("pms.pms_config.properties", return_value={prop.id: prop}),
              patch("chat.orchestrator.run_chat") as model,
              patch("chat.chat_knowledge.answer_from_knowledge") as embeddings,
              patch.object(self.cache, "adapter") as provider):
            latest = self.ask("what was the latest reservation done on 11 DEC?", snapshot_date="2026-12-14").json()
            first = self.ask("Which booking was created first on December 11th?", snapshot_date="2026-12-14").json()
            empty = self.ask("Find the most recently created reservation on 13 Dec 2026", snapshot_date="2026-12-14").json()
        latest_evidence, first_evidence, empty_evidence = [
            call.args[1]["results"]["tool_results"][0]["result"] for call in self.compose.call_args_list
        ]
        self.assertIn("23:40", latest_evidence["booking"]["created_at"])
        self.assertIn("06:30", first_evidence["booking"]["created_at"])
        self.assertIsNone(empty_evidence["booking"])
        self.assertNotIn("private-", str(latest_evidence))
        self.assertEqual(latest["tool_calls"][0]["access"], "cache")
        self.assertEqual(latest["tool_calls"][0]["tool"], "get_booking_by_creation_time")
        self.assertFalse(latest["data_status"]["get_booking_by_creation_time"]["complete"])
        model.assert_not_called()
        embeddings.assert_not_called()
        provider.assert_not_called()

    def test_cold_revenue_passes_missing_status_to_model(self):
        with patch("chat.orchestrator.run_chat") as model, patch.object(self.cache, "adapter") as provider:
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
        with patch("pms.pms_config.properties", return_value={prop.id: prop}), \
                patch("chat.orchestrator.run_chat") as model, \
                patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan:
            occupancy = self.ask("What's the booked occupancy on 2026-11-24?")
            revenue = self.ask("How much revenue on 2026-11-24?")
        self.assertEqual(occupancy.status_code, 200)
        self.assertEqual(revenue.status_code, 200)
        occupancy_facts, revenue_facts = [
            call.args[1]["results"]["tool_results"][0]["result"] for call in self.compose.call_args_list
        ]
        self.assertEqual(occupancy_facts["booked_occupancy_percent"], 50)
        self.assertEqual(revenue_facts["totals"], {"USD": "125.50"})
        model.assert_not_called()
        scan.assert_not_called()

    def test_daily_movement_reuses_counts_until_reservation_revision_changes(self):
        self.ask("How many scheduled check-ins on 2026-11-24?")
        with patch.object(self.store, "scan_fields", wraps=self.store.scan_fields) as scan, \
                patch("chat.orchestrator.run_chat") as model:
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

    def test_cache_connection_error_is_passed_to_the_model(self):
        with patch.object(self.cache, "scan", side_effect=StorageError), \
                patch("chat.orchestrator.run_chat") as model:
            response = self.ask("How many departures on 2026-11-24?")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data_status"]["get_departures"]["error"], "pms_cache_unavailable")
        self.assertEqual(self.compose.call_args.args[1]["results"]["tool_results"][0]["result"]["error"], "pms_cache_unavailable")
        model.assert_not_called()

    def test_followup_passes_previous_reporting_date_as_model_evidence(self):
        response = self.ask("How many departures?", history=[{"role": "user", "text": "Show November 19."}])
        self.assertEqual(response.status_code, 200)
        facts = self.compose.call_args.args[1]["results"]["requested_metrics"][0]
        self.assertEqual(facts["period"], {"start": "2026-11-19", "end": "2026-11-20"})

    def test_yes_after_two_offers_asks_which_one(self):
        history = [{
            "role": "assistant",
            "text": "Would you like a list of reservations for another date or a breakdown by reservation status?",
        }]
        with patch("chat.orchestrator.run_chat", return_value={"answer": "Which option would you prefer?"}) as model, patch("pms.snapshots.pms_cache.cache") as cache:
            response = self.ask("yes", history=history)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], "Which option would you prefer?")
        self.assertEqual(model.call_args.kwargs["history"][0]["content"], history[0]["text"])
        cache.assert_not_called()
