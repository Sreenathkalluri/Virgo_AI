"""HTTP contracts for the dashboard request and session cache policy."""

from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from main import app, require_user
from pms.pms_config import Property
from pms.reporting.pms_queries import PMSQueries


class DashboardContractTests(TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.user = {"email": "operator@example.com"}
        self.prop = Property(
            id="test-property", provider="cloudbeds", source_id="test-source",
            name="Test Hotel", timezone=ZoneInfo("UTC"),
            emails=frozenset({self.user["email"]}), token_env="TEST_PMS_TOKEN", history_from=date(2024, 1, 1),
        )
        self.day = datetime.now(self.prop.timezone).date().isoformat()
        self.body = {"hotel_id": self.prop.id, "snapshot_date": self.day}

    def authorize(self):
        app.dependency_overrides[require_user] = lambda: self.user
        self.addCleanup(app.dependency_overrides.pop, require_user, None)

    def test_health_does_not_connect_to_postgresql(self):
        with patch("accounts.api_dependencies.psycopg.connect") as connect:
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        connect.assert_not_called()

    def test_session_and_dashboard_reject_unsigned_requests_without_cache_storage(self):
        responses = [
            self.client.get("/auth/me"),
            self.client.post("/hotels/dashboard", json=self.body),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_invalid_dates_do_not_reach_the_dashboard_handler(self):
        self.authorize()
        with patch("routes.pms.dashboard") as dashboard:
            response = self.client.post("/hotels/dashboard", json={**self.body, "snapshot_date": "2026-02-30"})
        self.assertEqual(response.status_code, 422)
        dashboard.assert_not_called()

    def test_property_access_is_checked_before_opening_cache(self):
        self.authorize()
        self.user["email"] = "other@example.com"
        with patch("pms.pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache") as cache:
            response = self.client.post("/hotels/dashboard", json=self.body)
        self.assertEqual(response.status_code, 404)
        cache.assert_not_called()

    def test_body_route_matches_legacy_get_and_does_not_return_record_samples(self):
        self.authorize()
        query_results = {
            "get_reservations": {"count": 4, "sample": [{"id": "private-record-id"}],
                                 "movements": {"arrivals": 2, "departures": 1}},
            "get_occupancy": {"rooms": 12, "booked_room_nights": 3},
            "get_booking_activity": {"count": 5},
            "get_room_inventory": {"record_count": 12},
            "get_cloudbeds_dashboard": {"status": {"error": "cache_warming"}},
            "get_operational_occupancy": {"error": "cache_warming"},
        }
        with patch("pms.pms_config.properties", return_value={self.prop.id: self.prop}), \
                patch("routes.pms.cache") as cache, \
                patch("routes.pms.perf_counter", side_effect=[0, .001, 0, .006, 0, .002, 0, .003, 0, .004, 0, .005, 0, .007] * 2), \
                patch("routes.pms.PMSQueries.execute", side_effect=lambda name, _: query_results[name]):
            cache.return_value.metadata.return_value = {"available": False}
            cache.return_value.dashboard_sync_candidates.return_value = ("reservations", "guests")
            cache.return_value.cloudbeds_dashboard.return_value = {"status": {"error": "cache_warming"}}
            current = self.client.post("/hotels/dashboard", json=self.body)
            legacy = self.client.get(f"/hotels/{self.prop.id}/dashboard", params={"snapshot_date": self.day})
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.json(), legacy.json())
        self.assertEqual(current.json()["arrivalsToday"], 2)
        self.assertEqual(current.json()["syncingDatasets"], ["reservations", "guests"])
        cache.return_value.enqueue_snapshot_refreshes.assert_called_with(self.prop, ("reservations", "guests"))
        self.assertEqual(current.json()["bookingActivity"]["count"], 5)
        self.assertEqual(current.json()["roomInventory"]["record_count"], 12)
        self.assertEqual(current.json()["retrievalMs"], {
            "reservations": 1, "bookings": 6, "revenue": 2, "payments": 3, "occupancy": 4, "operationalOccupancy": 5,
            "inventory": 7,
        })
        self.assertEqual(current.headers["Cache-Control"], "no-store")
        self.assertNotIn("private-record-id", current.text)


    def test_pacing_preserves_zero_and_missing_nights_and_compares_matching_archives(self):
        self.authorize()
        start = date.fromisoformat(self.day)
        archived_day = start - timedelta(days=364)
        with patch("routes.pms.authorized_property", return_value=self.prop), \
                patch("routes.pms.cache"), patch("routes.pms.PMSQueries") as queries:
            query = queries.return_value
            query.execute.return_value = {
                "by_night": {self.day: 0}, "basis": "configured_rooms", "data": {"fresh": True},
            }
            query.history.side_effect = lambda _, day: {
                "booked_occupancy_percent": 71, "basis": "configured_rooms",
                "data": {"complete": day == archived_day},
            }
            response = self.client.get(f"/hotels/{self.prop.id}/occupancy-pacing", params={"start": self.day})
        self.assertEqual(response.status_code, 200)
        report = response.json()
        self.assertTrue(report["fresh"])
        self.assertEqual(len(report["points"]), 14)
        self.assertEqual(report["points"][0], {"date": self.day, "occupancy": 0, "comparison": 71})
        self.assertEqual(report["points"][1], {
            "date": (start + timedelta(days=1)).isoformat(), "occupancy": None, "comparison": None,
        })

    def test_previous_daily_financial_summary_remains_visible_during_refresh(self):
        service = Mock()
        service.query_summary.return_value = None
        query = PMSQueries(service, self.prop, allow_stale=True, dashboard=True, defer_daily=True)
        day = date.fromisoformat(self.day)
        meta = {"available": True, "fresh": True, "_revision": "new", "reconciled_at": "new-snapshot",
                "_daily_summary": {"revision": "prior", "summarized_at": "2026-01-01T12:00:00+00:00",
                                   "summary": {"count": 4, "totals": {"USD": "250"}}}}

        def pages():
            self.fail("the cached dashboard read opened the raw financial pages")
            yield []

        with patch.object(query, "covered", return_value=(meta, pages())):
            result = query.execute("calculate_revenue", {"start": self.day, "end": (day + timedelta(days=1)).isoformat()})
        self.assertEqual(result["totals"], {"USD": "250"})
        self.assertFalse(result["data"]["fresh"])
        self.assertEqual(result["data"]["error"], "summary_refresh_pending")
        self.assertEqual(result["data"]["summary_published_at"], "2026-01-01T12:00:00+00:00")
        self.assertNotIn("reconciled_at", result["data"])
