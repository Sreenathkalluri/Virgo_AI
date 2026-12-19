"""Measure archived dashboard API latency on thirty synthetic properties.

Run from backend with PYTHONPATH=., PMS_POSTGRES_TESTS=1 and an explicit
PMS_TEST_DATABASE_URL pointing to a disposable PostgreSQL instance.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
import os
from statistics import median, quantiles
from time import perf_counter
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app, require_user
from pms.reporting.pms_daily_history import save_history
from pms.snapshots.pms_cache import PMSCache
from postgres_fixture import PostgresTestCase
from test_pms_live import property_context


def main():
    if not os.getenv("PMS_TEST_DATABASE_URL"):
        raise RuntimeError("Set PMS_TEST_DATABASE_URL to a disposable database.")
    fixture = PostgresTestCase()
    fixture.setUp()
    client = TestClient(app)
    try:
        service = PMSCache(fixture.store, None, background_reads=True)
        props = [replace(property_context(f"hotel-{i}", "cloudbeds" if i < 16 else "mews"),
                         source_id=str(i)) for i in range(30)]
        captured = datetime.now(props[0].timezone)
        day = captured.date() - timedelta(days=2)
        status = {"available": True, "complete": True, "fresh": True}
        for i, prop in enumerate(props):
            count = i + 1
            save_history(fixture.store, prop, day, captured, {
                "get_reservations": {"data": status, "count": count,
                                     "movements": {"arrivals": count, "departures": 0}},
                "get_booking_activity": {"data": status, "count": count, "activity_count": count},
                "get_occupancy": {"data": status, "rooms": 100, "booked_room_nights": count,
                                  "unbooked_room_nights": 100-count, "booked_occupancy_percent": count},
                "calculate_revenue": {"data": status, "totals": {"USD": str(100*count)}},
                "get_payment_summary": {"data": status, "totals": {"USD": str(100*count)}},
            })

        def request(pair):
            index, prop = pair
            started = perf_counter()
            response = client.get(f"/hotels/{prop.id}/dashboard", params={"snapshot_date": day.isoformat()})
            duration = (perf_counter() - started) * 1000
            assert response.status_code == 200
            assert response.json()["reservationActivity"]["total"] == index + 1
            return prop.provider, duration

        with (patch.dict(app.dependency_overrides, {require_user: lambda: {"id": 1, "email": "user@example.com"}}),
              patch("pms.pms_config.properties", return_value={prop.id: prop for prop in props}),
              patch("routes.pms.cache", return_value=service)):
            pairs = list(enumerate(props))
            for pair in pairs:
                request(pair)
            for concurrency in (1, 4):
                samples = {"cloudbeds": [], "mews": []}
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    for _ in range(2):
                        for provider, duration in pool.map(request, pairs):
                            samples[provider].append(duration)
                for provider, values in samples.items():
                    print(f"{provider} concurrency={concurrency} n={len(values)} "
                          f"median={median(values):.2f} ms p95={quantiles(values, n=20)[18]:.2f} ms")
    finally:
        client.close()
        fixture.doCleanups()


if __name__ == "__main__":
    main()
